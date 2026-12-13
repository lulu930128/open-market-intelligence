"""Project US Market Truth for chart and quote consumers. Refreshes delegate to the platform."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal

from app.market.calendar_status import build_us_calendar_status
from app.market_data.contracts import BarFinalization, InstrumentType, MarketSession
from app.research.technical.aggregation import aggregate_intraday_payload
from app.us_market.daily_market_state import expected_us_completed_daily_state
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.intraday_platform import USIntradayMarketPlatform
from app.us_market.intraday_read_model_cache import (
    get_us_intraday_read_cache as _get_us_intraday_cache,
)
from app.us_market.intraday_read_model_cache import (
    invalidate_us_intraday_read_cache,
    us_intraday_cache_generation,
)
from app.us_market.intraday_read_model_cache import (
    set_us_intraday_read_cache as _set_us_intraday_cache,
)
from app.us_market.market_truth import read_us_market_truth_bundle
from app.us_market.quote_projection import _build_us_capability_expectations
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.sources import normalize_us_symbol
from app.us_market.temporal_expectedness import (
    build_us_session_date_relation,
    select_us_intraday_trade_date,
)
from app.us_market.trading_calendar import (
    US_MARKET_TIMEZONE,
    previous_us_trading_day,
    us_session_close_time,
)
from sqlalchemy.orm import Session


def _valid_number(value) -> bool:
    return isinstance(value, (int, float)) and value == value


def _project_us_intraday_revision_response(
    payload: dict,
    *,
    since_revision: str | None,
) -> dict:
    response = deepcopy(payload)
    response["base_revision"] = since_revision
    response["response_mode"] = "full"
    if since_revision is not None and since_revision == response.get(
        "snapshot_revision"
    ):
        response["response_mode"] = "unchanged"
        response["points"] = []
        response["point_count"] = 0
    return response


def _attach_us_session_date_relation(
    projection: dict | None,
    *,
    previous_close_reference: dict,
    now: datetime,
    market_phase: str,
) -> dict | None:
    if not isinstance(projection, dict):
        return None
    quote_value = (
        projection.get("quote")
        if isinstance(projection.get("quote"), dict)
        else {}
    )
    relation = build_us_session_date_relation(
        quote_date=quote_value.get("trade_date"),
        completed_daily_date=previous_close_reference.get(
            "previous_close_trade_date"
        ),
        now=now,
        market_phase=market_phase,
    )
    projection["session_date_relation"] = relation
    return relation


def _us_daily_volume_totals(db: Session, *, symbol: str, now: datetime | None = None) -> dict[date, Decimal]:
    from app.us_market.daily_market_state import USInstrumentIdentityUnavailableError
    from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform

    with db.no_autoflush:
        try:
            read = USDailyOhlcvPlatform(db).read(symbol=symbol, bars=90, now=now)
        except USInstrumentIdentityUnavailableError:
            return {}
    if not read.temporal_postcondition_satisfied:
        return {}
    return {
        bar.end_at.astimezone(US_MARKET_TIMEZONE).date(): bar.volume.value
        for bar in read.result.resolved.bars
        if bar.volume is not None and bar.volume_status == "observed"
    }


def _read_us_daily_previous_close_reference(
    db: Session,
    *,
    symbol: str,
    now: datetime,
    quote_trade_date: date | None = None,
) -> tuple[dict, object | None]:
    expected_state = expected_us_completed_daily_state(now=now)
    expected_date = expected_state.expected_trade_date
    try:
        daily = USDailyOhlcvPlatform(db).read(
            symbol=symbol,
            bars=30,
            now=now,
            to_date=expected_date,
        )
    except (LookupError, ValueError):
        daily = None
    return _us_daily_close_reference(daily, now=now, quote_trade_date=quote_trade_date), daily


def _us_daily_close_reference(daily, *, now: datetime, quote_trade_date: date | None) -> dict:
    """Use the exact prior regular session of the selected trade, including late quotes."""
    expected_state = expected_us_completed_daily_state(now=now)
    expected_date = expected_state.expected_trade_date
    local_date = quote_trade_date or now.astimezone(US_MARKET_TIMEZONE).date()
    prior_regular_date = previous_us_trading_day(
        local_date,
        include_value=False,
    )
    reference = {
        "previous_close": None,
        "previous_close_source": None,
        "previous_close_trade_date": None,
        "previous_close_provider": None,
        "expected_previous_close_trade_date": expected_date.isoformat(),
        "previous_close_status": "missing",
        "prior_regular_close": None,
        "prior_regular_close_source": None,
        "prior_regular_close_trade_date": prior_regular_date.isoformat(),
        "prior_regular_close_provider": None,
        "prior_regular_close_status": "missing",
    }
    if daily is None:
        return reference
    exact = next(
        (
            bar
            for bar in reversed(daily.result.resolved.bars)
            if bar.end_at.astimezone(US_MARKET_TIMEZONE).date() == expected_date
        ),
        None,
    )
    prior_exact = next(
        (
            bar
            for bar in reversed(daily.result.resolved.bars)
            if bar.end_at.astimezone(US_MARKET_TIMEZONE).date()
            == prior_regular_date
        ),
        None,
    )
    if exact is not None:
        reference.update(
            {
                "previous_close": float(exact.close_price),
                "previous_close_source": exact.lineage.source,
                "previous_close_trade_date": expected_date.isoformat(),
                "previous_close_provider": exact.lineage.provider,
                "previous_close_status": "current",
            }
        )
    if prior_exact is not None:
        reference.update(
            {
                "prior_regular_close": float(prior_exact.close_price),
                "prior_regular_close_source": prior_exact.lineage.source,
                "prior_regular_close_provider": prior_exact.lineage.provider,
                "prior_regular_close_status": "current",
            }
        )
    return reference


def _build_us_change_reference(
    *,
    previous_close_reference: dict,
    resolved_bars: Iterable,
    market_phase: str,
    now: datetime,
) -> dict:
    """Select the phase-correct comparison base without inventing a price."""

    result = dict(previous_close_reference)
    result.update(
        {
            "current_day_regular_close": None,
            "current_day_regular_close_source": None,
            "current_day_regular_close_trade_date": None,
            "current_day_regular_close_provider": None,
            "current_day_regular_close_status": "missing",
            "change_reference_price": None,
            "change_reference_source": None,
            "change_reference_trade_date": None,
            "change_reference_provider": None,
            "change_reference_type": "unavailable",
            "change_reference_status": "missing",
            "change_reference_reason_code": "CHANGE_REFERENCE_UNAVAILABLE",
        }
    )
    local_date = now.astimezone(US_MARKET_TIMEZONE).date()
    bars = tuple(resolved_bars)
    session_close_at = datetime.combine(
        local_date,
        us_session_close_time(local_date),
        tzinfo=US_MARKET_TIMEZONE,
    )
    final_regular_bars = tuple(
        bar
        for bar in bars
        if bar.start_at.astimezone(US_MARKET_TIMEZONE).date() == local_date
        and us_session_for_timestamp(bar.start_at) is MarketSession.CONTINUOUS
        and bar.finalization is not BarFinalization.PROVISIONAL
        and bar.end_at.astimezone(US_MARKET_TIMEZONE) == session_close_at
    )
    current_day_bar = max(
        final_regular_bars,
        key=lambda bar: bar.end_at,
        default=None,
    )
    if current_day_bar is not None:
        result.update(
            {
                "current_day_regular_close": float(current_day_bar.close_price),
                "current_day_regular_close_source": current_day_bar.lineage.source,
                "current_day_regular_close_trade_date": local_date.isoformat(),
                "current_day_regular_close_provider": current_day_bar.lineage.provider,
                "current_day_regular_close_status": "current",
            }
        )
    elif (
        result.get("previous_close_status") == "current"
        and result.get("previous_close_trade_date") == local_date.isoformat()
    ):
        result.update(
            {
                "current_day_regular_close": result.get("previous_close"),
                "current_day_regular_close_source": result.get(
                    "previous_close_source"
                ),
                "current_day_regular_close_trade_date": local_date.isoformat(),
                "current_day_regular_close_provider": result.get(
                    "previous_close_provider"
                ),
                "current_day_regular_close_status": "current",
            }
        )

    def apply_reference(prefix: str, reference_type: str, reason_code: str) -> bool:
        price = result.get(prefix)
        status = result.get(f"{prefix}_status")
        if status != "current" or not _valid_number(price):
            return False
        result.update(
            {
                "change_reference_price": float(price),
                "change_reference_source": result.get(f"{prefix}_source"),
                "change_reference_trade_date": result.get(
                    f"{prefix}_trade_date"
                ),
                "change_reference_provider": result.get(f"{prefix}_provider"),
                "change_reference_type": reference_type,
                "change_reference_status": "current",
                "change_reference_reason_code": reason_code,
            }
        )
        return True

    if market_phase in {"pre_market_pending", "pre_market", "regular"}:
        if not apply_reference(
            "prior_regular_close",
            "prior_regular_close",
            "PRIOR_REGULAR_CLOSE_SELECTED",
        ):
            result["change_reference_reason_code"] = (
                "PRIOR_REGULAR_CLOSE_MISSING"
            )
    elif market_phase in {"after_hours", "post_close"}:
        if not apply_reference(
            "current_day_regular_close",
            "current_day_regular_close",
            "CURRENT_DAY_REGULAR_CLOSE_SELECTED",
        ):
            result["change_reference_reason_code"] = (
                "CURRENT_DAY_REGULAR_CLOSE_PENDING"
            )
    elif result.get("previous_close_status") == "current":
        result.update(
            {
                "change_reference_price": result.get("previous_close"),
                "change_reference_source": result.get("previous_close_source"),
                "change_reference_trade_date": result.get(
                    "previous_close_trade_date"
                ),
                "change_reference_provider": result.get(
                    "previous_close_provider"
                ),
                "change_reference_type": "last_completed_regular_close",
                "change_reference_status": "historical",
                "change_reference_reason_code": "MARKET_CLOSED",
            }
        )
    return result


def _attach_us_daily_previous_close(
    observation: dict | None,
    reference: dict,
) -> dict | None:
    if observation is None:
        return None
    fused = dict(observation)
    fused["previous_close"] = reference.get("previous_close")
    fused["previous_close_provider"] = reference.get("previous_close_provider")
    fused["previous_close_source"] = reference.get("previous_close_source")
    fused["previous_close_trade_date"] = reference.get("previous_close_trade_date")
    fused["expected_previous_close_trade_date"] = reference.get(
        "expected_previous_close_trade_date"
    )
    fused["previous_close_status"] = reference.get("previous_close_status")
    for field in (
        "prior_regular_close",
        "prior_regular_close_source",
        "prior_regular_close_trade_date",
        "prior_regular_close_provider",
        "prior_regular_close_status",
        "current_day_regular_close",
        "current_day_regular_close_source",
        "current_day_regular_close_trade_date",
        "current_day_regular_close_provider",
        "current_day_regular_close_status",
        "change_reference_price",
        "change_reference_source",
        "change_reference_trade_date",
        "change_reference_provider",
        "change_reference_type",
        "change_reference_status",
        "change_reference_reason_code",
    ):
        fused[field] = reference.get(field)
    if reference.get("previous_close_status") != "current":
        fused["limitations"] = list(
            dict.fromkeys(
                (
                    *(fused.get("limitations") or []),
                    "CANONICAL_US_DAILY_PREVIOUS_CLOSE_MISSING",
                )
            )
        )
    return fused


def _us_intraday_snapshot_revision(payload: dict) -> str:
    revision_payload = {
        "symbol": payload.get("symbol") or payload.get("stock_id"),
        "interval": payload.get("effective_interval") or payload.get("interval"),
        "session_scope": payload.get("session_scope"),
        "trade_date": (payload.get("session_coverage") or {}).get("trade_date"),
        "session_coverage": payload.get("session_coverage"),
        "session_summary": payload.get("session_summary"),
        "points": payload.get("points") or [],
        "current_observation": payload.get("current_observation"),
        "quote_identity": {
            "schema_version": (payload.get("quote_snapshot") or {}).get(
                "schema_version"
            ),
            "selected_source": (payload.get("quote_snapshot") or {}).get(
                "selected_source"
            ),
            "selected_event_at": (payload.get("quote_snapshot") or {}).get(
                "selected_event_at"
            ),
            "quote": (payload.get("quote_snapshot") or {}).get("quote"),
        },
        "previous_close": payload.get("previous_close"),
        "change_reference_price": payload.get("change_reference_price"),
        "bar_source_identity": {
            "provider": (payload.get("bar_source_status") or {}).get("provider"),
            "source": (payload.get("bar_source_status") or {}).get("source"),
            "as_of": (payload.get("bar_source_status") or {}).get("as_of"),
        },
    }
    canonical = json.dumps(
        revision_payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _missing_intraday_projection(
    *,
    normalized_symbol: str,
    session_scope: str,
    interval: str,
    now: datetime,
    since_revision: str | None,
) -> dict:
    """Preserve the public missing-data shape when no database session exists."""
    calendar_status = build_us_calendar_status(now)
    market_phase = str(calendar_status.get("phase") or "market_closed")
    instrument_type: InstrumentType | None = None

    def finalize_temporal_payload(
        payload: dict,
        *,
        quote_snapshot: dict | None,
        quote_source_status: dict | None,
        bar_source_status: dict | None,
        coverage_points: list[dict] | tuple[dict, ...] = (),
        date_selection=None,
    ) -> dict:
        if date_selection is None:
            date_selection = select_us_intraday_trade_date(
                (),
                now=now,
                market_phase=market_phase,
            )
        aggregated = aggregate_intraday_payload(
            payload,
            interval=interval,
            session_scope=session_scope,
        )
        coverage = aggregate_intraday_payload(
            {
                "points": list(coverage_points),
                "source_status": payload.get("source_status") or {},
            },
            interval=interval,
            session_scope="all",
        )
        coverage_trade_date = None
        if coverage.get("points"):
            coverage_trade_date = (
                datetime.fromisoformat(str(coverage["points"][-1]["time"]))
                .astimezone(US_MARKET_TIMEZONE)
                .date()
                .isoformat()
            )
        aggregated["session_coverage"] = {
            "trade_date": coverage_trade_date,
            "expected_trade_date": (
                date_selection.expected_trade_date.isoformat()
                if date_selection.expected_trade_date
                else None
            ),
            "latest_available_trade_date": (
                date_selection.latest_available_trade_date.isoformat()
                if date_selection.latest_available_trade_date
                else None
            ),
            "current_session_expected": date_selection.current_session_expected,
            "current_session_satisfied": date_selection.current_session_satisfied,
            "selection_reason": date_selection.selection_reason,
            "regular_point_count": int(coverage.get("regular_point_count") or 0),
            "extended_point_count": int(coverage.get("extended_point_count") or 0),
            "has_extended_hours": bool(coverage.get("has_extended_hours")),
            "requested_scope": session_scope,
            "requested_point_count": int(aggregated.get("point_count") or 0),
        }
        # These compatibility fields describe the available current-session
        # coverage, not only the requested chart slice.  Consumers that need
        # the selected view count continue to use ``point_count``.
        aggregated["regular_point_count"] = aggregated["session_coverage"][
            "regular_point_count"
        ]
        aggregated["extended_point_count"] = aggregated["session_coverage"][
            "extended_point_count"
        ]
        aggregated["has_extended_hours"] = aggregated["session_coverage"][
            "has_extended_hours"
        ]
        point_count = int(aggregated.get("point_count") or 0)
        aggregated["market_phase"] = market_phase
        aggregated["capability_expectation"] = _build_us_capability_expectations(
            market_phase=market_phase,
            session_scope=session_scope,
            instrument_type=instrument_type,
            quote_snapshot=quote_snapshot,
            quote_source_status=quote_source_status,
            bar_source_status=bar_source_status,
            point_count=point_count,
        )
        snapshot_revision = _us_intraday_snapshot_revision(aggregated)
        aggregated["snapshot_revision"] = snapshot_revision
        aggregated["snapshot_point_count"] = point_count
        aggregated["base_revision"] = None
        aggregated["latest_bar_time"] = (
            aggregated["points"][-1].get("time")
            if aggregated.get("points")
            else None
        )
        aggregated["response_mode"] = "full"
        return aggregated

    def missing_payload(
        reason: str,
        *,
        quote_snapshot: dict | None = None,
        current_observation: dict | None = None,
        current_source_status: dict | None = None,
        previous_close_reference: dict | None = None,
    ) -> dict:
        previous = previous_close_reference or {}
        bar_source_status = {
            "provider": "unresolved",
            "source": None,
            "status": "unavailable",
            "resolved_status": "missing",
            "freshness_status": "missing",
            "market_phase": market_phase,
            "is_live_window": market_phase in {"pre_market", "regular", "after_hours"},
            "as_of": None,
            "lag_seconds": None,
            "provider_snapshot_as_of": None,
            "provider_snapshot_lag_seconds": None,
            "provider_snapshot_freshness": "missing",
            "trade_state": "unknown",
            "trade_recency": "missing",
            "is_fallback": False,
            "has_usable_data": False,
            "decision_usable": False,
            "selection_reason": reason,
            "limitations": ["US_INTRADAY_CANONICAL_CACHE_MISSING"],
            "message": reason,
        }
        full_payload = finalize_temporal_payload(
            {
                "stock_id": normalized_symbol,
                "symbol": normalized_symbol,
                "source": "canonical_cache",
                "session_scope": session_scope,
                "points": [],
                "point_count": 0,
                **previous,
                "volume_pace": None,
                "quote_snapshot": quote_snapshot,
                "current_observation": current_observation,
                "current_source_status": current_source_status,
                "bar_source_status": bar_source_status,
                "source_url": None,
                "warnings": [reason],
                # Compatibility alias: source_status remains chart/bar health.
                "source_status": bar_source_status,
            },
            quote_snapshot=quote_snapshot,
            quote_source_status=current_source_status,
            bar_source_status=bar_source_status,
        )
        return _project_us_intraday_revision_response(
            full_payload,
            since_revision=since_revision,
        )

    return missing_payload("Canonical US intraday cache requires a database session.")


def _truth_source_status(
    *,
    component: dict,
    market_phase: str,
    series: dict,
    observation: dict | None = None,
) -> dict:
    health = component.get("resolved_health") or {}
    selected_event_at = health.get("selected_event_at")
    raw_freshness = str(
        (observation or {}).get("freshness")
        or component.get("freshness")
        or "unknown"
    )
    freshness = {
        "live": "current",
        "fresh": "current",
    }.get(raw_freshness, raw_freshness)
    outward_status = (
        freshness
        if freshness in {"current", "delayed", "stale", "missing"}
        else "missing"
        if health.get("selected_provider") is None
        else "unavailable"
    )
    if outward_status == "current" and (observation or {}).get("trade_recency") == "delayed":
        outward_status = "delayed"
    return {
        "provider": health.get("selected_provider") or "unresolved",
        "source": health.get("selected_source"),
        "status": outward_status,
        "resolved_status": health.get("status"),
        "freshness_status": (
            "missing"
            if freshness == "unknown" and health.get("selected_provider") is None
            else freshness
        ),
        "market_phase": market_phase,
        "is_live_window": market_phase in {"pre_market", "regular", "after_hours"},
        "as_of": selected_event_at,
        "lag_seconds": None,
        "provider_snapshot_as_of": None,
        "provider_snapshot_lag_seconds": None,
        "provider_snapshot_freshness": (
            (observation or {}).get("provider_snapshot_freshness") or "unknown"
        ),
        "trade_state": "trade_observed" if selected_event_at else "unknown",
        "trade_recency": (observation or {}).get("trade_recency") or "unknown",
        "expected_trade_date": series.get("expected_trade_date"),
        "event_trade_date": (observation or {}).get("trade_date"),
        "current_session_expected": bool(series.get("current_session_expected")),
        "current_session_satisfied": bool(series.get("current_session_satisfied")),
        "is_fallback": bool((observation or {}).get("fallback_used")),
        "has_usable_data": bool(health.get("facts_usable")),
        "decision_usable": bool(
            health.get("research_usable")
            and (observation or {}).get("research_usable")
            and outward_status == "current"
        ),
        "selection_reason": health.get("selection_reason"),
        "limitations": list(component.get("limitations") or []),
        "message": None,
    }


def _market_truth_compat_intraday_payload(
    *,
    bundle,
    session_scope: str,
    interval: str,
) -> dict:
    snapshot = bundle.snapshot.model_dump(mode="json")
    series = bundle.series.model_dump(mode="json")
    market_phase = str(snapshot.get("market_phase") or "market_closed")
    instrument = snapshot["instrument"]
    symbol = str(instrument["symbol"])
    points: list[dict] = []
    partitions = (
        ("regular_points", "regular"),
        ("pre_market_points", "pre_market"),
        ("after_hours_points", "after_hours"),
        ("close_boundary_events", "after_hours"),
    )
    for field, session in partitions:
        for point in series.get(field) or []:
            volume = point.get("volume")
            points.append(
                {
                    "time": point["start_at"],
                    "session": session,
                    "provider": point.get("provider"),
                    "source": point.get("source"),
                    "observation_id": point.get("observation_id"),
                    "price": float(point["close_price"]),
                    "volume": int(float(volume)) if volume is not None else None,
                    "volume_status": point.get("volume_status"),
                    "open": float(point["open_price"]),
                    "high": float(point["high_price"]),
                    "low": float(point["low_price"]),
                    "finalized": point.get("finalization") in {"final", "corrected"},
                    "is_partial": point.get("finalization") not in {"final", "corrected"},
                }
            )
    points.sort(key=lambda point: str(point["time"]))
    selected_points = [
        point
        for point in points
        if session_scope == "all"
        or session_scope == "regular" and point["session"] == "regular"
        or session_scope == "extended" and point["session"] != "regular"
    ]
    component = snapshot["health"]["intraday"]
    headline = snapshot.get("headline_observation")
    quote_observation = snapshot.get("quote_observation")
    intraday_observation = snapshot.get("intraday_observation")
    current = snapshot.get("current_observation") or headline
    current_source_status = _truth_source_status(
        component=snapshot["health"]["quote"] if current and current.get("kind") == "quote" else component,
        market_phase=market_phase,
        series=series,
        observation=current,
    )
    bar_source_status = _truth_source_status(
        component=component,
        market_phase=market_phase,
        series=series,
        observation=intraday_observation,
    )
    if scoped := series.get("scoped_observation"):
        resolved_health = {**component["resolved_health"], "selected_event_at": scoped["event_at"],
                           "selected_provider": scoped["selected_provider"], "selected_source": scoped["selected_source"],
                           "selection_reason": scoped["selection_reason"], "research_usable": scoped["research_usable"]}
        bar_source_status = _truth_source_status(component={**component, "resolved_health": resolved_health,
            "limitations": series.get("limitations") or []}, market_phase=market_phase, series=series, observation=scoped)
    sources = sorted({p["source"] for p in selected_points if p.get("source")})
    if series.get("scoped_observation"):
        bar_source_status["contributing_sources"] = sources
    headline_reference = next(
        (
            item
            for item in snapshot.get("comparison_references") or []
            if item.get("purpose") == "headline_change"
        ),
        {},
    )
    headline_metric = next(
        (
            item
            for item in snapshot.get("change_metrics") or []
            if item.get("purpose") == "headline_change"
        ),
        {},
    )
    reference_evidence = next(
        (
            item
            for item in snapshot.get("close_evidence") or []
            if item.get("evidence_id") == headline_reference.get("evidence_id")
        ),
        {},
    )
    reference_price = headline_reference.get("price")
    reference_trade_date = headline_reference.get("reference_trade_date")
    if reference_evidence.get("evidence_kind") == "provider_previous_close_hint":
        reference_price = None
        reference_trade_date = None
    provider_hint = next(
        (
            item
            for item in snapshot.get("close_evidence") or []
            if item.get("evidence_kind") == "provider_previous_close_hint"
        ),
        {},
    )
    current_observation = None
    if current is not None:
        current_observation = {
            "value": float(current["price"]),
            "observed_at": current.get("event_at"),
            "confirmed_at": current.get("fetched_at"),
            "price_semantics": (
                "resolved_quote_last_trade"
                if current.get("kind") == "quote"
                else "resolved_intraday_bar_close"
            ),
            "provider": current.get("selected_provider"),
            "source": current.get("selected_source"),
            "status": current.get("freshness") or "unknown",
            "is_fallback": bool(current.get("fallback_used")),
            "limitations": list(current.get("limitations") or []),
            "previous_close": float(reference_price) if reference_price is not None else None,
            "previous_close_provider": reference_evidence.get("provider"),
            "previous_close_source": reference_evidence.get("source"),
            "previous_close_trade_date": reference_trade_date,
            "expected_previous_close_trade_date": reference_trade_date,
            "previous_close_status": "current" if reference_price is not None else "missing",
            "change_reference_price": float(reference_price) if reference_price is not None else None,
            "change_reference_source": reference_evidence.get("source") or "us_market_truth",
            "change_reference_trade_date": reference_trade_date,
            "change_reference_provider": reference_evidence.get("provider"),
            "change_reference_type": "headline_change",
            "change_reference_status": "current" if reference_price is not None else "missing",
            "change_reference_reason_code": headline_reference.get("reason_code") or "CHANGE_REFERENCE_UNAVAILABLE",
            "freshness_status": current.get("freshness") or "unknown",
            "decision_usable": bool(current.get("research_usable")),
        }
    quote_source_status = _truth_source_status(
        component=snapshot["health"]["quote"],
        market_phase=market_phase,
        series=series,
        observation=quote_observation,
    )
    quote_source_status["current_session_satisfied"] = bool(
        quote_observation
        and quote_observation.get("trade_date") == series.get("expected_trade_date")
    )
    quote_snapshot = {
        "kind": "us_resolved_quote",
        "schema_version": "omi.market.us_truth_quote_compat.v1",
        "compatibility_schema_versions": ["omi.market.us_resolved_quote.v1"],
        "status": quote_source_status["status"],
        "selected_provider": (quote_observation or {}).get("selected_provider"),
        "selected_source": (quote_observation or {}).get("selected_source"),
        "selected_session": (quote_observation or {}).get("session"),
        "selected_event_at": (quote_observation or {}).get("event_at"),
        "fallback_used": bool((quote_observation or {}).get("fallback_used")),
        "selection_reason": (quote_observation or {}).get("selection_reason"),
        "facts_usable": bool((quote_observation or {}).get("display_usable")),
        "research_usable": quote_source_status["decision_usable"],
        "limitations": list(snapshot["health"]["quote"].get("limitations") or []),
        "candidates": [],
        "eligible_providers": [],
        "eligible_provider_count": 0,
        "single_source": True,
        "quote": (
            {
                "market": "US",
                "symbol": symbol,
                "venue": instrument.get("venue"),
                "instrument_type": instrument.get("instrument_type"),
                "trade_date": quote_observation.get("trade_date"),
                "currency": quote_observation.get("currency"),
                "state": "available",
                "trade_state": "trade_observed",
                "last_trade_price": quote_observation.get("price"),
                "previous_close": reference_price,
                "previous_close_trade_date": reference_trade_date,
                "previous_close_source": reference_evidence.get("source"),
                "previous_close_provider": reference_evidence.get("provider"),
                "previous_close_price_basis": reference_evidence.get("price_basis"),
                "previous_close_reason_code": headline_reference.get("reason_code") or "CHANGE_REFERENCE_UNAVAILABLE",
                "provider_previous_close_hint": provider_hint.get("price"),
                "provider_previous_close_hint_trade_date": provider_hint.get("trade_date"),
                "provider_previous_close_hint_price_basis": provider_hint.get("price_basis"),
                "provider_previous_close_hint_limitations": provider_hint.get("limitations", []),
                "event_at": quote_observation.get("event_at"),
                "fetched_at": quote_observation.get("fetched_at"),
            }
            if quote_observation is not None
            else None
        ),
        "market_phase": market_phase,
        "source_status": quote_source_status,
        "session_date_relation": build_us_session_date_relation(
            quote_date=(quote_observation or {}).get("trade_date"),
            completed_daily_date=reference_trade_date,
            now=datetime.fromisoformat(str(snapshot["evaluated_at"])),
            market_phase=market_phase,
        ),
    }
    source = ("multiple_sources" if len(sources) > 1 else bar_source_status.get("source")
              or bar_source_status.get("provider") or "us_market_truth")
    payload = aggregate_intraday_payload(
        {
            "stock_id": symbol,
            "symbol": symbol,
            "source": source,
            "interval": "1m",
            "session_scope": session_scope,
            "points": selected_points,
            "source_status": bar_source_status,
        },
        interval=interval,
        session_scope=session_scope,
        evaluated_at=bundle.snapshot.evaluated_at,
    )
    payload.update(
        {
            "source_interval": "1m",
            "market_phase": market_phase,
            "session_scope": session_scope,
            "regular_point_count": len(series.get("regular_points") or []),
            "extended_point_count": len(series.get("pre_market_points") or [])
            + len(series.get("after_hours_points") or []) + len(series.get("close_boundary_events") or []),
            "has_extended_hours": bool(
                series.get("pre_market_points") or series.get("after_hours_points") or series.get("close_boundary_events")
            ),
            "session_coverage": {
                **(series.get("requested_session_coverage") or {}),
                "trade_date": series.get("trade_date"),
                "expected_trade_date": series.get("expected_trade_date"),
                "latest_available_trade_date": series.get("latest_available_trade_date"),
                "current_session_expected": series.get("current_session_expected"),
                "current_session_satisfied": series.get("current_session_satisfied"),
                "selection_reason": series.get("selection_reason"),
                "regular_point_count": len(series.get("regular_points") or []),
                "extended_point_count": len(series.get("pre_market_points") or [])
                + len(series.get("after_hours_points") or []) + len(series.get("close_boundary_events") or []),
                "has_extended_hours": bool(
                    series.get("pre_market_points") or series.get("after_hours_points") or series.get("close_boundary_events")
                ),
                "requested_scope": session_scope,
                "requested_point_count": int(payload.get("point_count") or 0),
            },
            "previous_close": float(reference_price) if reference_price is not None else None,
            "previous_close_source": reference_evidence.get("source") or "us_market_truth",
            "previous_close_trade_date": reference_trade_date,
            "previous_close_provider": reference_evidence.get("provider"),
            "expected_previous_close_trade_date": reference_trade_date,
            "previous_close_status": "current" if reference_price is not None else "missing",
            "change_reference_price": float(reference_price) if reference_price is not None else None,
            "change_reference_source": reference_evidence.get("source") or "us_market_truth",
            "change_reference_trade_date": reference_trade_date,
            "change_reference_provider": reference_evidence.get("provider"),
            "change_reference_type": "headline_change",
            "change_reference_status": "current" if reference_price is not None else "missing",
            "change_reference_reason_code": headline_reference.get("reason_code") or "CHANGE_REFERENCE_UNAVAILABLE",
            "current_observation": current_observation,
            "current_source_status": current_source_status,
            "bar_source_status": bar_source_status,
            "source_status": bar_source_status,
            "quote_snapshot": quote_snapshot,
            "volume_unit": "shares" if instrument.get("instrument_type") != "index" else None,
            "volume_semantics": "interval_trade_volume",
            "volume_status": payload.get("volume_status") or "not_provided",
            "volume_coverage": {
                "point_count": len(selected_points),
                "observed_count": sum(point.get("volume") is not None for point in selected_points),
            },
            "volume_pace": None,
            "capability_expectation": _build_us_capability_expectations(
                market_phase=market_phase,
                session_scope=session_scope,
                instrument_type=InstrumentType(str(instrument.get("instrument_type"))),
                quote_snapshot=quote_snapshot,
                quote_source_status=_truth_source_status(
                    component=snapshot["health"]["quote"],
                    market_phase=market_phase,
                    series=series,
                    observation=quote_observation,
                ),
                bar_source_status=bar_source_status,
                point_count=int(payload.get("point_count") or 0),
            ),
            "source_url": None,
            "warnings": list(dict.fromkeys(series.get("limitations") or [])),
            "truth_revision": snapshot.get("truth_revision"),
            "headline_change": headline_metric,
        }
    )
    quote_snapshot["capability_expectation"] = payload["capability_expectation"].get(
        "quote.snapshot"
    )
    if current_observation is not None and reference_price is None:
        current_observation["limitations"] = list(
            dict.fromkeys(
                (
                    *current_observation.get("limitations", []),
                    "CANONICAL_US_DAILY_PREVIOUS_CLOSE_MISSING",
                )
            )
        )
    from app.us_market.historical_intraday import (
        USIntradayRequestedScope,
        requested_us_intraday_scope,
    )
    series_scope = (
        requested_us_intraday_scope(
            series["trade_date"], now=bundle.snapshot.evaluated_at, session_scope=session_scope,
        )
        if series.get("trade_date") else None
    )
    if (
        series.get("regular_session_completed")
        and series_scope is not None
        and series_scope.scope is USIntradayRequestedScope.COMPLETED_HISTORY
    ):
        coverage = series.get("regular_session_coverage") or {}
        # Transport the canonical completed-session result; do not infer
        # completeness from a continuous returned prefix or market phase.
        if session_scope == "regular":
            payload["session_coverage"].update(coverage)
        else:
            payload["session_coverage"]["regular_coverage_status"] = coverage.get("coverage_status")
        payload["requested_trade_date"] = series.get("trade_date")
        payload["is_historical"] = True
        payload["is_partial"] = payload["session_coverage"].get("coverage_status") != "complete"
        payload["is_live"] = False
        payload["decision_usable"] = False
        for point in payload.get("points") or []:
            point["decision_usable"] = False
        bar_source_status.update(
            requested_trade_date=series.get("trade_date"),
            is_historical=True,
            is_partial=payload["is_partial"],
            is_live=False,
            decision_usable=False,
            session_coverage=payload["session_coverage"],
        )
    payload["session_summary"] = bundle.session_summary.model_dump(mode="json") if bundle.session_summary else None
    payload["volume_pace"] = bundle.volume_pace
    payload["snapshot_revision"] = _us_intraday_snapshot_revision(payload)
    payload["snapshot_point_count"] = int(payload.get("point_count") or 0)
    payload["base_revision"] = None
    payload["latest_bar_time"] = (
        payload["points"][-1].get("time") if payload.get("points") else None
    )
    payload["response_mode"] = "full"
    return payload


def get_us_intraday_trend(
    *,
    symbol: str,
    session_scope: str = "regular",
    interval: str = "1m",
    db: Session | None = None,
    persist_history: bool = True,
    since_revision: str | None = None,
    bypass_read_cache: bool = False,
    trade_date: date | str | None = None,
    now: datetime | None = None,
) -> dict:
    """Read the canonical US Market Truth or explicit historical scope."""

    del persist_history
    if session_scope not in {"regular", "extended", "all"}:
        raise ValueError("session_scope must be one of: regular, extended, all.")
    if interval not in {"1m", "5m", "15m", "30m", "1h", "4h"}:
        raise ValueError("unsupported US intraday interval")
    normalized_symbol = normalize_us_symbol(symbol)
    requested_at = now or datetime.now(timezone.utc)
    requested_scope = None
    if trade_date is not None:
        from app.us_market.historical_intraday import (
            USIntradayRequestedScope,
            requested_us_intraday_scope,
        )
        requested_scope = requested_us_intraday_scope(
            trade_date, now=requested_at, session_scope=session_scope,
        )
        if db is None:
            raise ValueError("explicit intraday requires canonical database context")
        if requested_scope.scope is USIntradayRequestedScope.INELIGIBLE:
            raise ValueError(requested_scope.reason_code)
        if requested_scope.scope is USIntradayRequestedScope.COMPLETED_HISTORY:
            from app.us_market.market_truth import read_us_historical_intraday_trend
            historical = read_us_historical_intraday_trend(
                db, symbol=normalized_symbol, trade_date=trade_date,
                evaluated_at=requested_at, session_scope=session_scope, interval=interval,
            )
            historical["snapshot_revision"] = _us_intraday_snapshot_revision(historical)
            historical["snapshot_point_count"] = historical["point_count"]
            historical["latest_bar_time"] = (historical.get("latest_point") or {}).get("time")
            return _project_us_intraday_revision_response(historical, since_revision=since_revision)
    if db is None:
        return _missing_intraday_projection(
            normalized_symbol=normalized_symbol,
            session_scope=session_scope,
            interval=interval,
            now=requested_at,
            since_revision=since_revision,
        )
    market_phase = str(build_us_calendar_status(requested_at).get("phase") or "market_closed")
    cache_key = (
        id(db.get_bind()),
        normalized_symbol,
        session_scope,
        interval,
        market_phase,
        requested_at.astimezone(US_MARKET_TIMEZONE).date(),
    )
    cache_generation = us_intraday_cache_generation(normalized_symbol)
    cached_payload = None if bypass_read_cache else _get_us_intraday_cache(cache_key)
    if cached_payload is None:
        bundle = read_us_market_truth_bundle(
            db,
            symbol=normalized_symbol,
            evaluated_at=requested_at,
            requested_scope=session_scope,
            include_session_summary=True,
        )
        cached_payload = _market_truth_compat_intraday_payload(
            bundle=bundle,
            session_scope=session_scope,
            interval=interval,
        )
        _set_us_intraday_cache(cache_key, cached_payload, expected_generation=cache_generation)
    payload = _project_us_intraday_revision_response(
        cached_payload,
        since_revision=since_revision,
    )
    if requested_scope is not None:
        payload["requested_trade_date"] = requested_scope.trade_date.isoformat()
    return payload


def get_us_quote_snapshot(
    db: Session,
    *,
    symbol: str,
    now: datetime | None = None,
) -> dict:
    """Compatibility Quote facade over the canonical US Market Truth owner."""
    requested_at = now or datetime.now(timezone.utc)
    bundle = read_us_market_truth_bundle(
        db,
        symbol=normalize_us_symbol(symbol),
        evaluated_at=requested_at,
        requested_scope="all",
    )
    return _market_truth_compat_intraday_payload(
        bundle=bundle,
        session_scope="all",
        interval="1m",
    )["quote_snapshot"]


def refresh_us_quote_snapshot(
    db: Session,
    *,
    symbol: str,
    require_live: bool = False,
    max_provider_calls: int | None = None,
) -> dict:
    requested_at = datetime.now(timezone.utc)
    refreshed = USIntradayMarketPlatform(db).refresh_quote(
        symbol=symbol,
        now=requested_at,
        require_live=require_live,
        max_provider_calls=max_provider_calls,
    )
    projection = get_us_quote_snapshot(
        db,
        symbol=symbol,
        now=requested_at,
    )
    return {
        **projection,
        "acquisition": refreshed.result.acquisition.model_dump(mode="json"),
        "persistence": refreshed.result.persistence.model_dump(mode="json"),
        "dataset_health": (
            refreshed.result.dataset_health.model_dump(mode="json")
            if refreshed.result.dataset_health is not None
            else None
        ),
    }


def refresh_us_intraday_bars(
    db: Session,
    *,
    symbol: str,
    require_live: bool = False,
    max_provider_calls: int | None = None,
    trade_date: date | str | None = None,
    session_scope: str = "regular",
) -> dict:
    refreshed = USIntradayMarketPlatform(db).refresh_intraday_bars(
        symbol=symbol,
        bars=5000,
        require_live=require_live,
        max_provider_calls=max_provider_calls,
        **({"trade_date": trade_date, "session_scope": session_scope} if trade_date is not None else {}),
    )
    invalidate_us_intraday_read_cache(symbol)
    return {
        **refreshed.projection,
        "acquisition": refreshed.result.acquisition.model_dump(mode="json"),
        "persistence": refreshed.result.persistence.model_dump(mode="json"),
        "dataset_health": (
            refreshed.result.dataset_health.model_dump(mode="json")
            if refreshed.result.dataset_health is not None
            else None
        ),
    }
