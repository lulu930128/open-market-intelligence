"""Completed-session US universe projection; GET reads only the owned EOD checkpoint."""

from __future__ import annotations

from collections import defaultdict
import json
from datetime import datetime, timezone
from decimal import Decimal
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.market_data.contracts import BarFinalization
from app.market_data.candidate_repository import CandidateReadLimitExceeded
from app.us_market.classification import read_us_classification
from app.us_market.corporate_action_history import action_snapshot, split_price_factor
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.daily_market_state import USInstrumentIdentityUnavailableError
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE
from app.us_market.trading_calendar import US_MARKET_TIMEZONE, previous_us_trading_day, is_us_daily_price_finalized, us_daily_revision_check_due


US_DISTRIBUTION_MEMBER_LIMIT = 5


class USDistributionCounts(BaseModel):
    universe: int = 0
    evaluated: int = 0
    observed_price: int = 0
    comparable: int = 0
    up: int = 0
    down: int = 0
    flat: int = 0
    unknown: int = 0
    no_trade: int = 0
    fresh: int = 0
    stale: int = 0
    missing: int = 0
    partial: int = 0
    not_covered: int = 0


class USDistributionGroup(BaseModel):
    group_id: str
    dimension: Literal["sector", "industry"]
    provider: str | None
    taxonomy: Literal["SIC", "provider_reported"] | None = None
    sector: str | None
    industry: str | None
    classification_status: Literal["known", "unknown"]
    counts: USDistributionCounts
    avg_return_pct: float | None
    median_return_pct: float | None
    price_coverage_ratio: float | None
    comparable_coverage_ratio: float | None
    relative_strength_pct: float | None = None
    turnover_value: float | None = None
    turnover_status: str = "unavailable"
    members: list[dict]
    members_truncated: bool


class USSectorDistributionRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # v1 checkpoints remain readable until their next owner materialization.
    schema_version: Literal["us.market.sector_distribution.v1", "us.market.sector_distribution.v2"] = "us.market.sector_distribution.v2"
    market: Literal["US"] = "US"
    status: Literal["complete", "partial", "unavailable"]
    as_of: str | None
    expected_trade_date: str
    reference_trade_date: str
    evaluated_at: str
    data_mode: Literal["eod_market_snapshot"] = "eod_market_snapshot"
    is_intraday: Literal[False] = False
    is_full_market: bool = True
    decision_usable: Literal[False] = False
    execution_grade_usable: Literal[False] = False
    sample_only: bool = False
    freshness_status: Literal["current", "stale", "missing"]
    coverage: dict
    classification_coverage: dict
    counts: USDistributionCounts | None
    avg_return_pct: float | None = None
    median_return_pct: float | None = None
    sectors: list[USDistributionGroup]
    industries: list[USDistributionGroup]
    hot_groups: list[USDistributionGroup]
    # Sibling projections share this read but retain their own public capabilities.
    screening: dict = Field(default_factory=dict, exclude=True)
    volume_state: dict = Field(default_factory=dict, exclude=True)
    provenance: dict
    limitations: list[str]
    intraday: dict = Field(default_factory=lambda: {
        "status": "pending", "sample_only": True,
        "reason": "US_INTRADAY_UNIVERSE_SNAPSHOT_COVERAGE_NOT_VERIFIED",
    })


def _summarize(rows: list[dict]) -> tuple[USDistributionCounts, list[Decimal]]:
    counts = USDistributionCounts(universe=len(rows))
    returns = []
    for row in rows:
        counts.evaluated += int(row["evaluated"])
        counts.observed_price += int(row["observed_price"])
        counts.fresh += int(row["price_status"] == "fresh")
        counts.stale += int(row["price_status"] == "stale")
        counts.missing += int(row["price_status"] == "missing")
        counts.partial += int(row["price_status"] == "partial")
        counts.not_covered += int(not row["evaluated"])
        direction = row["direction"]
        setattr(counts, direction, getattr(counts, direction) + 1)
        if row["return_pct"] is not None:
            counts.comparable += 1
            returns.append(row["return_pct"])
    assert counts.up + counts.down + counts.flat + counts.unknown + counts.no_trade == counts.universe
    assert counts.fresh + counts.stale + counts.missing + counts.partial == counts.universe
    return counts, returns


def _public_lineage(bar) -> dict:
    return {
        "provider": bar.lineage.provider, "source": bar.lineage.source,
        "event_at": bar.lineage.event_at.isoformat() if bar.lineage.event_at else None,
        "fetched_at": bar.lineage.fetched_at.isoformat() if bar.lineage.fetched_at else None,
        "finalization": bar.finalization.value, "price_basis": bar.price_basis,
    }


def _groups(rows: list[dict], dimension: Literal["sector", "industry"]) -> list[USDistributionGroup]:
    buckets = defaultdict(list)
    for row in rows:
        profile = row["classification"] or {}
        label = profile.get(dimension)
        # Never merge different providers' taxonomies by label alone.
        key = (profile.get("provider"), profile.get("sector"), profile.get("industry") if dimension == "industry" else None) if label else (None, None, None)
        buckets[key].append(row)
    groups = []
    for (provider, sector, industry), members in buckets.items():
        counts, returns = _summarize(members)
        samples = sorted((row for row in members if row["evaluated"]),
                         key=lambda row: (row["return_pct"] is None, -(row["return_pct"] or Decimal(0)), row["symbol"]))
        groups.append(USDistributionGroup(
            group_id=json.dumps([dimension, provider, sector, industry], ensure_ascii=False),
            dimension=dimension, provider=provider, sector=sector, industry=industry,
            taxonomy=("SIC" if provider == "sec_edgar_sic" else "provider_reported") if provider else None,
            classification_status="known" if provider else "unknown", counts=counts,
            avg_return_pct=float(sum(returns) / len(returns)) if returns else None,
            median_return_pct=float(median(returns)) if returns else None,
            price_coverage_ratio=counts.observed_price / counts.universe if counts.universe else None,
            comparable_coverage_ratio=counts.comparable / counts.universe if counts.universe else None,
            members=[{**row, "return_pct": float(row["return_pct"]) if row["return_pct"] is not None else None}
                     for row in samples[:US_DISTRIBUTION_MEMBER_LIMIT]],
            members_truncated=len(samples) > US_DISTRIBUTION_MEMBER_LIMIT,
        ))
    return sorted(groups, key=lambda group: (group.avg_return_pct is None, -(group.avg_return_pct or 0), group.group_id))


def build_us_sector_distribution(db: Session, *, now: datetime | None = None, coverage=None) -> USSectorDistributionRead:
    evaluated_at = now or datetime.now(timezone.utc)
    expected = coverage.expected_trade_date if coverage else US_FULL_MARKET_EOD_LIFECYCLE.expected_trade_date(now=evaluated_at)
    reference = previous_us_trading_day(expected, include_value=False)
    # No autoflush, including when called in an existing request transaction.
    with db.no_autoflush:
        coverage = coverage or US_FULL_MARKET_EOD_LIFECYCLE.compute_coverage(db, expected_trade_date=expected, available_at=evaluated_at)
        directory = next((item for item in coverage.provider_diagnostics
                          if item.get("resource") == "nasdaq_listing_directory"), {})
        dated_membership = directory.get("status") == "source_dated"
        halt_source = next((item for item in coverage.provider_diagnostics if item.get("resource") == "nasdaq_trade_halts"), {})
        venues = {member.symbol: member.venue for member in coverage.members}
        from app.us_market.catalog_store import matching_eod_halts
        halts = matching_eod_halts(halt_source, venues)
        cessations = {symbol: item for symbol, item in coverage.collection_dispositions.items()
                      if item["reason"] == "SEC_PREOPEN_TRADING_CESSATION"}
        classification = read_us_classification(db, now=evaluated_at, member_symbols=[m.symbol for m in coverage.members])
        current = set(coverage.current_symbols)
        stale = set(coverage.stale_symbols)
        partial = set(coverage.partial_symbols)
        profiles = classification["profiles"]
        eligible = sorted(symbol for symbol in current if symbol in profiles
                          and (profiles[symbol]["sector"] or profiles[symbol]["industry"]))
        selected = set(classification["symbols"])
        announcements, interval = action_snapshot(db, start=expected, end=expected, cutoff=evaluated_at,
                                                 proof_start=reference)
        action_proofs = {s: refs for s, refs in interval.items() if s in selected}
        actions_by_symbol = defaultdict(list)
        for announcement in announcements:
            event = announcement.event
            if event["kind"] in {"cash_dividends", "capital_gains_distributions"}:
                continue  # Distributions are not reinvested in a price return.
            affected = {event.get(k) for k in ("symbol", "old_symbol", "new_symbol", "acquiree_symbol", "source_symbol")}
            if event.get("acquirer_symbol") and event["acquirer_symbol"] != event.get("acquiree_symbol"):
                affected.discard(event["acquirer_symbol"])
            for symbol in affected.intersection(selected):
                actions_by_symbol[symbol].append(announcement)
        resolved_pairs = USDailyOhlcvPlatform(db).read_market_pair(expected_date=expected, now=evaluated_at, members=coverage.members)
        rows = []
        receipt_pairs = {}
        source_totals = defaultdict(lambda: {"shares": 0, "symbols": 0})
        yahoo_receipt_at = None
        for symbol in classification["symbols"]:
            profile = profiles.get(symbol)
            row = {
                "symbol": symbol, "classification": {key: value for key, value in profile.items()
                                                       if key != "raw_payload_hash"} if profile else None,
                "evaluated": symbol in selected, "observed_price": False,
                "price_status": "partial" if symbol in current or symbol in partial else "stale" if symbol in stale else "missing",
                "direction": "unknown", "return_pct": None,
                "reason": "CURRENT_OR_PREVIOUS_COMPLETED_BAR_MISSING",
                "price_lineage": [], "reference_trade_date": reference.isoformat(),
            }
            if symbol in coverage.collection_dispositions:
                row["reason"] = coverage.collection_dispositions[symbol]["reason"]
                rows.append(row)
                continue
            if symbol in selected:
                try:
                    result = resolved_pairs.get(symbol)
                    if result is None:
                        raise USInstrumentIdentityUnavailableError(symbol)
                except (USInstrumentIdentityUnavailableError, CandidateReadLimitExceeded) as exc:
                    row["reason"] = type(exc).__name__
                    rows.append(row)
                    continue
                resolved = result.result.resolved
                bars = {bar.end_at.astimezone(US_MARKET_TIMEZONE).date(): bar for bar in resolved.bars}
                latest, previous = bars.get(expected), bars.get(reference)
                row["reason"] = "CURRENT_OR_PREVIOUS_COMPLETED_BAR_MISSING"
                if latest is not None and result.temporal_postcondition_satisfied and is_us_daily_price_finalized(trade_date=expected, fetched_at=latest.lineage.fetched_at):
                    row["observed_price"] = True
                    row["price_status"] = "fresh"
                    row["price_lineage"] = [_public_lineage(latest)]
                    if latest.lineage.provider == "yahoo_chart":
                        received = latest.lineage.fetched_at
                        yahoo_receipt_at = min(yahoo_receipt_at, received) if yahoo_receipt_at else received
                    if (latest.volume is not None and latest.volume.unit.value == "share"
                            and latest.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}):
                        totals = source_totals[latest.lineage.source]
                        totals["shares"] += int(latest.volume.value)
                        totals["symbols"] += 1
                    if latest.volume is not None and latest.volume.value == 0:
                        row["direction"] = "no_trade"
                        row["reason"] = "PROVIDER_REPORTED_ZERO_SHARES"
                    elif previous is not None and is_us_daily_price_finalized(trade_date=reference, fetched_at=previous.lineage.fetched_at) and all(
                        bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
                        for bar in (latest, previous)
                    ) and latest.price_basis == previous.price_basis and latest.lineage.provider == previous.lineage.provider and latest.lineage.source == previous.lineage.source and previous.close_price > 0:
                        reference_close = previous.close_price
                        actions = actions_by_symbol[symbol]
                        row["price_lineage"].append(_public_lineage(previous))
                        if actions:
                            row["action_checkpoint_ids"] = [a.checkpoint_id for a in actions]
                            if (len(actions) != 1 or actions[0].event["kind"] not in {"forward_splits", "reverse_splits"}
                                    or latest.lineage.provider not in {"alpaca", "massive"}):
                                row["reason"] = "CORPORATE_ACTION_PRICE_COMPARABILITY_UNVERIFIED"
                                rows.append(row)
                                continue
                            try:
                                reference_close *= split_price_factor(actions[0].event)
                            except ValueError:
                                row["reason"] = "CORPORATE_ACTION_ADJUSTMENT_INVALID"
                                rows.append(row)
                                continue
                        value = (latest.close_price / reference_close - 1) * 100
                        receipt_pairs[symbol] = (latest.lineage.raw_receipt_id, previous.lineage.raw_receipt_id)
                        row["return_pct"] = value
                        row["direction"] = "up" if value > 0 else "down" if value < 0 else "flat"
                        row["reason"] = ("COMPLETED_SAME_SOURCE_SPLIT_NORMALIZED_PRICE_RETURN" if actions
                                         else "COMPLETED_SAME_SOURCE_PRICE_RETURN" if symbol in action_proofs
                                         else "COMPLETED_SAME_SOURCE_PRICE_RETURN_CORPORATE_ACTION_UNVERIFIED")
            rows.append(row)
    counts, returns = _summarize(rows)
    halted_without_price = sorted(s for s in halts if s not in cessations
                                  and (s in coverage.missing_symbols or s in coverage.stale_symbols))
    unavailable = len(halted_without_price) + len(cessations)
    market_mean = float(sum(returns) / len(returns)) if returns else None
    sectors, industries = _groups(rows, "sector"), _groups(rows, "industry")
    for group in [*sectors, *industries]:
        group.relative_strength_pct = group.avg_return_pct - market_mean if group.avg_return_pct is not None and market_mean is not None else None
    limits = ["EOD_NOT_INTRADAY", "RAW_PRICE_RETURN_NOT_TOTAL_RETURN",
              "TURNOVER_NOT_AVAILABLE_NOT_NET_FLOW", "CURRENT_CLASSIFICATION_EFFECTIVE_DATE_UNKNOWN",
              "PROVIDER_TAXONOMIES_NOT_EQUIVALENT_NO_GICS_MAPPING",
              "NO_TRADE_MEANS_PROVIDER_REPORTED_ZERO_SHARES_NOT_SUSPENSION"]
    if not dated_membership:
        limits.append("DATED_NASDAQ_LISTING_DIRECTORY_UNVERIFIED")
    if not selected or selected.difference(action_proofs):
        limits.append("CORPORATE_ACTION_INTERVAL_PROOF_MISSING")
    if action_proofs or announcements:
        limits.append("CORPORATE_ACTION_PUBLICATION_MAY_BE_DELAYED")
    if not counts.comparable:
        limits.append("NO_CLASSIFIED_COMPARABLE_PRICE_INTERSECTION")
    total = len(rows)
    price_accounted = bool(total and dated_membership and counts.observed_price + unavailable == total)
    classified = all(row["classification"] and row["classification"]["sector"] and row["classification"]["industry"]
                     for row in rows)
    complete = (price_accounted and counts.comparable + counts.no_trade + unavailable == total
                and classified and len(action_proofs) == total and counts.comparable > 0)
    ranked = sorted((row for row in rows if row["return_pct"] is not None),
                    key=lambda row: (-row["return_pct"], row["symbol"]))
    screen_rows = [{"symbol": row["symbol"], "value": float(row["return_pct"]), "reason": row["reason"],
                    "source": row["price_lineage"][0]["source"],
                    "raw_receipt_ids": list(receipt_pairs[row["symbol"]])} for row in ranked]
    screen_status = "missing" if not ranked else "ready" if len(ranked) == total and dated_membership else "partial"
    screen = {"status": screen_status, "as_of": expected.isoformat(), "metric": "price_return_pct",
              "unit": "percent", "universe": coverage.universe_source, "warnings": limits,
              "window": {"trade_sessions": 1, "reference_trade_date": reference.isoformat()}}
    covered_volume = sum(item["symbols"] for item in source_totals.values())
    volume_state = {
        "status": "missing" if not covered_volume else "ready" if covered_volume == total and dated_membership else "partial",
        "trade_date": expected.isoformat(), "as_of": expected.isoformat(),
        "calculation_basis": "completed_session_sum_of_selected_provider_reported_stock_volume",
        "unit": "shares", "observed_volume_shares": sum(item["shares"] for item in source_totals.values()) if covered_volume else None,
        "source_totals": dict(source_totals), "covered_count": covered_volume, "universe_count": total,
        "limitations": ["COMPLETED_SESSION_NOT_INTRADAY", "PROVIDER_REPORTED_SHARES_NOT_CONSOLIDATED_TAPE_OR_DOLLAR_TURNOVER"],
    }
    return USSectorDistributionRead(
        status="complete" if complete else "partial" if counts.comparable else "unavailable",
        as_of=expected.isoformat() if counts.observed_price else None,
        expected_trade_date=expected.isoformat(), reference_trade_date=reference.isoformat(),
        evaluated_at=evaluated_at.isoformat(),
        freshness_status="current" if counts.fresh else "stale" if stale else "missing",
        coverage={
            "universe_count": total, "universe_source": coverage.universe_source,
            "universe_hash": coverage.universe_hash, "expected_trade_date": expected.isoformat(),
            "inventory_current_count": len(current), "inventory_stale_count": len(stale),
            "inventory_partial_count": len(partial), "inventory_missing_count": len(coverage.missing_symbols),
            "inventory_current_ratio": len(current) / total if total else None,
            "classified_price_eligible_count": len(eligible), "evaluated_count": len(selected),
            "comparable_count": counts.comparable, "no_trade_count": counts.no_trade, "observed_price_count": counts.observed_price,
            "price_coverage_ratio": counts.observed_price / total if total else None,
            "not_covered_count": total - counts.observed_price, "over_budget_count": 0,
            "query_symbol_limit": None,
            "selection_rule": "all_eligible_stockmaster_members_canonical_gateway",
            "truncated": False, "universe_complete": dated_membership and counts.observed_price == total and total > 0,
            "listing_directory": {k: directory[k] for k in ("status", "source_date", "raw_result_ids")
                                  if directory.get(k)},
            "regular_session_halts": {"status": halt_source.get("status", "unverified"),
                "raw_result_id": halt_source.get("raw_result_id"), "published_at": halt_source.get("published_at"),
                "symbols": halts, "without_session_price": halted_without_price},
            "halt_without_price_count": len(halted_without_price),
            "preopen_cessations": cessations,
            "cessation_without_price_count": len(cessations),
            "price_status_accounted_count": counts.observed_price + unavailable,
            "price_acquisition_complete": price_accounted,
            "comparable_coverage_ratio": counts.comparable / total if total else None,
            "classified_comparable_count": sum(row["return_pct"] is not None and bool(row["classification"] and row["classification"]["sector"] and row["classification"]["industry"]) for row in rows),
            "coverage_basis": "materialized_eod_coverage_checkpoint",
            "snapshot_trade_date": expected.isoformat(),
            "corporate_action_interval": {"from_date": reference.isoformat(), "to_date": expected.isoformat(),
                "basis": "provider_process_date", "covered_symbols": len(action_proofs),
                "unknown_symbols": len(selected.difference(action_proofs)),
                "raw_result_ids": sorted({raw for refs in action_proofs.values() for raw in refs})},
        },
        classification_coverage=classification["coverage"], counts=counts, volume_state=volume_state,
        screening={"ranking": {**screen, "rows": screen_rows, "sort_order": "desc", "tie_policy": "symbol_ascending"},
                   "coverage": {**screen, "covered_count": len(ranked), "universe_count": total,
                                "missing_count": total - len(ranked), "coverage_ratio": len(ranked) / total if total else None}},
        avg_return_pct=market_mean, median_return_pct=float(median(returns)) if returns else None,
        sectors=sectors, industries=industries,
        hot_groups=[group for group in industries if group.avg_return_pct is not None and group.classification_status == "known"],
        provenance={"price_owner": "USDailyOhlcvPlatform", "read_policy": "cache_only",
                    "comparison": ("previous_trading_session_same_source_price_return_known_splits_normalized"
                                   if any(r["reason"] == "COMPLETED_SAME_SOURCE_SPLIT_NORMALIZED_PRICE_RETURN" for r in rows)
                                   else "previous_trading_session_same_source_raw_price_return"),
                    "taxonomy": "source_specific", "taxonomies": classification["coverage"]["taxonomies"], "effective_date": None,
                    "corporate_action_coverage": ("complete_process_date_interval" if selected and len(action_proofs) == len(selected)
                                                  else "partial" if action_proofs else "unknown"), "external_calls": 0,
                    "daily_validation_policy": "historical_vendor_receipt.v1",
                    **({"yahoo_daily_receipt_at": yahoo_receipt_at.isoformat()} if yahoo_receipt_at else {}),
                    "relative_strength_basis": "group_equal_weight_mean_minus_all_comparable_universe_equal_weight_mean",
                    "relative_strength_benchmark_count": counts.comparable, "turnover_status": "unavailable"},
        limitations=limits,
    )


def read_us_sector_distribution(db: Session, *, now: datetime | None = None) -> USSectorDistributionRead:
    """One checkpoint read, no universe scan, IO acquisition or implicit persistence."""
    from app.db.models import MarketDatasetCoverageCheckpoint
    from app.market_data.eod_coverage import US_DATASET_ID, US_SCOPE_KEY

    now = now or datetime.now(timezone.utc)
    expected = US_FULL_MARKET_EOD_LIFECYCLE.expected_trade_date(now=now)
    with db.no_autoflush:
        row = (db.query(MarketDatasetCoverageCheckpoint.detail_json)
               .filter(MarketDatasetCoverageCheckpoint.dataset_id == US_DATASET_ID,
                       MarketDatasetCoverageCheckpoint.scope_key == US_SCOPE_KEY,
                       MarketDatasetCoverageCheckpoint.expected_trade_date <= expected)
               .order_by(MarketDatasetCoverageCheckpoint.expected_trade_date.desc(),
                         MarketDatasetCoverageCheckpoint.checked_at.desc()).first())
    detail = json.loads(row.detail_json) if row else {}
    payload = detail.get("us_sector_distribution")
    if payload is not None:
        snapshot = USSectorDistributionRead.model_validate({
            **payload, "screening": detail.get("us_eod_screening", {}),
            "volume_state": detail.get("us_eod_volume_state", {}),
        }).model_copy(update={"schema_version": "us.market.sector_distribution.v2"})
        if not snapshot.coverage.get("listing_directory"):
            snapshot = snapshot.model_copy(update={
                "coverage": {**snapshot.coverage, "universe_complete": False,
                             "listing_directory": {"status": "current_catalog_proxy"}},
                "limitations": list(dict.fromkeys([*snapshot.limitations, "DATED_NASDAQ_LISTING_DIRECTORY_UNVERIFIED"])),
            })
        if datetime.fromisoformat(snapshot.evaluated_at) <= now:
            reasons = []
            if snapshot.provenance.get("daily_validation_policy") != "historical_vendor_receipt.v1":
                reasons.append("US_DAILY_SNAPSHOT_VALIDATION_UNVERIFIED")
            yahoo_receipt_at = snapshot.provenance.get("yahoo_daily_receipt_at")
            if yahoo_receipt_at and us_daily_revision_check_due(
                fetched_at=datetime.fromisoformat(yahoo_receipt_at), now=now,
            ):
                reasons.append("US_DAILY_REVISION_CHECK_DUE")
            if snapshot.expected_trade_date != expected.isoformat():
                reasons.append("SNAPSHOT_BEHIND_EXPECTED_SESSION")
            if reasons:
                return snapshot.model_copy(update={"freshness_status": "stale", "status": "partial",
                    "expected_trade_date": expected.isoformat(),
                    "limitations": list(dict.fromkeys([*snapshot.limitations, *reasons]))})
            return snapshot
    return USSectorDistributionRead(status="unavailable", as_of=None, expected_trade_date=expected.isoformat(),
        reference_trade_date=previous_us_trading_day(expected, include_value=False).isoformat(),
        evaluated_at=now.isoformat(), is_full_market=False, freshness_status="missing",
        coverage={"universe_count": None, "evaluated_count": 0, "not_covered_count": None,
                  "over_budget_count": 0, "query_symbol_limit": None, "truncated": False,
                  "inventory_current_count": None, "inventory_stale_count": None,
                  "inventory_missing_count": None, "price_coverage_ratio": None,
                  "comparable_coverage_ratio": None, "universe_complete": False},
        classification_coverage={"mapped_count": None, "sector_count": None, "industry_count": None,
                  "unknown_count": None, "coverage_ratio": None, "as_of": None,
                  "effective_date_status": "unknown"},
        counts=None, sectors=[], industries=[], hot_groups=[],
        provenance={"read_policy": "cache_only", "external_calls": 0},
        limitations=["US_EOD_SNAPSHOT_NOT_MATERIALIZED", "UNIVERSE_COUNTS_UNKNOWN", "EOD_NOT_INTRADAY"])
