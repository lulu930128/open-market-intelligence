"""Provider-neutral EOD obligations, qualification projections and lifecycle evaluation."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
from typing import Any

from app.market_data.dataset_lifecycle import (
    DatasetLifecycleContract,
    DatasetLifecycleEvaluation,
    dataset_lifecycle_contract,
    evaluate_lifecycle,
    require_refresh_contract,
)
from app.market_data.registry import ExpectedStatePolicy, RefreshBounds


CHECKPOINT_VERSION = "omi.market.eod_coverage.v1"
FULL_MARKET_SCOPE_KIND = "full_market_stock_universe"
TW_SCOPE_KEY = "twse_tpex_active_ordinary_stocks"
US_SCOPE_KEY = "nasdaq_trader_active_non_etf_non_test_stocks"
TW_DATASET_ID = "tw.daily.ohlcv.full_market"
US_DATASET_ID = "us.daily.ohlcv.full_market"
TW_REFRESH_OPERATION = "tw.reconcile_full_market_eod"
US_REFRESH_OPERATION = "us.reconcile_full_market_eod"


@dataclass(frozen=True)
class UniverseMember:
    symbol: str
    venue: str


@dataclass(frozen=True)
class IneligibleUniverseMember:
    symbol: str
    venue: str
    instrument_type: str
    reason: str


@dataclass(frozen=True)
class CoverageComputation:
    market: str
    dataset_id: str
    scope_key: str
    universe_source: str
    expected_trade_date: date
    latest_data_date: date | None
    universe_hash: str
    members: tuple[UniverseMember, ...]
    current_symbols: frozenset[str]
    partial_symbols: frozenset[str]
    stale_symbols: frozenset[str]
    missing_symbols: frozenset[str]
    ineligible_members: tuple[IneligibleUniverseMember, ...] = ()
    qualification_reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)
    monthly_repair_symbols: tuple[str, ...] = ()
    exhausted_official_reports: dict[str, dict] = field(default_factory=dict)
    provider_diagnostics: tuple[dict[str, Any], ...] = ()
    published_breadth: dict[str, bool] = field(default_factory=dict)
    etf_coverage: CoverageComputation | None = None
    collection_dispositions: dict[str, dict] = field(default_factory=dict)
    odd_lot_lanes_due: dict[str, list[str]] = field(default_factory=dict)
    etf_unit_venues_due: tuple[str, ...] = ()
    etf_turnover_pending: dict[str, list[str]] = field(default_factory=dict)
    tpex_status_due: bool = False
    twse_status_due: tuple[str, ...] = ()

    @property
    def missing_published_venues(self) -> frozenset[str]:
        return frozenset(member.venue for member in self.collection_members
                         if self.market == "TW" and self.published_breadth.get(member.venue) is not True)

    @property
    def postcondition_met(self) -> bool:
        ordinary_complete = (self.universe_count > 0 and not self.unresolved_symbols) or (
            not self.members and self.etf_coverage is not None and self.etf_coverage.universe_count > 0)
        etf_complete = self.etf_coverage is None or not self.etf_coverage.unresolved_symbols
        return ordinary_complete and etf_complete and not self.missing_published_venues and not self.etf_turnover_pending

    @property
    def collection_members(self) -> tuple[UniverseMember, ...]:
        return self.members + (self.etf_coverage.members if self.etf_coverage is not None else ())

    def etf_detail(self) -> dict[str, Any] | None:
        etf = self.etf_coverage
        if etf is None:
            return None
        return {**etf.detail(), "scope_kind": "active_etf_universe", "scope_key": etf.scope_key,
            "universe_source": etf.universe_source, "universe_hash": etf.universe_hash,
            "expected_trade_date": etf.expected_trade_date.isoformat(),
            "latest_data_date": etf.latest_data_date.isoformat() if etf.latest_data_date else None,
            "universe_count": etf.universe_count, "current_count": etf.current_count,
            "partial_count": etf.partial_count, "stale_count": etf.stale_count, "missing_count": etf.missing_count,
            "status": "partial" if self.etf_turnover_pending else etf.status if etf.members else "not_applicable",
            "price_status": etf.status if etf.members else "not_applicable",
            "turnover_pending": self.etf_turnover_pending,
            "postcondition_met": not etf.unresolved_symbols and not self.etf_turnover_pending}

    @property
    def universe_count(self) -> int:
        return len(self.members)

    @property
    def current_count(self) -> int:
        return len(self.current_symbols)

    @property
    def partial_count(self) -> int:
        return len(self.partial_symbols)

    @property
    def stale_count(self) -> int:
        return len(self.stale_symbols)

    @property
    def missing_count(self) -> int:
        return len(self.missing_symbols)

    @property
    def status(self) -> str:
        if self.universe_count == 0:
            return "unavailable"
        if self.current_count == self.universe_count:
            return "healthy"
        if self.current_count == 0 and self.partial_count == 0:
            if self.stale_count:
                return "stale"
            return "missing"
        return "partial"

    @property
    def unresolved_symbols(self) -> tuple[str, ...]:
        unresolved = self.partial_symbols | self.stale_symbols | self.missing_symbols
        return tuple(member.symbol for member in self.members if member.symbol in unresolved
                     and member.symbol not in self.collection_dispositions)

    def detail(self) -> dict[str, Any]:
        denominator = max(self.universe_count, 1)
        venue_breakdown: dict[str, dict[str, Any]] = {}
        for venue in sorted({member.venue for member in self.members}):
            venue_symbols = {
                member.symbol for member in self.members if member.venue == venue
            }
            venue_count = len(venue_symbols)
            current_count = len(venue_symbols & self.current_symbols)
            partial_count = len(venue_symbols & self.partial_symbols)
            stale_count = len(venue_symbols & self.stale_symbols)
            missing_count = len(venue_symbols & self.missing_symbols)
            venue_breakdown[venue] = {
                "universe_count": venue_count,
                "current_count": current_count,
                "partial_count": partial_count,
                "stale_count": stale_count,
                "missing_count": missing_count,
                "coverage_ratio": current_count / max(venue_count, 1),
                "status": (
                    "healthy"
                    if venue_count > 0 and current_count == venue_count
                    else "unavailable"
                    if venue_count == 0
                    else "partial"
                    if current_count or partial_count
                    else "stale"
                    if stale_count
                    else "missing"
                ),
            }
        symbol_classifications = [
            {
                "symbol": member.symbol,
                "venue": member.venue,
                "classification": (
                    "current"
                    if member.symbol in self.current_symbols
                    else "partial"
                    if member.symbol in self.partial_symbols
                    else "stale"
                    if member.symbol in self.stale_symbols
                    else "missing"
                ),
                "reason": (
                    ("expected_session_canonical_daily_qualified" if self.market == "TW" else "expected_session_usable_close_present")
                    if member.symbol in self.current_symbols
                    else ("expected_session_row_not_canonical_qualified" if self.market == "TW" else "expected_session_row_close_missing")
                    if member.symbol in self.partial_symbols
                    else "latest_row_before_expected_session"
                    if member.symbol in self.stale_symbols
                    else "no_row_on_or_before_expected_session"
                ),
            }
            for member in self.members
        ]
        for item in symbol_classifications:
            item["qualification_reasons"] = list(self.qualification_reasons.get(item["symbol"], ()))
        ineligible_classifications = [
            {
                "symbol": member.symbol,
                "venue": member.venue,
                "instrument_type": member.instrument_type,
                "classification": "not_eligible",
                "reason": member.reason,
            }
            for member in self.ineligible_members
        ]
        classification_counts = {
            "current": self.current_count,
            "partial": self.partial_count,
            "stale": self.stale_count,
            "missing": self.missing_count,
            "not_eligible": len(self.ineligible_members),
            "halted_or_suspended": 0,
        }
        disposition_counts: dict[str, int] = {}
        if self.market == "TW" or self.collection_dispositions:
            for item in symbol_classifications:
                freshness = item["classification"]
                item["bar_freshness"] = freshness
                disposition = self.collection_dispositions.get(item["symbol"], {}).get("reason")
                if disposition:
                    item["collection_disposition"] = disposition
                    disposition_counts[disposition] = disposition_counts.get(disposition, 0) + 1
                if disposition == "OFFICIAL_SUSPENSION":
                    item["classification"] = "halted_or_suspended"
                    classification_counts[freshness] -= 1
                    classification_counts["halted_or_suspended"] += 1
        classification_total = sum(classification_counts.values())
        instrument_inventory_count = self.universe_count + len(
            self.ineligible_members
        )
        return {
            "coverage_ratio": self.current_count / denominator,
            **({"collection_dispositions": self.collection_dispositions,
                "collection_disposition_counts": disposition_counts}
               if self.market == "TW" or self.collection_dispositions else {}),
            **({"odd_lot_lanes_due": self.odd_lot_lanes_due,
                "etf_unit_venues_due": list(self.etf_unit_venues_due),
                "etf_turnover_pending": self.etf_turnover_pending,
                "twse_status_due": list(self.twse_status_due),
                "tpex_status_due": self.tpex_status_due} if self.market == "TW" else {}),
            **({"etf_coverage": self.etf_detail(), "collection_postcondition_met": self.postcondition_met}
               if self.etf_coverage is not None else {}),
            "provider_diagnostics": list(self.provider_diagnostics),
            "exhausted_official_reports": self.exhausted_official_reports,
            "observed_ratio": (self.current_count + self.partial_count) / denominator,
            "venue_breakdown": venue_breakdown,
            "current_sample": sorted(self.current_symbols)[:10],
            "partial_sample": sorted(self.partial_symbols)[:10],
            "stale_sample": sorted(self.stale_symbols)[:10],
            "missing_sample": sorted(self.missing_symbols)[:10],
            "instrument_inventory_count": instrument_inventory_count,
            "eligible_count": self.universe_count,
            "not_eligible_count": len(self.ineligible_members),
            "classification_counts": classification_counts,
            "classification_total": classification_total,
            "classification_invariant_satisfied": (
                classification_total == instrument_inventory_count
            ),
            "symbol_classifications": (
                symbol_classifications + ineligible_classifications
            ),
            "classification": {
                "current": "expected session satisfies canonical market-owned Daily qualification" if self.market == "TW" else "latest row is on expected_trade_date and has a usable close",
                "partial": "expected session has a row but does not satisfy canonical Daily qualification" if self.market == "TW" else "latest row is on expected_trade_date but has no usable close",
                "stale": "latest row is before expected_trade_date",
                "missing": "no row exists on or before expected_trade_date",
            },
            "limitations": [
                ("A dated official suspension is counted once in the inventory. Bar freshness and collection disposition are reported separately."
                 if self.market == "TW" else
                 "Halt/suspension is never inferred from a missing row; the halted_or_suspended class remains zero until authoritative instrument-status evidence is connected."),
                "A no-close same-day observation remains partial instead of being coerced to zero.",
            ],
        }


def eod_lifecycle_contract(market: str) -> DatasetLifecycleContract:
    normalized = normalize_coverage_market(market)
    dataset_id = TW_DATASET_ID if normalized == "TW" else US_DATASET_ID
    lifecycle = dataset_lifecycle_contract(dataset_id)
    if lifecycle.expected_state_policy is not ExpectedStatePolicy.LATEST_COMPLETED_SESSION:
        raise RuntimeError(
            f"full-market EOD dataset '{dataset_id}' must use latest-completed policy"
        )
    if lifecycle.scope_kind != FULL_MARKET_SCOPE_KIND:
        raise RuntimeError(
            f"full-market EOD dataset '{dataset_id}' has incompatible scope"
        )
    return lifecycle


def eod_reconcile_bounds(market: str) -> RefreshBounds:
    normalized = normalize_coverage_market(market)
    lifecycle = eod_lifecycle_contract(normalized)
    operation = (
        TW_REFRESH_OPERATION if normalized == "TW" else US_REFRESH_OPERATION
    )
    return require_refresh_contract(lifecycle, operation=operation)


def normalize_coverage_market(value: str) -> str:
    normalized = str(value or "").strip().upper()
    if normalized not in {"TW", "US"}:
        raise ValueError("market must be one of: TW, US.")
    return normalized


def _universe_hash(members: tuple[UniverseMember, ...]) -> str:
    payload = "\n".join(f"{member.venue}|{member.symbol}" for member in members)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _classify_symbols(
    *,
    members: tuple[UniverseMember, ...],
    latest_by_symbol: dict[str, date],
    usable_expected_symbols: set[str],
    expected_trade_date: date,
) -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
    current: set[str] = set()
    partial: set[str] = set()
    stale: set[str] = set()
    missing: set[str] = set()
    for member in members:
        latest = latest_by_symbol.get(member.symbol)
        if latest is None:
            missing.add(member.symbol)
        elif latest < expected_trade_date:
            stale.add(member.symbol)
        elif member.symbol in usable_expected_symbols:
            current.add(member.symbol)
        else:
            partial.add(member.symbol)
    return (
        frozenset(current),
        frozenset(partial),
        frozenset(stale),
        frozenset(missing),
    )


def evaluate_eod_lifecycle(
    computation: CoverageComputation,
    *,
    checked_at: datetime | None = None,
) -> DatasetLifecycleEvaluation:
    lifecycle = eod_lifecycle_contract(computation.market)
    if lifecycle.dataset_id != computation.dataset_id:
        raise ValueError("coverage computation does not match lifecycle dataset")
    return evaluate_lifecycle(
        lifecycle,
        expected_date=computation.expected_trade_date,
        latest_date=computation.latest_data_date,
        checked_at=checked_at or datetime.now(timezone.utc),
        eligible=(True if computation.universe_count else False),
        partial=computation.status == "partial",
    )


def _lifecycle_detail(
    evaluation: DatasetLifecycleEvaluation,
) -> dict[str, Any]:
    return evaluation.model_dump(mode="json")


def _lifecycle_result(
    computation: CoverageComputation,
) -> dict[str, Any]:
    evaluation = evaluate_eod_lifecycle(computation)
    return {
        "dataset_lifecycle": evaluation.lifecycle.model_dump(mode="json"),
        "dataset_health": evaluation.health.model_dump(mode="json"),
        **({"published_breadth": computation.published_breadth,
            "missing_published_venues": sorted(computation.missing_published_venues),
            **({"etf_coverage": computation.etf_detail(), "collection_postcondition_met": computation.postcondition_met}
               if computation.etf_coverage is not None else {})}
           if computation.market == "TW" else {}),
    }
