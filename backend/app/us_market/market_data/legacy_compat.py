"""Quarantined pre-Foundation contracts for migration regression tests.

No runtime consumer may import this module. Remove the remaining reference
cases as the canonical fixtures cover their historical payloads, transaction
failures and shadow comparisons. Never register these functions as providers."""
from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

import requests
from app.config import settings
from app.db.session import SessionLocal
from app.market.calendar_status import build_us_calendar_status
from app.market.ohlc_overlay import (
    aggregate_ohlc_points,
    append_intraday_overlay,
    point_date,
)
from app.market.stock_volume_pace import mutate_market_intraday_history
from app.market_data.contracts import InstrumentKey, InstrumentType, Market
from app.us_market.chart_projection import (
    filter_ohlc_source_rows as _filter_us_ohlc_source_rows,
)
from app.us_market.chart_projection import (
    has_newer_untrusted_rows as _has_newer_untrusted_us_daily_rows,
)
from app.us_market.chart_projection import (
    is_sparse_daily_ohlc_shape as _is_sparse_daily_ohlc_shape,
)
from app.us_market.chart_projection import (
    is_yahoo_range_max_record as _is_yahoo_range_max_record,
)
from app.us_market.chart_projection import (
    ohlc_point as _us_ohlc_point,
)
from app.us_market.errors import USMarketConfigurationError, USMarketDataFetchError
from app.us_market.intraday_projection import _valid_number, get_us_intraday_trend
from app.us_market.market_data_canary import (
    US_CANARY_MAX_BARS,
    build_cached_daily_resolved_canary,
    build_yahoo_intraday_resolved_canary,
)
from app.us_market.market_data_shadow import (
    compare_cached_daily_legacy_to_resolved,
    compare_yahoo_legacy_to_canonical,
)
from app.us_market.ohlc_continuity import build_us_daily_continuity
from app.us_market.price_store import (
    list_us_ohlc_source_rows as _list_us_ohlc_source_rows,
)
from app.us_market.price_store import (
    upsert_us_daily_price_records,
)
from app.us_market.provider_settings import (
    _clean_setting,
    _require_alphavantage_api_key,
    _translate_us_provider_errors,
)
from app.us_market.providers.alphavantage import fetch_alphavantage_daily_payload
from app.us_market.providers.yahoo import fetch_yahoo_chart_payload
from app.us_market.sources import (
    USDailyPriceRecord,
    normalize_us_symbol,
    parse_alphavantage_daily_prices,
    parse_yahoo_daily_prices,
)
from app.us_market.temporal_expectedness import (
    US_INTRADAY_DELAYED_AFTER_SECONDS,
    US_INTRADAY_STALE_AFTER_SECONDS,
    USCapabilitySessionScope,
    us_capability_live_window,
)
from app.us_market.trading_calendar import (
    US_MARKET_TIMEZONE,
    expected_us_daily_price_date,
    is_us_daily_price_finalized,
    previous_us_trading_day,
)
from app.us_market.watchlist_metrics import (
    _latest_us_daily_close_reference,
    _us_intraday_latest_trade_date,
    _us_reference_trade_date,
    _us_regular_session_close_reference,
    _us_row_trade_date,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

__all__ = ["list_us_ohlc_chart_data", "refresh_us_daily_prices", "repair_us_ohlc_history"]


logger = logging.getLogger(__name__)


def _partition_eligible_us_daily_price_records(
    records: list[USDailyPriceRecord],
) -> tuple[list[USDailyPriceRecord], list[USDailyPriceRecord], date]:
    expected_trade_date = expected_us_daily_price_date()
    eligible_records = [
        record
        for record in records
        if record.trade_date <= expected_trade_date
    ]
    skipped_records = [
        record
        for record in records
        if record.trade_date > expected_trade_date
    ]
    return eligible_records, skipped_records, expected_trade_date


def _us_daily_price_refresh_result(
    *,
    provider: str,
    source_label: str,
    symbol: str,
    records: list[USDailyPriceRecord],
    eligible_records: list[USDailyPriceRecord],
    skipped_records: list[USDailyPriceRecord],
    expected_trade_date: date,
    inserted_count: int,
    updated_count: int,
) -> dict:
    skipped_dates = sorted({record.trade_date for record in skipped_records})
    warnings = (
        [
            "Skipped unfinalized daily rows newer than the expected completed "
            f"US trade date {expected_trade_date.isoformat()}: "
            + ", ".join(value.isoformat() for value in skipped_dates)
            + "."
        ]
        if skipped_dates
        else []
    )
    message = f"US daily prices refreshed from {source_label}."
    if warnings:
        message = f"{message} {warnings[0]}"

    return {
        "status": "partial_success" if skipped_records else "success",
        "provider": provider,
        "symbol": symbol,
        "fetched_count": len(records),
        "eligible_count": len(eligible_records),
        "skipped_count": len(skipped_records),
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "expected_trade_date": expected_trade_date,
        "latest_eligible_trade_date": max(
            (record.trade_date for record in eligible_records),
            default=None,
        ),
        "warnings": warnings,
        "message": message,
    }


US_INTRADAY_LAST_GOOD_MAX_ENTRIES = 256


_US_INTRADAY_LAST_GOOD: OrderedDict[str, dict] = OrderedDict()


US_CHART_LOOKBACK_MULTIPLIER = {
    "daily": 2,
    "weekly": 8,
    "monthly": 31,
}


MAX_US_CHART_BARS = 5000


YAHOO_CHART_COMPACT_RANGE = "1y"


# Yahoo can downsample range=max daily charts to monthly bars for some US symbols.
YAHOO_CHART_FULL_RANGE = "10y"


YAHOO_CHART_INDEX_FULL_RANGE = "10y"


def _us_intraday_latest_point_time(payload: dict) -> datetime | None:
    for point in reversed(payload.get("points") or []):
        if not isinstance(point, dict) or not point.get("time"):
            continue
        try:
            point_time = datetime.fromisoformat(str(point["time"]))
        except (TypeError, ValueError):
            continue
        if point_time.tzinfo is None:
            point_time = point_time.replace(tzinfo=US_MARKET_TIMEZONE)
        return point_time
    return None


def _remember_us_intraday_last_good(cache_key: str, payload: dict) -> None:
    latest_time = _us_intraday_latest_point_time(payload)
    if latest_time is None:
        return

    previous = _US_INTRADAY_LAST_GOOD.get(cache_key)
    previous_time = _us_intraday_latest_point_time(previous or {})
    if previous_time is not None and latest_time < previous_time:
        return

    _US_INTRADAY_LAST_GOOD[cache_key] = deepcopy(payload)
    _US_INTRADAY_LAST_GOOD.move_to_end(cache_key)
    while len(_US_INTRADAY_LAST_GOOD) > US_INTRADAY_LAST_GOOD_MAX_ENTRIES:
        _US_INTRADAY_LAST_GOOD.popitem(last=False)


def _us_intraday_live_window(*, market_phase: str, session_scope: str) -> bool:
    try:
        normalized_scope = USCapabilitySessionScope(session_scope)
    except ValueError:
        normalized_scope = USCapabilitySessionScope.ALL
    return us_capability_live_window(
        market_phase=market_phase,
        session_scope=normalized_scope,
    )


def _build_us_intraday_source_status(
    payload: dict,
    *,
    session_scope: str,
    now: datetime | None = None,
) -> dict:
    checked_at = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)

    calendar_status = build_us_calendar_status(checked_at)
    market_phase = str(calendar_status.get("phase") or "market_closed")
    is_live_window = _us_intraday_live_window(
        market_phase=market_phase,
        session_scope=session_scope,
    )
    latest_time = _us_intraday_latest_point_time(payload)
    has_usable_data = latest_time is not None
    lag_seconds = (
        max(
            0.0,
            (
                checked_at.astimezone(timezone.utc)
                - latest_time.astimezone(timezone.utc)
            ).total_seconds(),
        )
        if latest_time is not None
        else None
    )
    upstream_error = str(payload.get("_upstream_error") or "").strip()
    is_fallback = bool(payload.get("_is_fallback"))

    if upstream_error:
        status = "degraded" if has_usable_data else "unavailable"
        freshness_status = "provider_error"
        message = upstream_error
    elif not has_usable_data:
        status = "unavailable"
        freshness_status = "missing"
        message = "Yahoo intraday source returned no usable points."
    elif not is_live_window:
        status = "ok"
        freshness_status = "off_session"
        message = None
    elif lag_seconds is not None and lag_seconds > US_INTRADAY_STALE_AFTER_SECONDS:
        status = "degraded"
        freshness_status = "stale"
        message = (
            "Yahoo intraday data stopped advancing during the active US session."
        )
    elif lag_seconds is not None and lag_seconds > US_INTRADAY_DELAYED_AFTER_SECONDS:
        status = "degraded"
        freshness_status = "delayed"
        message = "Yahoo intraday data is delayed during the active US session."
    else:
        status = "ok"
        freshness_status = "current"
        message = None

    return {
        "provider": "yahoo_chart",
        "source": payload.get("source"),
        "status": status,
        "resolved_status": None,
        "freshness_status": freshness_status,
        "market_phase": market_phase,
        "is_live_window": is_live_window,
        "as_of": latest_time.isoformat() if latest_time is not None else None,
        "lag_seconds": round(lag_seconds, 3) if lag_seconds is not None else None,
        "is_fallback": is_fallback,
        "has_usable_data": has_usable_data,
        "decision_usable": has_usable_data,
        "selection_reason": None,
        "limitations": [],
        "message": message,
    }


def _copy_us_intraday_payload(payload: dict) -> dict:
    return deepcopy(payload)


def refresh_us_daily_prices_from_alphavantage(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
    adjusted: bool = False,
) -> dict:
    api_key = _require_alphavantage_api_key()
    normalized_symbol = normalize_us_symbol(symbol)
    payload, source_url = fetch_alphavantage_daily_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        outputsize=outputsize,
        adjusted=adjusted,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    records = parse_alphavantage_daily_prices(
        payload,
        symbol=normalized_symbol,
        source_url=source_url,
    )
    eligible_records, skipped_records, expected_trade_date = (
        _partition_eligible_us_daily_price_records(records)
    )
    result = upsert_us_daily_price_records(db, eligible_records)

    return _us_daily_price_refresh_result(
        provider="alphavantage",
        source_label="Alpha Vantage",
        symbol=normalized_symbol,
        records=records,
        eligible_records=eligible_records,
        skipped_records=skipped_records,
        expected_trade_date=expected_trade_date,
        inserted_count=result["inserted_count"],
        updated_count=result["updated_count"],
    )


def _yahoo_daily_range_for_symbol(*, symbol: str, outputsize: str) -> str:
    if outputsize == "compact":
        return YAHOO_CHART_COMPACT_RANGE

    normalized_symbol = normalize_us_symbol(symbol)
    if normalized_symbol.startswith("^"):
        # Yahoo may downsample range=max index charts to quarterly bars.
        return YAHOO_CHART_INDEX_FULL_RANGE

    return YAHOO_CHART_FULL_RANGE


def refresh_us_daily_prices_from_yahoo_chart(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
) -> dict:
    normalized_symbol = normalize_us_symbol(symbol)
    range_value = _yahoo_daily_range_for_symbol(
        symbol=normalized_symbol,
        outputsize=outputsize,
    )
    payload, source_url = fetch_yahoo_chart_payload(
        symbol=normalized_symbol,
        range_value=range_value,
        interval="1d",
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    records = parse_yahoo_daily_prices(
        payload,
        symbol=normalized_symbol,
        source_url=source_url,
    )
    eligible_records, skipped_records, expected_trade_date = (
        _partition_eligible_us_daily_price_records(records)
    )
    result = upsert_us_daily_price_records(db, eligible_records)

    return _us_daily_price_refresh_result(
        provider="yahoo_chart",
        source_label="Yahoo chart",
        symbol=normalized_symbol,
        records=records,
        eligible_records=eligible_records,
        skipped_records=skipped_records,
        expected_trade_date=expected_trade_date,
        inserted_count=result["inserted_count"],
        updated_count=result["updated_count"],
    )


@_translate_us_provider_errors
def refresh_us_daily_prices(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
    adjusted: bool = False,
    provider: str = "auto",
) -> dict:
    normalized_provider = provider.strip().lower()

    if normalized_provider not in {"auto", "alphavantage", "yahoo_chart"}:
        raise ValueError("provider must be one of: auto, alphavantage, yahoo_chart.")

    api_key = _clean_setting(settings.alphavantage_api_key)

    if normalized_provider == "alphavantage":
        return refresh_us_daily_prices_from_alphavantage(
            db=db,
            symbol=symbol,
            outputsize=outputsize,
            adjusted=adjusted,
        )

    if normalized_provider == "auto":
        try:
            return refresh_us_daily_prices_from_yahoo_chart(
                db=db,
                symbol=symbol,
                outputsize=outputsize,
            )
        except (USMarketConfigurationError, USMarketDataFetchError, requests.RequestException):
            if not api_key or outputsize != "compact":
                raise
            fallback_result = refresh_us_daily_prices_from_alphavantage(
                db=db,
                symbol=symbol,
                outputsize=outputsize,
                adjusted=adjusted,
            )
            fallback_result["message"] = (
                f"{fallback_result['message']} Yahoo chart auto refresh failed first; "
                "used Alpha Vantage fallback."
            )
            return fallback_result

    if normalized_provider == "yahoo_chart":
        return refresh_us_daily_prices_from_yahoo_chart(
            db=db,
            symbol=symbol,
            outputsize=outputsize,
        )

    raise USMarketConfigurationError("ALPHAVANTAGE_API_KEY is not configured.")


def _refresh_us_ohlc_history_if_needed(
    db: Session,
    *,
    symbol: str,
    timeframe: str,
    bars: int,
    points: list[dict],
    ensure_history: bool,
    outputsize: str,
    adjusted: bool,
    provider: str,
    has_newer_untrusted_rows: bool,
    latest_data_date: date | None,
    expected_data_date: date | None,
) -> dict | None:
    if not ensure_history:
        return None

    refresh_outputsize = outputsize
    has_sparse_daily_shape = (
        timeframe == "daily" and _is_sparse_daily_ohlc_shape(points)
    )
    refresh_reasons: list[str] = []
    if len(points) < bars:
        refresh_reasons.append("insufficient_history")
    if has_sparse_daily_shape:
        refresh_reasons.append("sparse_daily_shape")
    if has_newer_untrusted_rows:
        refresh_reasons.append("untrusted_newer_rows")
    if expected_data_date is not None and (
        latest_data_date is None or latest_data_date < expected_data_date
    ):
        refresh_reasons.append("stale_latest_date")
    if not refresh_reasons:
        return None

    if timeframe in {"weekly", "monthly"}:
        refresh_outputsize = "full"
    elif has_sparse_daily_shape or has_newer_untrusted_rows:
        refresh_outputsize = "compact"

    try:
        result = refresh_us_daily_prices(
            db=db,
            symbol=symbol,
            outputsize=refresh_outputsize,
            adjusted=adjusted,
            provider=provider,
        )
        return {**result, "refresh_reasons": refresh_reasons}
    except (USMarketConfigurationError, USMarketDataFetchError, requests.RequestException) as exc:
        if not points:
            raise

        return {
            "status": "error",
            "provider": provider,
            "symbol": symbol,
            "fetched_count": 0,
            "inserted_count": 0,
            "updated_count": 0,
            "refresh_reasons": refresh_reasons,
            "message": f"US daily quality refresh failed; using cached clean rows: {exc}",
        }


@_translate_us_provider_errors
def list_us_ohlc_chart_data(
    db: Session,
    *,
    symbol: str,
    timeframe: str = "daily",
    bars: int = 90,
    ensure_history: bool = False,
    include_intraday: bool = False,
    outputsize: str = "compact",
    adjusted: bool = False,
    provider: str = "auto",
    to_date: date | None = None,
) -> dict:
    if timeframe not in US_CHART_LOOKBACK_MULTIPLIER:
        raise ValueError("timeframe must be one of: daily, weekly, monthly.")

    if bars <= 0:
        raise ValueError("bars must be greater than 0.")

    if bars > MAX_US_CHART_BARS:
        raise ValueError(f"bars must be less than or equal to {MAX_US_CHART_BARS}.")

    normalized_symbol = normalize_us_symbol(symbol)
    resolved_expected_data_date = (
        previous_us_trading_day(to_date, include_value=True)
        if to_date is not None
        else expected_us_daily_price_date()
    )
    end_date = to_date or resolved_expected_data_date
    lookback_days = bars * US_CHART_LOOKBACK_MULTIPLIER[timeframe]
    start_date = end_date - timedelta(days=lookback_days)
    backfill_result = None

    # Chart rows are a committed cache snapshot. Always detach the read from the
    # request session and close it before provider IO or CPU-heavy projection so
    # concurrent chart rendering cannot starve readiness/job DB access.
    cache_read_db = Session(bind=db.get_bind())
    try:
        source_rows = _list_us_ohlc_source_rows(
            db=cache_read_db,
            symbol=normalized_symbol,
            from_date=start_date,
            to_date=end_date,
        )
    finally:
        cache_read_db.close()
    rows = _filter_us_ohlc_source_rows(source_rows)
    daily_points = [_us_ohlc_point(row) for row in rows]
    latest_data_date = rows[-1].trade_date if rows else None
    has_newer_untrusted_rows = _has_newer_untrusted_us_daily_rows(
        rows=source_rows,
        trusted_rows=rows,
    )
    base_points = aggregate_ohlc_points(points=daily_points, timeframe=timeframe)[-bars:]
    intraday_overlay = None
    points = base_points
    if include_intraday:
        daily_points, intraday_overlay = append_intraday_overlay(
            points=daily_points,
            intraday=get_us_intraday_trend(symbol=normalized_symbol, db=db),
            end_date=end_date,
        )
        points = aggregate_ohlc_points(points=daily_points, timeframe=timeframe)[-bars:]
    backfill_result = _refresh_us_ohlc_history_if_needed(
        db=db,
        symbol=normalized_symbol,
        timeframe=timeframe,
        bars=bars,
        points=base_points,
        ensure_history=ensure_history,
        outputsize=outputsize,
        adjusted=adjusted,
        provider=provider,
        has_newer_untrusted_rows=has_newer_untrusted_rows,
        latest_data_date=latest_data_date,
        expected_data_date=resolved_expected_data_date,
    )

    if backfill_result is not None:
        cache_reload_db = Session(bind=db.get_bind())
        try:
            source_rows = _list_us_ohlc_source_rows(
                db=cache_reload_db,
                symbol=normalized_symbol,
                from_date=start_date,
                to_date=end_date,
            )
        finally:
            cache_reload_db.close()
        rows = _filter_us_ohlc_source_rows(source_rows)
        daily_points = [_us_ohlc_point(row) for row in rows]
        latest_data_date = rows[-1].trade_date if rows else None
        base_points = aggregate_ohlc_points(points=daily_points, timeframe=timeframe)[-bars:]
        intraday_overlay = None
        points = base_points
        if include_intraday:
            daily_points, intraday_overlay = append_intraday_overlay(
                points=daily_points,
                intraday=get_us_intraday_trend(symbol=normalized_symbol, db=db),
                end_date=end_date,
            )
            points = aggregate_ohlc_points(points=daily_points, timeframe=timeframe)[-bars:]

    freshness_status = (
        "missing"
        if latest_data_date is None
        else "stale"
        if latest_data_date < resolved_expected_data_date
        else "future"
        if latest_data_date > resolved_expected_data_date
        else "current"
    )
    continuity = build_us_daily_continuity(
        available_dates=(row.trade_date for row in rows),
        expected_data_date=resolved_expected_data_date,
        available_bar_count=len(base_points),
        requested_bar_count=bars,
        history_fetch_scope=(
            "full"
            if any(
                row.source_url
                and (
                    "range=10y" in row.source_url
                    or "range=max" in row.source_url
                    or "outputsize=full" in row.source_url
                )
                for row in rows
            )
            else "compact"
            if rows
            else "unknown"
        ),
    )
    latest_display_trade_date = (
        point_date(points[-1].get("time"))
        if timeframe == "daily" and points
        else None
    )
    expected_previous_close_trade_date = (
        resolved_expected_data_date
        if include_intraday
        else previous_us_trading_day(
            latest_display_trade_date,
            include_value=False,
        )
        if latest_display_trade_date is not None
        else None
    )
    previous_close_row = next(
        (
            row
            for row in reversed(rows)
            if row.trade_date == expected_previous_close_trade_date
        ),
        None,
    )
    previous_close_value = (
        float(previous_close_row.close_price)
        if previous_close_row is not None
        and _valid_number(previous_close_row.close_price)
        else None
    )
    previous_close_status = (
        "current"
        if previous_close_value is not None
        else "partial"
        if previous_close_row is not None
        else "missing"
    )
    previous_close_contract_met = (
        previous_close_status == "current" if timeframe == "daily" else True
    )
    has_volume = any(point.get("volume") is not None for point in points)
    is_index = normalized_symbol.startswith("^")

    return {
        "symbol": normalized_symbol,
        "timeframe": timeframe,
        "bars": bars,
        "lookback_days": lookback_days,
        "from_date": start_date,
        "to_date": end_date,
        "point_count": len(points),
        "points": points,
        "volume_unit": "shares" if has_volume and not is_index else None,
        "volume_semantics": (
            f"{timeframe}_traded_shares"
            if has_volume and not is_index
            else "index_volume_not_equivalent_to_market_volume"
            if is_index
            else None
        ),
        "volume_status": (
            "available"
            if has_volume and not is_index
            else "not_applicable"
            if is_index
            else "not_provided"
        ),
        "backfill": backfill_result,
        "intraday_overlay": intraday_overlay,
        "latest_data_date": latest_data_date,
        **continuity,
        "expected_data_date": resolved_expected_data_date,
        "expected_previous_close_trade_date": expected_previous_close_trade_date,
        "previous_close": previous_close_value,
        "previous_close_trade_date": (
            previous_close_row.trade_date
            if previous_close_value is not None and previous_close_row is not None
            else None
        ),
        "previous_close_provider": (
            previous_close_row.provider
            if previous_close_value is not None and previous_close_row is not None
            else None
        ),
        "previous_close_fetched_at": (
            previous_close_row.fetched_at
            if previous_close_value is not None and previous_close_row is not None
            else None
        ),
        "previous_close_status": previous_close_status,
        "freshness_status": freshness_status,
        "is_current": (
            freshness_status in {"current", "future"}
            and continuity["coverage_status"] in {"complete", "best_available"}
            and previous_close_contract_met
        ),
        "refresh_recommended": (
            freshness_status in {"missing", "stale"}
            or continuity["coverage_status"] not in {"complete", "best_available"}
            or not previous_close_contract_met
        ),
    }


def _us_ohlc_repair_snapshot(chart: dict) -> dict:
    return {
        "symbol": chart.get("symbol"),
        "timeframe": chart.get("timeframe"),
        "requested_bar_count": chart.get("requested_bar_count"),
        "available_bar_count": chart.get("available_bar_count"),
        "expected_data_date": chart.get("expected_data_date"),
        "latest_finalized_data_date": chart.get("latest_finalized_data_date"),
        "latest_expected_date_present": bool(
            chart.get("latest_expected_date_present")
        ),
        "coverage_status": chart.get("coverage_status"),
        "continuity_status": chart.get("continuity_status"),
        "history_status": chart.get("history_status"),
        "history_fetch_scope": chart.get("history_fetch_scope"),
        "missing_trade_date_count": chart.get("missing_trade_date_count"),
        "missing_trade_dates": chart.get("missing_trade_dates") or [],
        "missing_trade_dates_truncated": bool(
            chart.get("missing_trade_dates_truncated")
        ),
        "expected_previous_close_trade_date": chart.get(
            "expected_previous_close_trade_date"
        ),
        "previous_close_trade_date": chart.get("previous_close_trade_date"),
        "previous_close_status": chart.get("previous_close_status"),
    }


def _us_ohlc_repair_postcondition_met(snapshot: dict) -> bool:
    return (
        snapshot.get("coverage_status") in {"complete", "best_available"}
        and (
            snapshot.get("timeframe") != "daily"
            or snapshot.get("previous_close_status") == "current"
        )
    )


def _read_us_ohlc_repair_chart(
    session_factory: Callable[[], Session],
    *,
    symbol: str,
    timeframe: str,
    bars: int,
    to_date: date | None,
) -> dict:
    db = session_factory()
    try:
        return list_us_ohlc_chart_data(
            db=db,
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            ensure_history=False,
            include_intraday=False,
            to_date=to_date,
        )
    finally:
        db.close()


def repair_us_ohlc_history(
    *,
    symbol: str,
    timeframe: str = "daily",
    bars: int = 180,
    provider: str = "yahoo_chart",
    adjusted: bool = False,
    max_provider_calls: int = 2,
    force_full: bool = False,
    to_date: date | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> dict:
    if max_provider_calls <= 0 or max_provider_calls > 2:
        raise ValueError("max_provider_calls must be between 1 and 2.")

    normalized_symbol = normalize_us_symbol(symbol)
    resolved_session_factory = session_factory or SessionLocal
    before = _read_us_ohlc_repair_chart(
        resolved_session_factory,
        symbol=normalized_symbol,
        timeframe=timeframe,
        bars=bars,
        to_date=to_date,
    )
    before_snapshot = _us_ohlc_repair_snapshot(before)
    if _us_ohlc_repair_postcondition_met(before_snapshot):
        return {
            "status": "noop",
            "symbol": normalized_symbol,
            "timeframe": timeframe,
            "bars": bars,
            "provider": provider,
            "provider_call_budget": max_provider_calls,
            "provider_call_count": 0,
            "repair_reasons": [],
            "before": before_snapshot,
            "after": before_snapshot,
            "refreshes": [],
            "postcondition_met": True,
            "message": "US OHLC continuity and history contracts were already satisfied.",
        }

    repair_reasons = [
        reason
        for reason, is_missing in (
            (
                "missing_expected_session",
                not bool(before_snapshot.get("latest_expected_date_present")),
            ),
            (
                "internal_trade_date_gap",
                int(before_snapshot.get("missing_trade_date_count") or 0) > 0,
            ),
            (
                "insufficient_history",
                before_snapshot.get("history_status") != "complete",
            ),
        )
        if is_missing
    ]
    outputsize = (
        "full"
        if force_full
        or timeframe in {"weekly", "monthly"}
        or before_snapshot.get("history_status") != "complete"
        else "compact"
    )
    refreshes: list[dict] = []
    after = before

    for call_index in range(max_provider_calls):
        refresh_db = resolved_session_factory()
        try:
            # This session has not checked out a connection before provider IO.
            # The refresh owns its write transaction only after the payload is
            # available, then the session is closed before the postcondition read.
            refresh_result = refresh_us_daily_prices(
                db=refresh_db,
                symbol=normalized_symbol,
                outputsize=outputsize,
                adjusted=adjusted,
                provider=provider,
            )
        finally:
            refresh_db.close()
        refreshes.append(
            {
                **refresh_result,
                "call_index": call_index + 1,
                "requested_outputsize": outputsize,
            }
        )
        after = _read_us_ohlc_repair_chart(
            resolved_session_factory,
            symbol=normalized_symbol,
            timeframe=timeframe,
            bars=bars,
            to_date=to_date,
        )
        if _us_ohlc_repair_postcondition_met(_us_ohlc_repair_snapshot(after)):
            break
        if outputsize == "full":
            break
        outputsize = "full"

    after_snapshot = _us_ohlc_repair_snapshot(after)
    postcondition_met = _us_ohlc_repair_postcondition_met(after_snapshot)
    return {
        "status": "success" if postcondition_met else "partial_success",
        "symbol": normalized_symbol,
        "timeframe": timeframe,
        "bars": bars,
        "provider": provider,
        "provider_call_budget": max_provider_calls,
        "provider_call_count": len(refreshes),
        "repair_reasons": repair_reasons,
        "before": before_snapshot,
        "after": after_snapshot,
        "refreshes": refreshes,
        "postcondition_met": postcondition_met,
        "message": (
            "US OHLC continuity and history repair completed."
            if postcondition_met
            else "US OHLC refresh completed without satisfying the continuity contract."
        ),
    }


def _persist_us_intraday_history(
    db: Session,
    *,
    symbol: str,
    payload: dict,
) -> dict:
    result = _copy_us_intraday_payload(payload)
    if symbol.startswith("^") or not result.get("points"):
        return result
    try:
        changed_count = mutate_market_intraday_history(
            db,
            provider="yahoo_finance_chart",
            stock_id=symbol,
            market="US",
            symbol=symbol,
            interval="1m",
            source=str(result.get("source") or "yahoo_finance_chart"),
            source_url=result.get("source_url"),
            points=result.get("points") or [],
            market_timezone=US_MARKET_TIMEZONE,
        )
        if changed_count:
            db.commit()
    except SQLAlchemyError:
        db.rollback()
        result.setdefault("warnings", []).append(
            "US intraday history persistence failed; same-time volume coverage may be partial."
        )
    return result


def _observe_us_intraday_canonical_shadow(
    *,
    payload: dict,
    parsed_payload: dict,
    symbol: str,
    session_scope: str,
    fetched_at: datetime,
) -> dict[str, dict] | None:
    mode = _us_canonical_shadow_mode(symbol)
    if mode is None:
        return None
    result_rows = payload.get("chart", {}).get("result") or []
    result = result_rows[0] if result_rows and isinstance(result_rows[0], dict) else {}
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    venue = str(meta.get("exchangeName") or "").strip().upper()
    if not venue:
        logger.info(
            "US canonical shadow skipped: provider venue missing",
            extra={
                "omi_market_data": {
                    "market": "US",
                    "provider": "yahoo_chart",
                    "symbol": symbol,
                    "mode": mode,
                    "status": "skipped",
                    "reason_code": "VENUE_MISSING",
                }
            },
        )
        return None
    resolved_market_data: dict[str, dict] | None = None
    try:
        instrument = InstrumentKey(
            market=Market.US,
            symbol=symbol,
            instrument_type=InstrumentType.STOCK,
            venue=venue,
        )
        comparison = compare_yahoo_legacy_to_canonical(
            instrument=instrument,
            payload=payload,
            legacy=parsed_payload,
            fetched_at=fetched_at,
            session_scope=session_scope,
            mode=mode,
        )
        if (
            mode in {"canary", "on"}
            and comparison is not None
            and comparison.status == "matched"
        ):
            resolved_market_data = build_yahoo_intraday_resolved_canary(
                instrument=instrument,
                payload=payload,
                fetched_at=fetched_at,
                session_scope=session_scope,
            )
    except Exception as exc:
        logger.warning(
            "US canonical shadow failed without changing legacy output",
            extra={
                "omi_market_data": {
                    "market": "US",
                    "provider": "yahoo_chart",
                    "symbol": symbol,
                    "mode": mode,
                    "status": "error",
                    "reason_code": type(exc).__name__,
                }
            },
        )
        return None
    if comparison is not None:
        logger.info(
            "US canonical shadow observed symbol=%s status=%s compared_fields=%s "
            "mismatches=%s",
            symbol,
            comparison.status,
            comparison.compared_fields,
            ",".join(comparison.mismatches) or "none",
            extra={"omi_market_data": asdict(comparison)},
        )
    return resolved_market_data or None


def _us_canonical_shadow_mode(symbol: str) -> str | None:
    mode = (
        settings.us_canonical_market_data_mode
        or settings.canonical_market_data_mode
    )
    if mode == "off":
        return None
    canary_symbols = {
        normalized
        for item in settings.us_canonical_shadow_symbols.split(",")
        if (normalized := normalize_us_symbol(item))
    }
    if mode == "on":
        return mode
    if len(canary_symbols) > settings.us_canonical_canary_max_symbols:
        logger.error(
            "US canonical rollout disabled: allowlist exceeds configured bound",
            extra={
                "omi_market_data": {
                    "market": "US",
                    "mode": mode,
                    "status": "disabled",
                    "reason_code": "CANARY_SYMBOL_BOUND_EXCEEDED",
                    "symbol_count": len(canary_symbols),
                    "max_symbols": settings.us_canonical_canary_max_symbols,
                }
            },
        )
        return None
    return mode if normalize_us_symbol(symbol) in canary_symbols else None


def get_us_daily_resolved_canary(
    db: Session,
    *,
    symbol: str,
    legacy_chart: dict,
    instrument_type: str,
    venue: str | None,
) -> dict[str, dict] | None:
    """Build a fail-closed daily canary from finalized cache rows only."""

    mode = _us_canonical_shadow_mode(symbol)
    if mode is None or legacy_chart.get("timeframe") != "daily":
        return None
    normalized_venue = str(venue or "").strip().upper()
    if not normalized_venue:
        logger.info(
            "US daily canonical shadow skipped: instrument venue missing",
            extra={
                "omi_market_data": {
                    "market": "US",
                    "symbol": symbol,
                    "mode": mode,
                    "status": "skipped",
                    "reason_code": "VENUE_MISSING",
                }
            },
        )
        return None

    def parsed_date(value: object) -> date | None:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError:
                return None
        return None

    from_date = parsed_date(legacy_chart.get("from_date"))
    to_date = parsed_date(legacy_chart.get("to_date"))
    expected_trade_date = parsed_date(legacy_chart.get("expected_data_date"))
    if from_date is None or to_date is None or expected_trade_date is None:
        return None
    legacy_points = legacy_chart.get("points")
    legacy_points = legacy_points if isinstance(legacy_points, list) else []
    canary_bar_count = min(max(len(legacy_points), 1), US_CANARY_MAX_BARS)

    comparison = None
    resolved = None
    try:
        source_rows = _list_us_ohlc_source_rows(
            db=db,
            symbol=symbol,
            from_date=from_date,
            to_date=to_date,
        )
        finalized_rows = [
            row
            for row in source_rows
            if not _is_yahoo_range_max_record(row)
            and is_us_daily_price_finalized(
                trade_date=row.trade_date,
                fetched_at=row.fetched_at,
            )
        ]
        resolved = build_cached_daily_resolved_canary(
            instrument=InstrumentKey(
                market=Market.US,
                symbol=symbol,
                instrument_type=InstrumentType(instrument_type),
                venue=normalized_venue,
            ),
            rows=finalized_rows,
            expected_trade_date=expected_trade_date,
            now=datetime.now(timezone.utc),
            max_bars=canary_bar_count,
        )
        if not resolved:
            return None
        comparison = compare_cached_daily_legacy_to_resolved(
            legacy={**legacy_chart, "points": legacy_points[-canary_bar_count:]},
            resolved=resolved,
        )
    except Exception as exc:
        logger.warning(
            "US daily canonical shadow failed without changing legacy output",
            extra={
                "omi_market_data": {
                    "market": "US",
                    "symbol": symbol,
                    "mode": mode,
                    "status": "error",
                    "reason_code": type(exc).__name__,
                }
            },
        )
        return None

    logger.info(
        "US daily canonical shadow observed symbol=%s status=%s "
        "compared_fields=%s mismatches=%s",
        symbol,
        comparison.status,
        comparison.compared_fields,
        ",".join(comparison.mismatches) or "none",
        extra={"omi_market_data": asdict(comparison)},
    )
    if mode not in {"canary", "on"} or comparison.status != "matched":
        return None
    return {"daily_ohlcv": resolved}


def _us_previous_regular_intraday_close_reference(
    *,
    symbol: str,
    expected_trade_date: date,
) -> dict | None:
    intraday = get_us_intraday_trend(
        symbol=symbol,
        session_scope="regular",
        db=None,
    )
    points = intraday.get("points") or []

    for point in reversed(points):
        if not isinstance(point, dict):
            continue

        if point.get("session") != "regular":
            continue

        trade_date = _us_row_trade_date(point)

        if trade_date != expected_trade_date:
            continue

        price = point.get("price")

        if not _valid_number(price):
            continue

        return {
            "previous_close": float(price),
            "previous_close_source": "yahoo_finance_chart_regular_session_close",
            "previous_close_trade_date": trade_date.isoformat(),
            "previous_close_provider": "yahoo_chart",
        }

    return None


def _apply_us_intraday_previous_close_reference(
    payload: dict,
    *,
    db: Session | None,
    symbol: str,
) -> dict:
    result = _copy_us_intraday_payload(payload)
    result.setdefault(
        "previous_close_source",
        "yahoo_finance_chart" if _valid_number(result.get("previous_close")) else None,
    )
    result.setdefault("previous_close_trade_date", None)
    result.setdefault("previous_close_provider", None)
    result.setdefault("expected_previous_close_trade_date", None)
    result.setdefault("previous_close_status", "unknown")
    result.setdefault("rejected_previous_close_trade_date", None)

    if db is None:
        return result

    latest_trade_date = _us_intraday_latest_trade_date(result)
    reference = None

    if result.get("session_phase") == "after_hours" and latest_trade_date is not None:
        reference = _latest_us_daily_close_reference(
            db=db,
            symbol=symbol,
            on_date=latest_trade_date,
        )

    if reference is None:
        reference = _us_regular_session_close_reference(result)

    if reference is None:
        reference = _latest_us_daily_close_reference(
            db=db,
            symbol=symbol,
            before_date=latest_trade_date,
        )

    if latest_trade_date is not None:
        expected_reference_date = (
            latest_trade_date
            if result.get("session_phase") == "after_hours"
            else previous_us_trading_day(
                latest_trade_date,
                include_value=False,
            )
        )
        result["expected_previous_close_trade_date"] = expected_reference_date.isoformat()

        if _us_reference_trade_date(reference) != expected_reference_date:
            rejected_reference_date = _us_reference_trade_date(reference)
            supplied_date = _us_reference_trade_date(result)
            if (rejected_reference_date is None and _valid_number(result.get("previous_close"))
                    and supplied_date != expected_reference_date):
                rejected_reference_date = supplied_date
            intraday_reference = _us_previous_regular_intraday_close_reference(
                symbol=symbol,
                expected_trade_date=expected_reference_date,
            )

            if intraday_reference is not None:
                reference = intraday_reference
            else:
                reference = None
                result.update(
                    {
                        "previous_close": None,
                        "previous_close_source": None,
                        "previous_close_trade_date": None,
                        "previous_close_provider": None,
                        "previous_close_status": "missing",
                        "rejected_previous_close_trade_date": (
                            rejected_reference_date.isoformat()
                            if rejected_reference_date is not None
                            else None
                        ),
                    }
                )
                warnings = list(result.get("warnings") or [])
                warning = f"Previous close is unavailable for expected completed US session {expected_reference_date.isoformat()}."
                if rejected_reference_date is not None:
                    warning += f" Cached reference for {rejected_reference_date.isoformat()} was rejected."
                warnings.append(warning)
                result["warnings"] = warnings

    if reference is None:
        return result

    result.update(reference)
    result["previous_close_status"] = "current"
    return result
