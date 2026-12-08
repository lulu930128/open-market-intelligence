"""Cache-only US research projections built from resolved market evidence."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.config import settings

from app.db.models import (
    USCorporateAction,
    USStockMaster,
)
from app.market_data.contracts import InstrumentType
from app.research.coverage import build_market_coverage_gate
from app.research.technical import (
    US_DAILY_PROFILE,
    US_INDEX_DAILY_PROFILE,
    build_technical_indicators,
    build_technical_structure,
)
from app.us_market.daily_market_state import (
    resolve_us_instrument_identity,
    requested_us_completed_daily_state,
)
from app.us_market.daily_ohlcv_chart import read_us_daily_ohlcv_chart
from app.us_market.corporate_event_schemas import USCorporateActionCoverageRead
from app.us_market.corporate_action_history import analysis_prices, read_coverage
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE
from app.us_market.classification import read_us_classification
from app.us_market.resolved_reads import (
    US_RESOLVED_DAILY_MAX_BARS,
    read_resolved_us_daily_bars_for_symbol,
)
from app.us_market.sources import normalize_us_symbol
from app.us_market.trading_calendar import (
    expected_us_daily_price_date,
    US_MARKET_TIMEZONE,
)


US_RESEARCH_SCHEMA_VERSION = "omi.us_market.research.v1"


def _raw_daily_points(bars):
    return [{
        "time": datetime.fromisoformat(bar["end_at"]).astimezone(US_MARKET_TIMEZONE).date().isoformat(),
        **{field: float(bar[field + "_price"]) for field in ("open", "high", "low", "close")},
        "volume": float(bar["volume"]) if bar.get("volume") is not None else None,
    } for bar in bars]


def _relative_strength(db, points, basis, cutoff):
    from app.us_market.history_platform import required_dates
    benchmark = settings.us_equity_relative_strength_benchmark.strip().upper()
    periods = 20
    result = {"benchmark_symbol": benchmark or None, "period_sessions": periods,
              "method": "symbol_return_minus_benchmark_return_percentage_points",
              "status": "unavailable", "value": None}
    if not benchmark or len(points) <= periods:
        return result
    try:
        evidence = read_resolved_us_daily_bars_for_symbol(db, symbol=benchmark, bars=periods + 1,
                                                          now=cutoff, expected_trade_date=basis)
    except LookupError:
        return result
    rows = evidence.get("bars") or []
    if not evidence.get("is_current") or not evidence.get("coverage_postcondition_satisfied") or not all(
        row.get("price_basis") == "raw" for row in rows
    ):
        return result
    dates = [str(day) for day in required_dates(basis, periods + 1)]
    proof = read_coverage(db, symbol=benchmark, start=date.fromisoformat(dates[0]), end=basis, cutoff=cutoff)
    reference, reasons = analysis_prices(_raw_daily_points(rows), proof, basis=basis)
    sample = points[-len(dates):]
    if reasons or [p["time"] for p in reference] != dates or [p["time"] for p in sample] != dates:
        return result
    return {**result, "status": "available", "from_date": dates[0], "to_date": dates[-1],
            "value": 100 * (sample[-1]["close"] / sample[0]["close"] - reference[-1]["close"] / reference[0]["close"]),
            "benchmark_provider": evidence["selected_provider"], "benchmark_checkpoint_id": proof["checkpoint_id"],
            "price_basis": "corporate_action_adjusted_as_of_session"}


def _coverage_gate(db: Session, *, expected_trade_date, now: datetime) -> dict[str, Any]:
    coverage = US_FULL_MARKET_EOD_LIFECYCLE.compute_coverage(
        db,
        expected_trade_date=expected_trade_date,
    )
    observed_count = len(coverage.members)
    fresh_count = len(coverage.current_symbols)
    latest_master_update = db.query(func.max(USStockMaster.updated_at)).scalar()
    version_suffix = (
        latest_master_update.isoformat()
        if isinstance(latest_master_update, datetime)
        else "empty"
    )
    gate = build_market_coverage_gate(
        market="US",
        universe_id="us_stock_master.active",
        universe_version=f"us_stock_master.active.v1@{version_suffix}",
        as_of=expected_trade_date.isoformat(),
        expected_count=None,
        observed_count=observed_count,
        fresh_count=fresh_count,
        universe_complete=False,
    )
    gate["classification_coverage"] = read_us_classification(db, now=now)["coverage"]
    return gate


def _advanced_daily_evidence(requested, points, *, usable, relative, basis, lineage, reason):
    """Use the existing completed-bar research algorithms with US inputs and lineage."""
    from app.market.technical_evidence import (build_anchored_vwap, build_breakout_evidence,
        build_swing_evidence, calculate_canonical_indicator_points)
    from app.market.technical_parameters import get_technical_analysis_parameters
    output = {}
    for capability in requested:
        method = capability.removeprefix("technical.")
        if method not in {"breakout", "anchored_vwap", "relative_strength"}:
            continue
        evidence = {"status": "missing", "warnings": [reason or "US_COMPLETED_ADJUSTED_DAILY_INPUT_UNAVAILABLE"]}
        if usable:
            if method == "relative_strength" and relative and relative["status"] == "available":
                evidence = {"status": "ready", "method": relative["method"], "benchmark": relative["benchmark_symbol"],
                    "aligned_trade_date_count": relative["period_sessions"] + 1,
                    "horizons": {"20d": {"from_date": relative["from_date"], "to_date": relative["to_date"],
                        "excess_return_pct": relative["value"], "status": "ready"}},
                    "source_refs": [lineage, {"symbol": relative["benchmark_symbol"],
                        "provider": relative["benchmark_provider"], "action_checkpoint_id": relative["benchmark_checkpoint_id"]}]}
            elif method == "relative_strength":
                evidence["warnings"] = ["US_MATCHED_BENCHMARK_WINDOW_OR_ACTION_PROOF_MISSING"]
            elif method == "breakout":
                parameters = get_technical_analysis_parameters()
                indicator_points = calculate_canonical_indicator_points(points, parameters=parameters, interval="1d",
                    method_ids=frozenset({"volume_ma", "pvo", "support_resistance"}))
                evidence = build_breakout_evidence(points, indicator_points, parameters=parameters,
                    corporate_action_contract={"coverage_status": "complete", "suppression_dates": []})
            elif method == "anchored_vwap":
                swings = build_swing_evidence(points)
                evidence = build_anchored_vwap(points, swings)
                pivots = swings.get("pivots") or []
                if pivots and any(point.get("volume") is None for point in points[pivots[-1]["pivot_index"]:]):
                    evidence.update(status="partial", value=None, warnings=["US_ANCHORED_VOLUME_INCOMPLETE"])
        output[method] = {**evidence, "kind": f"us_technical_{method}", "schema_version": f"us.technical.{method}.v1",
            "as_of": basis.isoformat() if usable else None,
            "price_basis": "corporate_action_adjusted_as_of_session" if usable else "unqualified",
            "source_refs": evidence.get("source_refs") or [lineage]}
    return output


def build_us_market_research(
    db: Session,
    *,
    symbol: str,
    bars: int = 260,
    now: datetime | None = None,
    include_market_coverage: bool = True,
    include_daily_ohlcv: bool = True,
    timeframe: str = "daily",
    to_date: date | None = None,
    advanced_capabilities: set[str] | None = None,
) -> dict[str, Any]:
    """Build bounded research from cache only; never fetch or persist provider data."""

    if bars < 1 or bars > US_RESOLVED_DAILY_MAX_BARS:
        raise ValueError(
            f"bars must be between 1 and {US_RESOLVED_DAILY_MAX_BARS}"
        )
    normalized_symbol = normalize_us_symbol(symbol)
    resolved_now = now or datetime.now(timezone.utc)
    if resolved_now.tzinfo is None or resolved_now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    expected_trade_date = expected_us_daily_price_date(now=resolved_now)
    requested_state = (
        requested_us_completed_daily_state(trade_date=to_date, now=resolved_now)
        if to_date is not None else None
    )
    request_reason = None
    if requested_state is not None:
        expected_trade_date = requested_state.expected_trade_date
        if not requested_state.eligible:
            request_reason = requested_state.reason_code
        elif timeframe != "daily":
            request_reason = "US_HISTORICAL_TECHNICAL_TIMEFRAME_UNSUPPORTED"
    if timeframe not in {"daily", "weekly", "monthly"}:
        raise ValueError("timeframe must be one of: daily, weekly, monthly.")
    coverage_gate = (
        _coverage_gate(
            db,
            expected_trade_date=expected_trade_date,
            now=resolved_now,
        )
        if include_market_coverage and to_date is None
        else {
            "kind": "market_coverage_reference",
            "schema_version": "omi.us_market.coverage_reference.v1",
            "status": "unavailable",
            "snapshot_id": None,
            "as_of": None,
            "reason_codes": ["US_MARKET_COVERAGE_SNAPSHOT_UNAVAILABLE"],
        }
    )
    missing: list[str] = []
    warnings: list[str] = []
    daily_ohlcv: dict[str, Any] = {}
    identity = None
    try:
        identity = resolve_us_instrument_identity(db, normalized_symbol)
        daily_ohlcv = {} if request_reason else (
            read_resolved_us_daily_bars_for_symbol(
                db=db,
                symbol=normalized_symbol,
                expected_trade_date=expected_trade_date,
                now=resolved_now,
                bars=bars,
            )
            if timeframe == "daily"
            else read_us_daily_ohlcv_chart(
                db,
                symbol=normalized_symbol,
                timeframe=timeframe,
                bars=bars,
                now=resolved_now,
            )
        )
        if not daily_ohlcv:
            missing.append("resolved_daily_ohlcv")
    except LookupError as exc:
        missing.append("instrument_identity")
        warnings.append(str(exc))

    if to_date is not None and request_reason is None and (
        daily_ohlcv.get("latest_trade_date") != to_date.isoformat()
        or daily_ohlcv.get("is_current") is not True
    ):
        request_reason = "US_DAILY_REQUESTED_SESSION_EVIDENCE_MISSING"

    is_index = bool(
        identity is not None
        and identity.instrument.instrument_type is InstrumentType.INDEX
    )
    corporate_action_count = (
        0
        if is_index
        else int(
            db.query(func.count(USCorporateAction.id))
            .filter(USCorporateAction.symbol == normalized_symbol)
            .scalar()
            or 0
        )
    )
    # Company corporate actions are not applicable to index observations. For
    # stocks/ETFs, event rows prove observations but not complete coverage.
    corporate_action_evidence = USCorporateActionCoverageRead(
        applicability="not_applicable" if is_index else "required",
        status="not_applicable" if is_index else "unknown",
        observed_event_count=corporate_action_count,
        reason_codes=[] if is_index else ["CORPORATE_ACTION_INTERVAL_PROOF_MISSING"],
    )
    technical_profile = US_INDEX_DAILY_PROFILE if is_index else US_DAILY_PROFILE
    if timeframe != "daily":
        technical_profile = replace(
            technical_profile,
            profile_id=f"{technical_profile.profile_id}.{timeframe}",
            profile_version=f"{technical_profile.profile_version}.{timeframe}.v1",
            timeframe={"weekly": "1w", "monthly": "1mo"}[timeframe],
        )
    resolved_bars = next(
        (
            daily_ohlcv.get(key)
            for key in ("bars", "points")
            if isinstance(daily_ohlcv.get(key), list)
        ),
        [],
    )
    if request_reason:
        # Keep upstream diagnostics, but never compute a requested-date result
        # from an older session or an unreleased/future canonical observation.
        resolved_bars = []
        missing.append(request_reason)
        warnings.append(request_reason)
    lineage = {
        "selected_provider": daily_ohlcv.get("selected_provider"),
        "selected_source": daily_ohlcv.get("selected_source"),
        "selected_event_at": daily_ohlcv.get("selected_event_at"),
        "fallback_used": daily_ohlcv.get("fallback_used"),
        "selection_reason": daily_ohlcv.get("selection_reason"),
    }
    adjustment_reasons = []
    relative_strength = None
    if timeframe == "daily" and not is_index and resolved_bars and all(
        bar.get("price_basis") == "raw" and bar.get("end_at") for bar in resolved_bars
    ):
        raw_points = _raw_daily_points(resolved_bars)
        proof = read_coverage(db, symbol=normalized_symbol, start=date.fromisoformat(raw_points[0]["time"]),
                              end=expected_trade_date, cutoff=resolved_now)
        if proof["status"] == "complete":
            corporate_action_evidence = USCorporateActionCoverageRead(
                status="complete", observed_event_count=len(proof["events"]),
                observed_event_scope="provider_query_interval", completeness_checkpoint=proof["checkpoint_id"],
                raw_result_ids=proof["raw_result_ids"], from_date=proof["from_date"], to_date=proof["to_date"],
                limitations=proof["limitations"], reason_codes=[],
            )
            adjusted, adjustment_reasons = analysis_prices(raw_points, proof, basis=expected_trade_date)
            if not adjustment_reasons:
                resolved_bars = adjusted
                technical_profile = replace(technical_profile, price_basis="corporate_action_adjusted_as_of_session")
                relative_strength = _relative_strength(db, adjusted, expected_trade_date, resolved_now)
                if relative_strength["benchmark_symbol"]:
                    technical_profile = replace(technical_profile, benchmark_symbol=relative_strength["benchmark_symbol"],
                                                benchmark_status="configured_us_equity")
            lineage["corporate_action_checkpoint_id"] = proof["checkpoint_id"]
            warnings.extend(adjustment_reasons)
    indicators = build_technical_indicators(
        market="US",
        symbol=normalized_symbol,
        bars=resolved_bars,
        profile=technical_profile,
        freshness_status=(
            "fresh"
            if daily_ohlcv.get("is_current") is True
            and daily_ohlcv.get("research_usable") is True
            and daily_ohlcv.get("selected_event_at")
            else "missing"
        ),
        resolved_facts_usable=daily_ohlcv.get("facts_usable") is True,
        corporate_action_coverage="adjustment_unresolved" if adjustment_reasons else corporate_action_evidence.status,
        lineage=lineage,
    )
    advanced = {}
    if advanced_capabilities:
        usable = bool(technical_profile.price_basis == "corporate_action_adjusted_as_of_session"
                      and daily_ohlcv.get("research_usable") is True
                      and daily_ohlcv.get("is_current") is True and daily_ohlcv.get("coverage_postcondition_satisfied")
                      and not request_reason and resolved_bars)
        advanced = _advanced_daily_evidence(advanced_capabilities, resolved_bars, usable=usable,
            relative=relative_strength, basis=expected_trade_date, lineage=lineage, reason=request_reason)
    if to_date is not None:
        indicators["requested_trade_date"] = to_date.isoformat()
        indicators["temporal_semantics"] = "historical_completed_session"
        indicators["request_status"] = (
            "pending" if request_reason == "US_DAILY_REQUESTED_SESSION_NOT_RELEASED"
            else "unsupported" if request_reason in {
                "US_DAILY_REQUESTED_DATE_NOT_TRADING_SESSION",
                "US_HISTORICAL_TECHNICAL_TIMEFRAME_UNSUPPORTED",
            }
            else "missing" if request_reason else "available"
        )
        if request_reason:
            indicators["quality"]["reason_codes"].append(request_reason)
        else:
            indicators["as_of"] = to_date.isoformat()
    structure = build_technical_structure(
        indicators=indicators,
        bars=resolved_bars,
        profile=technical_profile,
    )
    if relative_strength is not None:
        structure["relative_strength"] = relative_strength
        if relative_strength["status"] != "available":
            structure.setdefault("limitations", []).append("RELATIVE_STRENGTH_MATCHED_BENCHMARK_UNAVAILABLE")
    if to_date is not None:
        for key in ("requested_trade_date", "temporal_semantics", "request_status"):
            structure[key] = indicators[key]
    if indicators["quality"]["decision_usable"] is not True:
        warnings.append(
            "US technical evidence is not decision-usable; quality reason codes remain visible."
        )
    return {
        "kind": "us_market_research",
        "schema_version": US_RESEARCH_SCHEMA_VERSION,
        "market": "US",
        "symbol": normalized_symbol,
        "timeframe": timeframe,
        "status": indicators["status"],
        "as_of": indicators.get("as_of"),
        "requested_trade_date": to_date.isoformat() if to_date is not None else None,
        "daily_ohlcv": daily_ohlcv if include_daily_ohlcv else {},
        "technical_indicators": indicators,
        "technical_advanced": advanced,
        "technical_structure": structure,
        "corporate_action_coverage": corporate_action_evidence.model_dump(mode="json"),
        "market_coverage": coverage_gate,
        "missing": missing,
        "warnings": warnings,
    }


__all__ = ["US_RESEARCH_SCHEMA_VERSION", "build_us_market_research"]
