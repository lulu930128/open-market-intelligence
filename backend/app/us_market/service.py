from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import time

import requests
from sqlalchemy import case, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    MacroSeriesObservation,
    USDailyPrice,
    USCompanyProfile,
    USCorporateAction,
    USSecCompanyFact,
    USShortVolumeDaily,
    USStockMaster,
    USWatchlistGroup,
    USWatchlistItem,
    utc_now,
)
from app.db.session import SessionLocal
from app.db.write_coordination import run_with_sqlite_write_retry
from app.observability.provider_http import translate_provider_http_errors
from app.us_market.chart_projection import (
    aggregate_daily_rows as _aggregate_us_daily_rows,
    dedupe_daily_rows_by_trade_date as _dedupe_us_daily_rows_by_trade_date,
    filter_ohlc_source_rows as _filter_us_ohlc_source_rows,
    has_newer_untrusted_rows as _has_newer_untrusted_us_daily_rows,
    is_sparse_daily_ohlc_shape as _is_sparse_daily_ohlc_shape,
    is_yahoo_range_max_price_record as _is_yahoo_range_max_price_record,
    is_yahoo_range_max_record as _is_yahoo_range_max_record,
    is_yahoo_range_max_url as _is_yahoo_range_max_url,
    ohlc_point as _us_ohlc_point,
    should_skip_daily_price_update as _should_skip_us_daily_price_update,
)
from app.us_market import (
    catalog_store,
    financials_service,
    fundamentals_store,
    ownership_13f_analytics,
    ownership_service,
    price_store,
    watchlist_metrics,
    watchlist_store,
    watchlist_workflows,
)
from app.us_market.errors import (
    USMarketConfigurationError,
    USMarketDataFetchError,
    USStockNotFoundError,
    USWatchlistDuplicateItemError,
    USWatchlistGroupNotEmptyError,
    USWatchlistGroupNotFoundError,
    USWatchlistInvalidTreeError,
    USWatchlistItemNotFoundError,
)
from app.us_market.schemas import (
    USWatchlistGroupCreate,
    USWatchlistGroupUpdate,
    USWatchlistItemCreate,
    USWatchlistItemUpdate,
)
from app.us_market.providers.alphavantage import (
    fetch_alphavantage_daily_payload,
    fetch_alphavantage_dividends_payload,
    fetch_alphavantage_overview_payload,
    fetch_alphavantage_splits_payload,
)
from app.us_market.providers.finra import fetch_finra_short_volume_payload
from app.us_market.providers.fred import fetch_fred_series_metadata, fetch_fred_series_observations_payload, normalize_fred_series_id
from app.us_market.providers.sec import (
    fetch_sec_company_tickers_exchange_payload,
    fetch_sec_companyfacts_payload,
    fetch_sec_filing_instance,
    fetch_sec_submissions_payload,
)
from app.us_market.providers.yahoo import fetch_yahoo_chart_payload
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
from app.us_market.resolved_reads import (
    read_resolved_us_daily_bars_for_symbols,
)
from app.market_data.contracts import (
    BarFinalization,
    EvidenceFreshness,
    InstrumentKey,
    InstrumentType,
    Market,
    MarketSession,
    TradeObservationState,
)
from app.us_market.market_truth import read_us_market_truth_bundle
from app.us_market.intraday_read_model_cache import (
    US_INTRADAY_CACHE_CURRENT_MAX_AGE_SECONDS,
    US_INTRADAY_CACHE_MAX_ENTRIES,
    US_INTRADAY_CACHE_TTL_SECONDS,
    _US_INTRADAY_CACHE,
    get_us_intraday_read_cache as _get_us_intraday_cache,
    invalidate_us_intraday_read_cache,
    us_intraday_cache_generation,
    set_us_intraday_read_cache as _set_us_intraday_cache,
)
from app.us_market.sources import (
    MacroSeriesObservationRecord,
    USDailyPriceRecord,
    USCompanyProfileRecord,
    USCorporateActionRecord,
    USSecFactRecord,
    USShortVolumeRecord,
    USSymbolRecord,
    fetch_symbol_directories,
    normalize_us_symbol,
    parse_alphavantage_company_profile,
    parse_alphavantage_daily_prices,
    parse_alphavantage_dividends,
    parse_alphavantage_splits,
    parse_finra_short_volume,
    parse_fred_series_observations,
    parse_sec_companyfacts,
    parse_sec_company_tickers_exchange,
    sec_ticker_for_listing,
    parse_yahoo_daily_prices,
    parse_yahoo_intraday_prices,
    parse_yahoo_symbol_record,
)
from app.us_market.source_health import build_us_source_health, snapshot_us_source_health
from app.us_market.sec_fundamentals.freshness import evaluate_sec_filing_freshness
from app.us_market.sec_fundamentals.filing_instance import parse_filing_instance
from app.us_market.sec_fundamentals.submissions import (
    RELEVANT_SEC_FORMS,
    SEC_SUBMISSIONS_CACHE,
    parse_sec_submissions,
    submissions_cache_path_for_session,
)
from app.us_market.trading_calendar import (
    US_MARKET_TIMEZONE,
    expected_us_intraday_trade_date,
    is_us_daily_price_finalized,
    previous_us_trading_day,
    us_session_close_time,
)
from app.us_market.volume_semantics import summarize_intraday_volume
from app.market.calendar_status import build_us_calendar_status, expected_us_trade_date
from app.market.ohlc_overlay import (
    aggregate_ohlc_points,
    append_intraday_overlay,
    point_date,
)
from app.market.stock_volume_pace import (
    build_stock_volume_pace,
    intraday_history_needs_bootstrap,
    mutate_market_intraday_history,
    previous_regular_close_from_history,
)
from app.market.technical_radar import (
    TechnicalRadarBar,
    build_technical_watchlist_radar,
)
from app.research.technical.aggregation import aggregate_intraday_payload
from app.us_market.research_service import build_us_market_research
from app.us_market.daily_ohlcv_chart import read_us_daily_ohlcv_chart
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform, refresh_us_daily_ohlcv
from app.us_market.daily_market_state import expected_us_completed_daily_state
from app.us_market.intraday_platform import (
    USIntradayMarketPlatform,
    build_us_resolved_volume_pace,
)
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.temporal_expectedness import (
    US_INTRADAY_DELAYED_AFTER_SECONDS,
    US_INTRADAY_STALE_AFTER_SECONDS,
    USCapabilityAvailability,
    USCapabilitySessionScope,
    USTradeRecency,
    build_us_capability_expectation,
    build_us_session_date_relation,
    evaluate_us_selected_evidence_temporal,
    select_us_intraday_trade_date,
    us_capability_live_window,
)


_translate_us_provider_errors = translate_provider_http_errors(USMarketDataFetchError)
logger = logging.getLogger(__name__)


def expected_us_daily_price_date() -> date:
    expected_date = expected_us_trade_date("us_daily_price")
    if expected_date is None:
        return date.today()

    return expected_date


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


ProgressCallback = Callable[[int | None, int | None, str | None], None]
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
SEC_FUNDAMENTAL_FORMS = ("10-K", "10-Q", "20-F", "40-F")
SEC_FUNDAMENTAL_METRIC_TAGS = OrderedDict(
    [
        (
            "revenue",
            ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"),
        ),
        ("gross_profit", ("GrossProfit",)),
        ("operating_income", ("OperatingIncomeLoss",)),
        ("net_income", ("NetIncomeLoss", "ProfitLoss")),
        ("eps_diluted", ("EarningsPerShareDiluted",)),
        ("eps_basic", ("EarningsPerShareBasic",)),
        ("assets", ("Assets",)),
        ("liabilities", ("Liabilities",)),
        (
            "equity",
            (
                "StockholdersEquity",
                "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            ),
        ),
        (
            "cash",
            (
                "CashAndCashEquivalentsAtCarryingValue",
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            ),
        ),
        (
            "debt_current",
            ("DebtCurrent", "ShortTermDebt", "ShortTermBorrowings", "CurrentPortionOfLongTermDebt"),
        ),
        (
            "debt_long_term",
            ("LongTermDebtAndCapitalLeaseObligations", "LongTermDebtNoncurrent", "LongTermDebt"),
        ),
        ("debt_total", ("DebtAndCapitalLeaseObligations",)),
        ("operating_cash_flow", ("NetCashProvidedByUsedInOperatingActivities",)),
        ("capex", ("PaymentsToAcquirePropertyPlantAndEquipment",)),
        ("shares_outstanding", ("EntityCommonStockSharesOutstanding",)),
    ]
)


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


def _parse_us_evidence_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif value:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _build_us_resolved_source_status(
    *,
    provider: str | None,
    source: str | None,
    resolved_status: str | None,
    selected_event_at: object,
    selected_fetched_at: object = None,
    trade_state: str | None = None,
    provider_snapshot_controls_freshness: bool = False,
    fallback_used: bool,
    facts_usable: bool,
    research_usable: bool,
    selection_reason: str | None,
    limitations: object,
    session_scope: str,
    now: datetime,
) -> dict:
    """Normalize one Resolver-selected evidence health for outward consumers."""

    checked_at = now
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    event_at = _parse_us_evidence_time(selected_event_at)
    fetched_at = _parse_us_evidence_time(selected_fetched_at)
    calendar_status = build_us_calendar_status(checked_at)
    market_phase = str(calendar_status.get("phase") or "market_closed")
    requested_scope = _us_requested_session_scope(session_scope)
    temporal = evaluate_us_selected_evidence_temporal(
        now=checked_at,
        market_phase=market_phase,
        session_scope=requested_scope,
        event_at=event_at,
        fetched_at=fetched_at,
        selected_freshness=(
            EvidenceFreshness.STALE
            if resolved_status == "stale"
            else EvidenceFreshness.UNKNOWN
        ),
    )
    lag_seconds = temporal.event_age_seconds
    expected_trade_date = temporal.expected_trade_date
    event_trade_date = temporal.event_trade_date
    current_session_expected = temporal.current_session_expected
    current_session_satisfied = temporal.current_session_satisfied
    is_live_window = temporal.is_live_window
    normalized_limitations = tuple(
        dict.fromkeys(
            str(item)
            for item in (limitations if isinstance(limitations, (list, tuple)) else ())
            if str(item)
        )
    )
    delayed_vendor = "DELAYED_VENDOR_EVIDENCE" in normalized_limitations
    snapshot_lag_seconds = temporal.provider_snapshot_age_seconds
    if fetched_at is None:
        provider_snapshot_freshness = (
            "missing" if provider in {None, "unresolved"} else "unknown"
        )
    else:
        provider_snapshot_freshness = temporal.provider_snapshot_freshness.value
    trade_recency = temporal.trade_recency.value
    valid_empty_snapshot = bool(
        provider_snapshot_controls_freshness
        and trade_state == TradeObservationState.AWAITING_FIRST_TRADE.value
        and fetched_at is not None
    )
    if valid_empty_snapshot and current_session_expected:
        # A freshly observed valid-empty snapshot satisfies the current-session
        # quote requirement without fabricating an event trade date or price.
        current_session_satisfied = True

    if valid_empty_snapshot and provider_snapshot_freshness == "fresh":
        status = "ok"
        freshness_status = "current"
    elif not facts_usable or event_at is None:
        status = "unavailable"
        freshness_status = "missing"
    elif current_session_expected and not current_session_satisfied:
        status = "degraded"
        freshness_status = "stale"
    elif resolved_status == "stale" or (
        is_live_window
        and lag_seconds is not None
        and lag_seconds > US_INTRADAY_STALE_AFTER_SECONDS
    ):
        status = "degraded"
        freshness_status = "stale"
    elif delayed_vendor:
        status = "degraded"
        freshness_status = "delayed"
    elif not is_live_window:
        status = "degraded" if resolved_status == "partial" else "ok"
        freshness_status = "off_session"
    elif lag_seconds is not None and lag_seconds > US_INTRADAY_DELAYED_AFTER_SECONDS:
        status = "degraded"
        freshness_status = "delayed"
    else:
        status = "degraded" if resolved_status == "partial" else "ok"
        freshness_status = "current"

    return {
        "provider": provider or "unresolved",
        "source": source,
        "status": status,
        "resolved_status": resolved_status,
        "freshness_status": freshness_status,
        "market_phase": market_phase,
        "is_live_window": is_live_window,
        "as_of": event_at.isoformat() if event_at is not None else None,
        "lag_seconds": round(lag_seconds, 3) if lag_seconds is not None else None,
        "provider_snapshot_as_of": (
            fetched_at.isoformat() if fetched_at is not None else None
        ),
        "provider_snapshot_lag_seconds": (
            round(snapshot_lag_seconds, 3)
            if snapshot_lag_seconds is not None
            else None
        ),
        "provider_snapshot_freshness": provider_snapshot_freshness,
        "trade_state": trade_state or "unknown",
        "trade_recency": trade_recency,
        "expected_trade_date": (
            expected_trade_date.isoformat() if expected_trade_date else None
        ),
        "event_trade_date": event_trade_date.isoformat() if event_trade_date else None,
        "current_session_expected": current_session_expected,
        "current_session_satisfied": current_session_satisfied,
        "is_fallback": bool(fallback_used),
        "has_usable_data": bool(facts_usable),
        "decision_usable": bool(
            research_usable
            and freshness_status not in {"stale", "missing", "provider_error"}
            and (not current_session_expected or current_session_satisfied)
        ),
        "selection_reason": selection_reason,
        "limitations": list(normalized_limitations),
        "message": selection_reason if status != "ok" else None,
    }


def _us_requested_session_scope(value: str) -> USCapabilitySessionScope:
    try:
        return USCapabilitySessionScope(value)
    except ValueError:
        return USCapabilitySessionScope.ALL


def _us_evidence_freshness(value: object) -> EvidenceFreshness:
    try:
        return EvidenceFreshness(str(value or "").strip().lower())
    except ValueError:
        return EvidenceFreshness.UNKNOWN


def _us_trade_state(value: object) -> TradeObservationState:
    try:
        return TradeObservationState(str(value or "").strip().lower())
    except ValueError:
        return TradeObservationState.UNKNOWN


def _us_trade_recency(value: object) -> USTradeRecency:
    try:
        return USTradeRecency(str(value or "").strip().lower())
    except ValueError:
        return USTradeRecency.UNKNOWN


def _us_bar_evidence_freshness(source_status: dict | None) -> EvidenceFreshness:
    value = str((source_status or {}).get("freshness_status") or "").lower()
    if value == "stale":
        return EvidenceFreshness.STALE
    if value == "missing":
        return EvidenceFreshness.MISSING
    if value in {"current", "delayed"}:
        return EvidenceFreshness.FRESH
    if value == "off_session":
        return EvidenceFreshness.NOT_APPLICABLE
    return EvidenceFreshness.UNKNOWN


def _build_us_capability_expectations(
    *,
    market_phase: str,
    session_scope: str,
    instrument_type: InstrumentType | None,
    quote_snapshot: dict | None,
    quote_source_status: dict | None,
    bar_source_status: dict | None,
    point_count: int,
) -> dict[str, dict]:
    quote_value = (
        quote_snapshot.get("quote")
        if isinstance(quote_snapshot, dict)
        and isinstance(quote_snapshot.get("quote"), dict)
        else None
    )
    quote_trade_state = _us_trade_state(
        quote_value.get("trade_state") if quote_value else None
    )
    if quote_trade_state is TradeObservationState.AWAITING_FIRST_TRADE:
        quote_availability = USCapabilityAvailability.VALID_EMPTY
    elif (
        isinstance(quote_snapshot, dict)
        and quote_snapshot.get("facts_usable") is True
        and quote_value is not None
    ):
        quote_availability = USCapabilityAvailability.AVAILABLE
    else:
        quote_availability = USCapabilityAvailability.MISSING
    bar_availability = (
        USCapabilityAvailability.AVAILABLE
        if point_count > 0
        else USCapabilityAvailability.MISSING
    )
    requested_scope = _us_requested_session_scope(session_scope)
    phase = str(market_phase or "market_closed")
    quote_expectation = build_us_capability_expectation(
        capability_id="quote.snapshot",
        market_phase=phase,
        requested_session_scope=requested_scope,
        instrument_type=instrument_type,
        availability=quote_availability,
        evidence_freshness=_us_evidence_freshness(
            (quote_source_status or {}).get("provider_snapshot_freshness")
        ),
        provider_snapshot_freshness=_us_evidence_freshness(
            (quote_source_status or {}).get("provider_snapshot_freshness")
        ),
        trade_state=quote_trade_state,
        trade_recency=_us_trade_recency(
            (quote_source_status or {}).get("trade_recency")
        ),
    )
    bar_expectation = build_us_capability_expectation(
        capability_id="intraday.bars",
        market_phase=phase,
        requested_session_scope=requested_scope,
        instrument_type=instrument_type,
        availability=bar_availability,
        evidence_freshness=_us_bar_evidence_freshness(
            bar_source_status
        ),
        provider_snapshot_freshness=_us_evidence_freshness(
            (bar_source_status or {}).get("provider_snapshot_freshness")
        ),
        trade_state=(
            TradeObservationState.TRADE_OBSERVED
            if point_count > 0
            else TradeObservationState.UNKNOWN
        ),
        trade_recency=_us_trade_recency(
            (bar_source_status or {}).get("trade_recency")
        ),
    )
    return {
        "quote.snapshot": quote_expectation.model_dump(mode="json"),
        "intraday.bars": bar_expectation.model_dump(mode="json"),
    }


def _project_us_quote_temporal_contract(
    platform_result,
    *,
    now: datetime,
) -> tuple[dict, dict]:
    projection = dict(platform_result.projection)
    quote_value = (
        projection.get("quote")
        if isinstance(projection.get("quote"), dict)
        else None
    )
    source_status = _build_us_resolved_source_status(
        provider=projection.get("selected_provider"),
        source=projection.get("selected_source"),
        resolved_status=projection.get("status"),
        selected_event_at=(
            projection.get("selected_event_at")
            or (quote_value.get("event_at") if quote_value else None)
        ),
        selected_fetched_at=(
            quote_value.get("fetched_at") if quote_value else None
        ),
        trade_state=quote_value.get("trade_state") if quote_value else None,
        provider_snapshot_controls_freshness=True,
        fallback_used=projection.get("fallback_used") is True,
        facts_usable=projection.get("facts_usable") is True,
        research_usable=projection.get("research_usable") is True,
        selection_reason=projection.get("selection_reason"),
        limitations=projection.get("limitations"),
        session_scope="all",
        now=now,
    )
    market_phase = str(source_status.get("market_phase") or "market_closed")
    expectation = _build_us_capability_expectations(
        market_phase=market_phase,
        session_scope="all",
        instrument_type=platform_result.identity.instrument.instrument_type,
        quote_snapshot=projection,
        quote_source_status=source_status,
        bar_source_status=None,
        point_count=0,
    )["quote.snapshot"]
    projection.update(
        {
            "market_phase": market_phase,
            "capability_expectation": expectation,
            "source_status": source_status,
        }
    )
    return projection, source_status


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


def _us_intraday_fallback_payload(
    *,
    cache_key: str,
    symbol: str,
    session_scope: str,
    error_message: str,
) -> dict:
    last_good = _US_INTRADAY_LAST_GOOD.get(cache_key)
    if last_good is not None:
        _US_INTRADAY_LAST_GOOD.move_to_end(cache_key)
        payload = deepcopy(last_good)
        payload["_is_fallback"] = True
    else:
        payload = {
            "stock_id": symbol,
            "symbol": symbol,
            "source": "unavailable",
            "session_scope": session_scope,
            "session_phase": None,
            "has_extended_hours": False,
            "regular_point_count": 0,
            "extended_point_count": 0,
            "previous_close": None,
            "previous_close_source": None,
            "previous_close_trade_date": None,
            "previous_close_provider": None,
            "point_count": 0,
            "points": [],
            "warnings": [],
        }
        payload["_is_fallback"] = False

    payload["_upstream_error"] = error_message
    warning = (
        "Yahoo intraday source failed; showing the last usable payload."
        if payload["_is_fallback"]
        else "Yahoo intraday source failed and no last usable payload is available."
    )
    warnings = payload.setdefault("warnings", [])
    if warning not in warnings:
        warnings.append(warning)
    return payload


def _copy_us_intraday_payload(payload: dict) -> dict:
    return deepcopy(payload)


def _clean_setting(value: str | None) -> str:
    return (value or "").strip().strip('"').strip("'")


def _require_alphavantage_api_key() -> str:
    api_key = _clean_setting(settings.alphavantage_api_key)
    if not api_key:
        raise USMarketConfigurationError("ALPHAVANTAGE_API_KEY is not configured.")

    return api_key


def _require_fred_api_key() -> str:
    api_key = _clean_setting(settings.fred_api_key)
    if not api_key:
        raise USMarketConfigurationError("FRED_API_KEY is not configured.")

    return api_key


def _require_sec_user_agent() -> str:
    user_agent = _clean_setting(settings.us_sec_user_agent)
    if not user_agent or "set US_SEC_USER_AGENT" in user_agent:
        raise USMarketConfigurationError(
            "US_SEC_USER_AGENT is not configured. Set a descriptive User-Agent before calling SEC EDGAR APIs."
        )

    return user_agent


_apply_symbol_record = catalog_store._apply_symbol_record
upsert_us_symbol_records = catalog_store.upsert_us_symbol_records


@_translate_us_provider_errors
def sync_us_symbol_master(
    db: Session,
    *,
    include_sec_company_data: bool = True,
    deactivate_missing: bool = False,
) -> dict:
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE, previous_us_trading_day
    directory_evidence = {}
    records = fetch_symbol_directories(
        include_sec_company_data=include_sec_company_data,
        sec_user_agent=_require_sec_user_agent() if include_sec_company_data else settings.us_sec_user_agent,
        timeout_seconds=settings.us_market_http_timeout_seconds,
        **({"directory_evidence": directory_evidence, "minimum_directory_date": previous_us_trading_day(datetime.now(US_MARKET_TIMEZONE).date(), include_value=False)}
           if deactivate_missing else {}),
    )
    return upsert_us_symbol_records(
        db=db,
        records=records,
        deactivate_missing=deactivate_missing,
        **({"directory_evidence": directory_evidence} if directory_evidence else {}),
    )


@_translate_us_provider_errors
def sync_us_sec_company_data(db: Session) -> dict:
    from app.db.postgres_coordination import reserve_market_writes
    payload, _source_url = fetch_sec_company_tickers_exchange_payload(
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    sec_mapping = parse_sec_company_tickers_exchange(payload)

    updated_count = 0
    matched_tickers = set()
    reserve_market_writes(db, [catalog_store.DIRECTORY_WRITE_KEY])
    master = db.query(USStockMaster).populate_existing().filter(or_(
        USStockMaster.symbol.in_(sec_mapping), USStockMaster.symbol.like("%._"),
    ))
    for stock in master:
        ticker = sec_ticker_for_listing(stock, sec_mapping)
        if ticker is None:
            continue
        matched_tickers.add(ticker)
        if _apply_sec_company_data(stock, sec_mapping[ticker]):
            updated_count += 1

    db.commit()

    return {
        "status": "success",
        "scanned_count": len(sec_mapping),
        "created_count": 0,
        "updated_count": updated_count,
        "deactivated_count": 0,
        "missing_count": len(sec_mapping) - len(matched_tickers),
        "message": "US stock master SEC CIK data synced from SEC company tickers.",
    }


_apply_sec_company_data = catalog_store._apply_sec_company_data


def _ensure_us_stock_cik(db: Session, *, symbol: str) -> USStockMaster:
    from app.db.postgres_coordination import reserve_market_writes
    stock = get_us_stock(db, symbol=symbol)
    if _clean_setting(stock.cik):
        return stock

    payload, _source_url = fetch_sec_company_tickers_exchange_payload(
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    sec_mapping = parse_sec_company_tickers_exchange(payload)
    reserve_market_writes(db, [catalog_store.DIRECTORY_WRITE_KEY])
    db.refresh(stock)
    sec_item = sec_mapping.get(sec_ticker_for_listing(stock, sec_mapping))
    if sec_item is None or not _clean_setting(sec_item.get("cik")):
        raise USMarketConfigurationError(
            f"US symbol='{stock.symbol}' has no SEC CIK in SEC company ticker data."
        )

    if _apply_sec_company_data(stock, sec_item):
        db.commit()
        db.refresh(stock)

    return stock


list_us_stocks = catalog_store.list_us_stocks


def search_us_stocks(
    db: Session,
    *,
    keyword: str,
    limit: int = 50,
    discover_missing_exact_symbol: bool = False,
) -> list[USStockMaster]:
    keyword = keyword.strip()
    if not keyword:
        return list_us_stocks(db, is_active=True, limit=limit)

    normalized_keyword = normalize_us_symbol(keyword)
    pattern = f"%{keyword}%"
    symbol_prefix_pattern = f"{normalized_keyword}%"
    ranking = case(
        (USStockMaster.symbol == normalized_keyword, 0),
        (USStockMaster.symbol.ilike(symbol_prefix_pattern), 1),
        (USStockMaster.security_name.ilike(pattern), 2),
        (USStockMaster.sec_company_name.ilike(pattern), 3),
        else_=4,
    )

    results = (
        db.query(USStockMaster)
        .filter(
            or_(
                USStockMaster.symbol == normalized_keyword,
                USStockMaster.symbol.ilike(pattern),
                USStockMaster.security_name.ilike(pattern),
                USStockMaster.sec_company_name.ilike(pattern),
                USStockMaster.exchange.ilike(pattern),
                USStockMaster.asset_type.ilike(pattern),
            )
        )
        .order_by(ranking.asc(), USStockMaster.symbol.asc())
        .limit(limit)
        .all()
    )
    has_exact_match = any(stock.symbol == normalized_keyword for stock in results)

    if discover_missing_exact_symbol and normalized_keyword and not has_exact_match:
        is_exact_symbol_lookup = keyword.upper() == normalized_keyword
        if is_exact_symbol_lookup:
            try:
                discovered = ensure_us_stock_master(db=db, symbol=normalized_keyword)
            except USStockNotFoundError:
                return results

            return [
                discovered,
                *[stock for stock in results if stock.symbol != discovered.symbol],
            ][:limit]

    return results


get_us_stock = catalog_store.get_us_stock


def discover_us_stock_master_from_yahoo_chart(db: Session, *, symbol: str) -> USStockMaster:
    normalized_symbol = normalize_us_symbol(symbol)
    if not normalized_symbol:
        raise USStockNotFoundError("US symbol is required.")

    payload, _source_url = fetch_yahoo_chart_payload(
        symbol=normalized_symbol,
        range_value="5d",
        interval="1d",
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    record = parse_yahoo_symbol_record(payload, symbol=normalized_symbol)
    upsert_us_symbol_records(db=db, records=[record])
    return get_us_stock(db=db, symbol=record.symbol)


def ensure_us_stock_master(db: Session, *, symbol: str) -> USStockMaster:
    normalized_symbol = normalize_us_symbol(symbol)
    try:
        return get_us_stock(db=db, symbol=normalized_symbol)
    except USStockNotFoundError:
        pass

    try:
        return discover_us_stock_master_from_yahoo_chart(db=db, symbol=normalized_symbol)
    except (requests.RequestException, USMarketDataFetchError) as exc:
        raise USStockNotFoundError(
            f"US symbol='{normalized_symbol}' not found in us_stock_master and Yahoo discovery failed: {exc}"
        ) from exc


upsert_us_daily_price_records = price_store.upsert_us_daily_price_records
_us_daily_price_sample = price_store._us_daily_price_sample

def repair_us_daily_price_quality(
    db: Session,
    *,
    symbol: str | None = None,
    dry_run: bool = True,
    limit: int = 1000,
    refresh: bool = False,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 0.0,
    progress_callback: ProgressCallback | None = None,
) -> dict:
    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    if outputsize not in {"compact", "full"}:
        raise ValueError("outputsize must be one of: compact, full.")

    normalized_symbol = normalize_us_symbol(symbol) if symbol else None
    query = (
        db.query(USDailyPrice)
        .filter(USDailyPrice.provider == "yahoo_chart")
        .filter(USDailyPrice.source_url.ilike("%range=max%"))
    )

    if normalized_symbol is not None:
        query = query.filter(USDailyPrice.symbol == normalized_symbol)

    total_dirty_count = query.count()
    candidates = (
        query.order_by(
            USDailyPrice.symbol.asc(),
            USDailyPrice.trade_date.asc(),
            USDailyPrice.id.asc(),
        )
        .limit(limit)
        .all()
    )
    affected_symbols = sorted({row.symbol for row in candidates})
    sample_rows = [_us_daily_price_sample(row) for row in candidates[:25]]
    deleted_count = 0
    refresh_results: list[dict] = []
    errors: list[dict] = []

    if candidates and not dry_run:
        for row in candidates:
            db.delete(row)

        db.commit()
        deleted_count = len(candidates)

    if refresh and not dry_run and affected_symbols:
        total = len(affected_symbols)

        if progress_callback is not None:
            progress_callback(0, total, "Repairing US daily price quality.")

        for index, affected_symbol in enumerate(affected_symbols, start=1):
            try:
                result = refresh_us_daily_ohlcv(
                    db=db,
                    symbol=affected_symbol,
                    outputsize=outputsize,
                    adjusted=adjusted,
                )
                refresh_results.append(result)
            except Exception as exc:
                db.rollback()
                errors.append(
                    {
                        "symbol": affected_symbol,
                        "message": str(exc),
                    }
                )

            if progress_callback is not None:
                progress_callback(index, total, f"Repaired {index}/{total} US symbols.")

            if index < total and sleep_seconds > 0:
                time.sleep(sleep_seconds)

    if total_dirty_count == 0:
        status_value = "empty"
    elif dry_run:
        status_value = "dry_run"
    elif errors and deleted_count == 0:
        status_value = "error"
    elif errors:
        status_value = "partial_success"
    else:
        status_value = "success"

    if dry_run:
        message = "US daily price quality repair dry-run completed."
    elif deleted_count:
        message = "US daily price quality repair completed."
    else:
        message = "No matching US daily price rows required repair."

    remaining_dirty_count = (
        total_dirty_count
        if dry_run
        else max(total_dirty_count - deleted_count, 0)
    )

    return {
        "status": status_value,
        "dry_run": dry_run,
        "symbol": normalized_symbol,
        "provider": "yahoo_chart",
        "limit": limit,
        "total_dirty_count": total_dirty_count,
        "candidate_count": len(candidates),
        "remaining_dirty_count": remaining_dirty_count,
        "affected_symbol_count": len(affected_symbols),
        "deleted_count": deleted_count,
        "refreshed_symbol_count": len(refresh_results),
        "refresh_error_count": len(errors),
        "affected_symbols": affected_symbols,
        "sample_rows": sample_rows,
        "refresh_results": refresh_results,
        "errors": errors,
        "message": message,
    }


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


list_us_daily_prices = price_store.list_us_daily_prices
_list_us_ohlc_source_rows = price_store.list_us_ohlc_source_rows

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


def _us_daily_volume_totals(db: Session, *, symbol: str, now: datetime | None = None) -> dict[date, Decimal]:
    from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
    from app.us_market.daily_market_state import USInstrumentIdentityUnavailableError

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


def _project_us_intraday_payload(
    payload: dict,
    *,
    db: Session | None,
    symbol: str,
) -> dict:
    result = _copy_us_intraday_payload(payload)
    history_points = [
        point for point in result.get("points") or [] if isinstance(point, dict)
    ]
    checked_at = datetime.now(timezone.utc)
    market_phase = str(
        build_us_calendar_status(checked_at).get("phase") or "market_closed"
    )
    date_selection = select_us_intraday_trade_date(
        (point.get("time") for point in history_points),
        now=checked_at,
        market_phase=market_phase,
    )
    current_points = [
        point
        for point in history_points
        if date_selection.selected_trade_date is not None
        and datetime.fromisoformat(str(point["time"]))
        .astimezone(US_MARKET_TIMEZONE)
        .date()
        == date_selection.selected_trade_date
    ]
    result["points"] = current_points
    result["point_count"] = len(current_points)
    result["regular_point_count"] = sum(
        1 for point in current_points if point.get("session", "regular") == "regular"
    )
    result["extended_point_count"] = sum(
        1
        for point in current_points
        if point.get("session") in {"pre_market", "after_hours"}
    )
    result["has_extended_hours"] = result["extended_point_count"] > 0
    result["session_phase"] = current_points[-1].get("session") if current_points else None
    result.update(summarize_intraday_volume(current_points))
    regular_points = [
        point for point in current_points if point.get("session", "regular") == "regular"
    ]
    if regular_points:
        result["regular_session_close"] = regular_points[-1].get("price")
        result["regular_session_close_time"] = regular_points[-1].get("time")

    if current_points:
        current_trade_date = datetime.fromisoformat(str(current_points[-1]["time"])).date()
        previous_reference = previous_regular_close_from_history(
            history_points,
            market_timezone=US_MARKET_TIMEZONE,
            current_trade_date=current_trade_date,
        )
        if previous_reference is not None:
            result.update(previous_reference)

    if db is not None and not symbol.startswith("^"):
        result["volume_pace"] = build_stock_volume_pace(
            db,
            stock_id=symbol,
            market="US",
            current_points=regular_points,
            market_timezone=US_MARKET_TIMEZONE,
            daily_totals=_us_daily_volume_totals(db, symbol=symbol),
            daily_source_name="us_daily_price",
            history_market="US",
            minimum_history_points_per_day=300,
        )
    else:
        result["volume_pace"] = None
    return result


def _finalize_us_intraday_payload(
    payload: dict,
    *,
    db: Session | None,
    symbol: str,
    session_scope: str,
) -> dict:
    result = _apply_us_intraday_previous_close_reference(
        _project_us_intraday_payload(payload, db=db, symbol=symbol),
        db=db,
        symbol=symbol,
    )
    result["source_status"] = _build_us_intraday_source_status(
        result,
        session_scope=session_scope,
    )
    result.pop("_upstream_error", None)
    result.pop("_is_fallback", None)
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


def _read_us_daily_previous_close_reference(
    db: Session,
    *,
    symbol: str,
    now: datetime,
    quote_trade_date: date | None = None,
) -> tuple[dict, object | None]:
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
    try:
        daily = USDailyOhlcvPlatform(db).read(
            symbol=symbol,
            bars=30,
            now=now,
            to_date=expected_date,
        )
    except (LookupError, ValueError):
        return reference, None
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
    return reference, daily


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


def _get_us_intraday_trend_legacy(
    *,
    symbol: str,
    session_scope: str = "regular",
    interval: str = "1m",
    db: Session | None = None,
    persist_history: bool = True,
    since_revision: str | None = None,
) -> dict:
    """Read the persisted canonical US intraday cache without provider I/O.

    ``persist_history`` remains as a compatibility parameter only. Persistence
    is owned exclusively by the explicit refresh transaction path.
    """

    if session_scope not in {"regular", "extended", "all"}:
        raise ValueError("session_scope must be one of: regular, extended, all.")
    if interval not in {"1m", "5m", "15m", "30m", "1h", "4h"}:
        raise ValueError("unsupported US intraday interval")
    normalized_symbol = normalize_us_symbol(symbol)
    now = datetime.now(timezone.utc)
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

    if db is None:
        return missing_payload("Canonical US intraday cache requires a database session.")
    cache_key = (
        id(db.get_bind()),
        normalized_symbol,
        session_scope,
        interval,
        market_phase,
    )
    cache_generation = us_intraday_cache_generation(normalized_symbol)
    cached_payload = _get_us_intraday_cache(cache_key)
    if cached_payload is not None:
        return _project_us_intraday_revision_response(
            cached_payload,
            since_revision=since_revision,
        )
    platform = USIntradayMarketPlatform(db)
    quote_snapshot = None
    quote_source_status = None
    try:
        quote_read = platform.read_quote(
            symbol=normalized_symbol,
            now=now,
        )
        instrument_type = quote_read.identity.instrument.instrument_type
        quote_snapshot, quote_source_status = _project_us_quote_temporal_contract(
            quote_read,
            now=now,
        )
    except (LookupError, ValueError):
        quote_snapshot = None
    quote_value = (
        quote_snapshot.get("quote")
        if isinstance(quote_snapshot, dict)
        and quote_snapshot.get("facts_usable") is True
        and isinstance(quote_snapshot.get("quote"), dict)
        else None
    )
    quote_price = watchlist_workflows._finite_float(
        quote_value.get("last_trade_price") if quote_value else None
    )
    quote_event_at = _parse_us_evidence_time(
        quote_value.get("event_at") if quote_value else None
    )
    quote_observation = (
        {
            "value": quote_price,
            "observed_at": quote_value.get("event_at") if quote_value else None,
            "confirmed_at": quote_value.get("received_at") if quote_value else None,
            "price_semantics": "resolved_quote_last_trade",
            "provider": quote_snapshot.get("selected_provider"),
            "source": quote_snapshot.get("selected_source"),
            "status": quote_snapshot.get("status") or "unknown",
            "is_fallback": quote_snapshot.get("fallback_used") is True,
            "limitations": list(quote_snapshot.get("limitations") or []),
            "freshness_status": (
                quote_source_status.get("freshness_status")
                if quote_source_status is not None
                else "unknown"
            ),
            "decision_usable": quote_snapshot.get("research_usable") is True,
        }
        if quote_price is not None and quote_event_at is not None
        else None
    )
    previous_close_reference, daily_result = _read_us_daily_previous_close_reference(
        db,
        symbol=normalized_symbol,
        now=now,
    )
    session_date_relation = _attach_us_session_date_relation(
        quote_snapshot,
        previous_close_reference=previous_close_reference,
        now=now,
        market_phase=market_phase,
    )
    previous_close_reference = _build_us_change_reference(
        previous_close_reference=previous_close_reference,
        resolved_bars=(),
        market_phase=market_phase,
        now=now,
    )
    quote_observation = _attach_us_daily_previous_close(
        quote_observation,
        previous_close_reference,
    )
    initial_date_selection = select_us_intraday_trade_date(
        (),
        now=now,
        market_phase=market_phase,
    )
    try:
        latest_available_trade_date = platform.latest_intraday_trade_date(
            symbol=normalized_symbol,
            interval="1m",
        )
        target_trade_date = (
            initial_date_selection.expected_trade_date
            or latest_available_trade_date
        )
        if target_trade_date is None:
            return missing_payload(
                "Canonical US intraday cache has no eligible trade-date evidence.",
                quote_snapshot=quote_snapshot,
                current_observation=quote_observation,
                current_source_status=(
                    quote_source_status if quote_observation is not None else None
                ),
                previous_close_reference=previous_close_reference,
            )
        read = platform.read_intraday_bars_for_trade_date(
            symbol=normalized_symbol,
            trade_date=target_trade_date,
            bars=1000,
            now=now,
        )
        instrument_type = read.identity.instrument.instrument_type
    except LookupError as exc:
        return missing_payload(
            str(exc),
            quote_snapshot=quote_snapshot,
            current_observation=quote_observation,
            current_source_status=(
                quote_source_status if quote_observation is not None else None
            ),
            previous_close_reference=previous_close_reference,
        )
    resolved = read.result.resolved
    status_resolved = resolved
    if (
        not resolved.bars
        and initial_date_selection.current_session_expected
        and latest_available_trade_date is not None
        and latest_available_trade_date
        != initial_date_selection.expected_trade_date
    ):
        historical_status_read = platform.read_intraday_bars(
            symbol=normalized_symbol,
            bars=1,
            now=now,
        )
        status_resolved = historical_status_read.result.resolved
    previous_close_reference = _build_us_change_reference(
        previous_close_reference=previous_close_reference,
        resolved_bars=resolved.bars,
        market_phase=market_phase,
        now=now,
    )
    quote_observation = _attach_us_daily_previous_close(
        quote_observation,
        previous_close_reference,
    )
    history_points: list[dict] = []
    for bar in resolved.bars:
        session = us_session_for_timestamp(bar.start_at)
        point_session = (
            "pre_market"
            if session.value == "pre_open"
            else "after_hours"
            if session.value == "post_close"
            else "regular"
            if session.value == "continuous"
            else None
        )
        if point_session is None:
            continue
        history_points.append(
            {
                "time": bar.start_at.isoformat(),
                "price": float(bar.close_price),
                "open": float(bar.open_price),
                "high": float(bar.high_price),
                "low": float(bar.low_price),
                "volume": int(bar.volume.value) if bar.volume is not None else None,
                "volume_status": bar.volume_status,
                "session": point_session,
                "finalized": bar.finalization.value != "provisional",
                "is_partial": bar.finalization.value == "provisional",
            }
        )
    date_selection = select_us_intraday_trade_date(
        (
            *(
                point.get("time")
                for point in history_points
            ),
            latest_available_trade_date,
        ),
        now=now,
        market_phase=market_phase,
    )
    all_current_points = [
        point
        for point in history_points
        if date_selection.selected_trade_date is not None
        and datetime.fromisoformat(str(point["time"]))
        .astimezone(US_MARKET_TIMEZONE)
        .date()
        == date_selection.selected_trade_date
    ]
    current_points = [
        point
        for point in all_current_points
        if not (
            (session_scope == "regular" and point.get("session") != "regular")
            or (
                session_scope == "extended"
                and point.get("session") == "regular"
            )
        )
    ]
    # Headline/current evidence is canonical market truth and must not change
    # when the viewer switches the chart's presentation-only session scope.
    latest_point = all_current_points[-1] if all_current_points else None
    latest_point_at = _parse_us_evidence_time(
        latest_point.get("time") if latest_point else None
    )
    selected_bar_fetched_at = max(
        (
            bar.lineage.fetched_at
            for bar in status_resolved.bars
            if bar.lineage.fetched_at is not None
        ),
        default=None,
    )
    bar_source_status = _build_us_resolved_source_status(
        provider=status_resolved.health.selected_provider,
        source=status_resolved.health.selected_source,
        resolved_status=status_resolved.health.status.value,
        selected_event_at=status_resolved.health.selected_event_at,
        selected_fetched_at=selected_bar_fetched_at,
        trade_state=(
            TradeObservationState.TRADE_OBSERVED.value
            if all_current_points
            else TradeObservationState.UNKNOWN.value
        ),
        fallback_used=status_resolved.health.fallback_used,
        facts_usable=status_resolved.health.facts_usable,
        research_usable=status_resolved.health.research_usable,
        selection_reason=status_resolved.health.selection_reason,
        limitations=status_resolved.health.limitations,
        session_scope=session_scope,
        now=now,
    )
    quote_is_current_observation = bool(
        quote_price is not None
        and quote_event_at is not None
        and (
            not date_selection.current_session_expected
            or (
                quote_source_status is not None
                and quote_source_status.get("current_session_satisfied") is True
            )
        )
        and (latest_point_at is None or quote_event_at >= latest_point_at)
    )
    if quote_is_current_observation:
        current_observation = quote_observation
        current_source_status = quote_source_status
    elif latest_point and _valid_number(latest_point.get("price")):
        current_observation = {
            "value": float(latest_point["price"]),
            "observed_at": latest_point.get("time"),
            "confirmed_at": None,
            "price_semantics": "resolved_intraday_bar_close",
            "provider": resolved.health.selected_provider,
            "source": resolved.health.selected_source,
            "status": resolved.health.status.value,
            "is_fallback": resolved.health.fallback_used,
            "limitations": list(resolved.health.limitations),
            "freshness_status": bar_source_status["freshness_status"],
            "decision_usable": resolved.health.research_usable,
        }
        current_source_status = bar_source_status
    else:
        current_observation = None
        current_source_status = None
    current_observation = _attach_us_daily_previous_close(
        current_observation,
        previous_close_reference,
    )
    payload: dict = {
        "stock_id": normalized_symbol,
        "symbol": normalized_symbol,
        "source": status_resolved.health.selected_source or status_resolved.health.selected_provider or "canonical_cache",
        "interval": "1m",
        "source_interval": "1m",
        "effective_interval": "1m",
        "session_scope": session_scope,
        "points": current_points,
        "point_count": len(current_points),
        **previous_close_reference,
        "volume_pace": None,
        "quote_snapshot": quote_snapshot,
        "session_date_relation": session_date_relation,
        "current_observation": current_observation,
        "current_source_status": current_source_status,
        "bar_source_status": bar_source_status,
        "source_url": None,
        "warnings": list(
            dict.fromkeys(
                (*read.result.limitations, *resolved.health.limitations)
            )
        ),
        # Compatibility alias: source_status remains chart/bar health.
        "source_status": bar_source_status,
    }
    if current_points:
        regular_bars = tuple(
            bar
            for bar in resolved.bars
            if bar.volume is not None
            and us_session_for_timestamp(bar.start_at) is MarketSession.CONTINUOUS
        )
        latest_regular = max(
            regular_bars,
            key=lambda bar: bar.start_at,
            default=None,
        )
        current_date = (
            latest_regular.start_at.astimezone(US_MARKET_TIMEZONE).date()
            if latest_regular is not None
            else datetime.fromisoformat(str(current_points[-1]["time"]))
            .astimezone(US_MARKET_TIMEZONE)
            .date()
        )
        historical_sessions = None
        if (
            latest_regular is not None
            and resolved.health.selected_provider
            and resolved.health.selected_source
        ):
            try:
                historical_sessions = platform.read_volume_sessions(
                    symbol=normalized_symbol,
                    provider=resolved.health.selected_provider,
                    source=resolved.health.selected_source,
                    current_trade_date=current_date,
                    comparison_time=latest_regular.start_at.astimezone(
                        US_MARKET_TIMEZONE
                    ).time(),
                    max_sessions=20,
                )
            except ValueError:
                payload.setdefault("warnings", []).append(
                    "Canonical US historical volume aggregates are unavailable."
                )
        if daily_result is not None:
            try:
                payload["volume_pace"] = build_us_resolved_volume_pace(
                    symbol=normalized_symbol,
                    intraday_bars=resolved.bars,
                    daily_bars=daily_result.result.resolved.bars,
                    historical_sessions=historical_sessions,
                )
            except (LookupError, ValueError):
                payload.setdefault("warnings", []).append(
                    "Canonical US Daily volume pace is unavailable."
                )
        if previous_close_reference.get("previous_close_status") != "current":
            payload.setdefault("warnings", []).append("Canonical US Daily previous close is unavailable.")
    if payload.get("volume_pace") is None:
        payload.setdefault("warnings", []).append(
            "US intraday volume pace is unavailable until resolved Daily evidence is available."
        )
    full_payload = finalize_temporal_payload(
        payload,
        quote_snapshot=quote_snapshot,
        quote_source_status=quote_source_status,
        bar_source_status=bar_source_status,
        coverage_points=all_current_points,
        date_selection=date_selection,
    )
    _set_us_intraday_cache(cache_key, full_payload, expected_generation=cache_generation)
    return _project_us_intraday_revision_response(
        full_payload,
        since_revision=since_revision,
    )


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
    from app.us_market.historical_intraday import USIntradayRequestedScope, requested_us_intraday_scope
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
    """Compatibility facade over the canonical US Market Truth owner."""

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
            USIntradayRequestedScope, requested_us_intraday_scope,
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
        return _get_us_intraday_trend_legacy(
            symbol=normalized_symbol,
            session_scope=session_scope,
            interval=interval,
            db=None,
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


def _resolve_cik_for_symbol(db: Session, symbol: str) -> str:
    stock = _ensure_us_stock_cik(db, symbol=symbol)
    cik = _clean_setting(stock.cik)
    if not cik:
        raise USMarketConfigurationError(
            f"US symbol='{stock.symbol}' has no SEC CIK in SEC company ticker data."
        )

    return cik


upsert_us_sec_fact_records = fundamentals_store.upsert_us_sec_fact_records


@_translate_us_provider_errors
def refresh_us_sec_companyfacts(
    db: Session,
    *,
    symbol: str,
) -> dict:
    caller_transaction = db.in_transaction() and (
        bool(db.new or db.dirty or db.deleted) or db.get_bind().dialect.name != "sqlite"
        or db.connection().connection.driver_connection.in_transaction
    )
    normalized_symbol = normalize_us_symbol(symbol)
    cik = _resolve_cik_for_symbol(db, normalized_symbol)
    submissions_payload, submissions_source_url = fetch_sec_submissions_payload(
        cik=cik,
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    submissions_snapshot = parse_sec_submissions(
        submissions_payload,
        source_url=submissions_source_url,
    )
    from app.us_market.classification_sync import USSicSyncRequest, sync_us_sic_classification
    from sqlalchemy.exc import SQLAlchemyError

    classification = {"status": "skipped", "reason": "SUBMISSIONS_SIC_UNAVAILABLE"}
    if submissions_payload.get("sic"):
        try:
            sic_result = sync_us_sic_classification(
                db, request=USSicSyncRequest(symbols=[normalized_symbol]),
                submissions_by_symbol={normalized_symbol: (submissions_payload, submissions_source_url)},
            )
            classification = sic_result.model_dump(mode="json")
        except (SQLAlchemyError, ValueError) as exc:
            db.rollback()
            logger.warning("SEC SIC side result unavailable for %s (%s)", normalized_symbol, type(exc).__name__)
            classification = {"status": "unavailable", "reason": type(exc).__name__}
    submissions_cache_persisted = SEC_SUBMISSIONS_CACHE.put(
        submissions_snapshot,
        cache_path=submissions_cache_path_for_session(
            db,
            configured_path=settings.us_sec_submissions_cache_path,
        ),
    )
    latest_remote_filing = submissions_snapshot.latest_relevant_filing
    relevant = [filing for filing in submissions_snapshot.filings
                if filing.form in RELEVANT_SEC_FORMS and filing.is_xbrl is not False
                and filing.report_date and filing.filing_date]
    periods = sorted({filing.report_date for filing in relevant}, reverse=True)
    requested_periods = set(periods[:financials_service.MAX_FINANCIAL_PERIODS])
    required = {f.accession_number: f for f in relevant if f.report_date in requested_periods}
    existing = {accession for (accession,) in db.query(USSecCompanyFact.accession_number).filter(
        USSecCompanyFact.cik == cik, USSecCompanyFact.accession_number.in_(required)
    ).distinct()} if required else set()
    prior_local_filing = fundamentals_store.latest_us_sec_filing_fact(
        db,
        symbol=normalized_symbol,
    )
    if (
        prior_local_filing is not None
        and latest_remote_filing is not None
        and prior_local_filing.accession_number == latest_remote_filing.accession_number
        and existing == required.keys()
    ):
        freshness = evaluate_sec_filing_freshness(
            local_accession_number=prior_local_filing.accession_number,
            local_filing_date=prior_local_filing.filed_date,
            local_fetched_at=prior_local_filing.fetched_at,
            expected_accession_number=latest_remote_filing.accession_number,
            expected_filing_date=latest_remote_filing.filing_date,
            last_checked_at=submissions_snapshot.fetched_at,
        )
        return {
            "status": "success",
            "symbol": normalized_symbol,
            "cik": cik,
            "fetched_count": 0,
            "inserted_count": 0,
            "updated_count": 0,
            "submissions_fetched_count": len(submissions_snapshot.filings),
            "submissions_cache_persisted": submissions_cache_persisted,
            "sic_classification": classification,
            "prior_local_accession_number": prior_local_filing.accession_number,
            "latest_local_accession_number": prior_local_filing.accession_number,
            "latest_remote_accession_number": latest_remote_filing.accession_number,
            "freshness": freshness.to_dict(),
            "message": "US SEC company facts already match the latest EDGAR filing.",
        }
    options = dict(sec_user_agent=_require_sec_user_agent(), timeout_seconds=settings.us_market_http_timeout_seconds)
    result = {"inserted_count": 0, "updated_count": 0}
    fetched_count = 0
    archives = []
    def persist(records):
        nonlocal fetched_count
        if not records:
            return
        if caller_transaction:
            counts = upsert_us_sec_fact_records(db, records)
        else:
            counts = run_with_sqlite_write_retry(db, lambda: upsert_us_sec_fact_records(db, records),
                reset_session_before_attempt=True, reserve_writer=True)
        for key in result:
            result[key] += counts[key]
        fetched_count += len(records)

    if not prior_local_filing or not latest_remote_filing or latest_remote_filing.accession_number not in existing:
        try:
            payload, source_url = fetch_sec_companyfacts_payload(cik=cik, **options)
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404 or not required:
                raise
        else:
            records = parse_sec_companyfacts(payload, symbol=normalized_symbol, source_url=source_url)
            persist(records)
            existing.update(record.accession_number for record in records)
    for accession, filing in required.items():
        if accession in existing:
            continue
        try:
            body, url = fetch_sec_filing_instance(cik, filing, **options)
            records, receipt = parse_filing_instance(body, cik=cik, symbol=normalized_symbol, filing=filing,
                source_url=url, entity_name=submissions_payload.get("name"))
        except (USMarketDataFetchError, requests.RequestException) as exc:
            archives.append({"accession": accession, "status": "unavailable", "reason": str(exc)})
            if getattr(getattr(exc, "response", None), "status_code", None) in {403, 429}:
                break
            continue
        persist(records)
        existing.add(accession)
        archives.append({**receipt, "status": "persisted"})
    latest_local_filing = fundamentals_store.latest_us_sec_filing_fact(
        db,
        symbol=normalized_symbol,
    )
    freshness = evaluate_sec_filing_freshness(
        local_accession_number=(
            latest_local_filing.accession_number if latest_local_filing else None
        ),
        local_filing_date=(latest_local_filing.filed_date if latest_local_filing else None),
        local_fetched_at=(latest_local_filing.fetched_at if latest_local_filing else None),
        expected_accession_number=(
            latest_remote_filing.accession_number if latest_remote_filing else None
        ),
        expected_filing_date=(
            latest_remote_filing.filing_date if latest_remote_filing else None
        ),
        last_checked_at=submissions_snapshot.fetched_at,
    )

    return {
        "status": "success" if freshness.status == "current" and required.keys() <= existing else "partial",
        "symbol": normalized_symbol,
        "cik": cik,
        "fetched_count": fetched_count,
        "filing_archives": archives,
        "missing_accessions": sorted(required.keys() - existing),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "submissions_fetched_count": len(submissions_snapshot.filings),
        "submissions_cache_persisted": submissions_cache_persisted,
        "sic_classification": classification,
        "prior_local_accession_number": (
            prior_local_filing.accession_number if prior_local_filing else None
        ),
        "latest_local_accession_number": (
            latest_local_filing.accession_number if latest_local_filing else None
        ),
        "latest_remote_accession_number": (
            latest_remote_filing.accession_number if latest_remote_filing else None
        ),
        "freshness": freshness.to_dict(),
        "message": "US SEC company facts refreshed from EDGAR.",
    }


list_us_sec_company_facts = fundamentals_store.list_us_sec_company_facts
_latest_us_sec_fact_for_tag = fundamentals_store._latest_us_sec_fact_for_tag
_latest_us_sec_fact_for_tags = fundamentals_store._latest_us_sec_fact_for_tags
_us_sec_metric_to_dict = fundamentals_store._us_sec_metric_to_dict

def get_us_sec_fundamental_summary(db: Session, *, symbol: str) -> dict:
    stock = get_us_stock(db, symbol=symbol)
    metrics: list[dict] = []
    entity_name = stock.sec_company_name

    for metric, tags in SEC_FUNDAMENTAL_METRIC_TAGS.items():
        selected_fact = _latest_us_sec_fact_for_tags(
            db,
            symbol=stock.symbol,
            tags=tags,
        )
        if selected_fact is None:
            continue

        entity_name = selected_fact.entity_name or entity_name
        metrics.append(_us_sec_metric_to_dict(metric, selected_fact))

    return {
        "symbol": stock.symbol,
        "cik": stock.cik,
        "entity_name": entity_name,
        "metric_count": len(metrics),
        "metrics": metrics,
    }


def get_us_sec_financial_contract(
    db: Session,
    *,
    symbol: str,
    mode: str = "current_comparable",
    periods: int = 8,
    as_of: datetime | None = None,
) -> dict:
    return financials_service.build_us_sec_financial_contract(
        db,
        symbol=symbol,
        mode=mode,
        periods=periods,
        as_of=as_of,
    )


def get_us_sec_insider_transactions(
    db: Session,
    *,
    symbol: str,
    from_date: date | None = None,
    to_date: date | None = None,
    codes: list[str] | tuple[str, ...] | None = None,
    include_derivatives: bool = True,
    limit: int = 100,
    cursor: str | None = None,
    now: datetime | None = None,
) -> dict:
    return ownership_service.read_insider_transactions(
        db,
        symbol=symbol,
        from_date=from_date,
        to_date=to_date,
        codes=codes,
        include_derivatives=include_derivatives,
        limit=limit,
        cursor=cursor,
        now=now,
    )


def get_us_sec_institutional_holdings(
    db: Session,
    *,
    symbol: str,
    manager_limit: int = 50,
) -> dict:
    return ownership_13f_analytics.get_13f_symbol_contract(
        db,
        symbol=symbol,
        manager_limit=manager_limit,
    )


def refresh_us_sec_insider_transactions(
    db: Session,
    *,
    symbol: str,
    max_filings: int = 50,
) -> dict:
    return ownership_service.sync_form4_symbol(
        db,
        symbol=symbol,
        max_filings=max_filings,
    )


upsert_us_company_profile_records = fundamentals_store.upsert_us_company_profile_records


@_translate_us_provider_errors
def refresh_us_company_profile_from_alphavantage(
    db: Session,
    *,
    symbol: str,
) -> dict:
    api_key = _require_alphavantage_api_key()
    normalized_symbol = normalize_us_symbol(symbol)
    payload, source_url = fetch_alphavantage_overview_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    record = parse_alphavantage_company_profile(
        payload,
        symbol=normalized_symbol,
        source_url=source_url,
    )
    result = upsert_us_company_profile_records(db, [record])

    return {
        "status": "success",
        "provider": "alphavantage",
        "symbol": record.symbol,
        "fetched_count": 1,
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US company profile refreshed from Alpha Vantage overview.",
    }


get_us_company_profile = fundamentals_store.get_us_company_profile
list_us_company_profiles = fundamentals_store.list_us_company_profiles

upsert_us_corporate_action_records = fundamentals_store.upsert_us_corporate_action_records


@_translate_us_provider_errors
def refresh_us_corporate_actions_from_alphavantage(
    db: Session,
    *,
    symbol: str,
) -> dict:
    api_key = _require_alphavantage_api_key()
    normalized_symbol = normalize_us_symbol(symbol)

    dividend_payload, dividend_source_url = fetch_alphavantage_dividends_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    split_payload, split_source_url = fetch_alphavantage_splits_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )

    records = [
        *parse_alphavantage_dividends(
            dividend_payload,
            symbol=normalized_symbol,
            source_url=dividend_source_url,
        ),
        *parse_alphavantage_splits(
            split_payload,
            symbol=normalized_symbol,
            source_url=split_source_url,
        ),
    ]
    result = upsert_us_corporate_action_records(db, records)

    return {
        "status": "success",
        "provider": "alphavantage",
        "symbol": normalized_symbol,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US corporate actions refreshed from Alpha Vantage.",
    }


list_us_corporate_actions = fundamentals_store.list_us_corporate_actions

upsert_us_short_volume_records = fundamentals_store.upsert_us_short_volume_records


@_translate_us_provider_errors
def refresh_us_short_volume_from_finra(
    db: Session,
    *,
    trade_date: date,
) -> dict:
    text, source_url = fetch_finra_short_volume_payload(
        trade_date=trade_date,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    records = parse_finra_short_volume(
        text,
        trade_date=trade_date,
        source_url=source_url,
    )
    result = upsert_us_short_volume_records(db, records, reconcile_legacy_symbols=True)

    return {
        "status": "success",
        "provider": "finra",
        "trade_date": trade_date,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US short volume refreshed from FINRA daily short sale volume.",
        "raw_payload_hash": records[0].raw_payload_hash,
        "source_url": source_url,
        "reconciled_symbol_count": result["reconciled_symbol_count"],
    }


list_us_short_volumes = fundamentals_store.list_us_short_volumes

upsert_macro_series_observation_records = fundamentals_store.upsert_macro_series_observation_records


@_translate_us_provider_errors
def refresh_fred_macro_series(
    db: Session,
    *,
    series_id: str,
    observation_start: date | None = None,
    observation_end: date | None = None,
    latest_limit: int | None = None,
) -> dict:
    api_key = _require_fred_api_key()
    normalized_series_id = series_id.strip().upper()
    payload, source_url = fetch_fred_series_observations_payload(
        series_id=normalized_series_id,
        api_key=api_key,
        observation_start=observation_start,
        observation_end=observation_end,
        timeout_seconds=settings.us_market_http_timeout_seconds,
        **({"latest_limit": latest_limit} if latest_limit is not None else {}),
    )
    try:
        metadata = fetch_fred_series_metadata(series_id=normalized_series_id, api_key=api_key,
                                              timeout_seconds=settings.us_market_http_timeout_seconds)
    except (requests.RequestException, ValueError, USMarketDataFetchError):
        metadata = {}
    records = parse_fred_series_observations(
        payload,
        series_id=normalized_series_id,
        source_url=source_url,
        series_name=metadata.get("title"), unit=metadata.get("units"), frequency=metadata.get("frequency"),
    )
    # An observations request can cover an arbitrary historical slice. The
    # series endpoint independently identifies the latest period at check time.
    latest_period = str(metadata.get("observation_end") or "")
    matched = next((row for row in records if row.observation_date.isoformat() == latest_period
                    and row.value is not None), None)
    latest_receipt = ({"series_id": normalized_series_id, "latest_period": latest_period,
                       "series_updated_at": metadata["last_updated"],
                       "latest_value_hash": matched.raw_payload_hash if matched else None}
                      if latest_period and metadata.get("id") == normalized_series_id and metadata.get("last_updated") else None)
    result = upsert_macro_series_observation_records(db, records, latest_receipt=latest_receipt)

    return {
        "status": "success" if metadata and records else "partial",
        "provider": "fred",
        "series_id": normalized_series_id,
        "external_call_count": 2,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": ("Macro series observations and metadata refreshed from FRED." if metadata
                    else "Macro observations refreshed. FRED series metadata could not be verified."),
    }


list_macro_series_observations = fundamentals_store.list_macro_series_observations
latest_fred_series_receipt = fundamentals_store.latest_fred_series_receipt

get_us_watchlist_group = watchlist_store.get_us_watchlist_group
_validate_us_watchlist_parent = watchlist_store._validate_us_watchlist_parent
create_us_watchlist_group = watchlist_store.create_us_watchlist_group
list_us_watchlist_groups = watchlist_store.list_us_watchlist_groups
_us_group_to_tree_node = watchlist_store._us_group_to_tree_node
get_us_watchlist_tree = watchlist_store.get_us_watchlist_tree
update_us_watchlist_group = watchlist_store.update_us_watchlist_group
_get_us_descendant_group_ids = watchlist_store._get_us_descendant_group_ids
delete_us_watchlist_group = watchlist_store.delete_us_watchlist_group

def _ensure_us_stock_exists(db: Session, symbol: str) -> USStockMaster:
    return ensure_us_stock_master(db=db, symbol=symbol)


_us_watchlist_item_to_dict = watchlist_store._us_watchlist_item_to_dict

def create_us_watchlist_item(
    db: Session,
    payload: USWatchlistItemCreate,
) -> dict:
    get_us_watchlist_group(db, payload.group_id)
    stock = _ensure_us_stock_exists(db, payload.symbol)
    payload_data = payload.model_dump()
    payload_data["symbol"] = stock.symbol

    item = USWatchlistItem(**payload_data)
    db.add(item)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise USWatchlistDuplicateItemError(
            f"US symbol='{stock.symbol}' already exists in group id={payload.group_id}."
        ) from exc

    db.refresh(item)
    return _us_watchlist_item_to_dict(db, item)


get_us_watchlist_item = watchlist_store.get_us_watchlist_item
list_us_watchlist_items = watchlist_store.list_us_watchlist_items
list_us_watchlist_symbols = watchlist_store.list_us_watchlist_symbols

_close_value = watchlist_metrics._close_value
_latest_distinct_us_daily_rows = watchlist_metrics._latest_distinct_us_daily_rows
_latest_us_daily_close_reference = watchlist_metrics._latest_us_daily_close_reference
_us_intraday_latest_trade_date = watchlist_metrics._us_intraday_latest_trade_date
_us_regular_session_close_reference = watchlist_metrics._us_regular_session_close_reference
_us_reference_trade_date = watchlist_metrics._us_reference_trade_date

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


_sum_us_intraday_volume = watchlist_metrics._sum_us_intraday_volume
_compact_us_intraday_points = watchlist_metrics._compact_us_intraday_points
_parse_us_row_trade_date = watchlist_metrics._parse_us_row_trade_date
_us_row_trade_date = watchlist_metrics._us_row_trade_date


def _read_us_watchlist_resolved_daily_batch(
    db: Session,
    *,
    symbols: list[str],
    bars: int,
) -> dict[str, dict]:
    return read_resolved_us_daily_bars_for_symbols(
        db=db,
        symbols=symbols,
        bars=bars,
        expected_trade_date=expected_us_daily_price_date(),
        now=datetime.now(timezone.utc),
    )


def _refresh_us_watchlist_daily_through_platform(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
    adjusted: bool = False,
    rollout_state=None,
) -> dict:
    return refresh_us_daily_ohlcv(
        db=db,
        symbol=symbol,
        outputsize=outputsize,
        adjusted=adjusted,
        rollout_state=rollout_state,
    )

def _us_watchlist_workflow_dependencies() -> watchlist_workflows.USWatchlistWorkflowDependencies:
    return watchlist_workflows.USWatchlistWorkflowDependencies(
        expected_daily_price_date=expected_us_daily_price_date,
        resolved_daily_batch_loader=_read_us_watchlist_resolved_daily_batch,
        current_quote_overlay_loader=_get_us_current_quote_overlay,
        refresh_daily_prices=_refresh_us_watchlist_daily_through_platform,
        ensure_stock=_ensure_us_stock_exists,
        refresh_sec_facts=refresh_us_sec_companyfacts,
        refresh_company_profile=refresh_us_company_profile_from_alphavantage,
        refresh_corporate_actions=refresh_us_corporate_actions_from_alphavantage,
    )


def _us_ranking_freshness(rows: list[dict], requested_symbol_count: int) -> dict:
    return watchlist_workflows._us_ranking_freshness(
        rows,
        requested_symbol_count,
        dependencies=_us_watchlist_workflow_dependencies(),
    )

def _get_us_current_quote_overlay(
    symbol: str,
    *,
    db: Session | None = None,
    now: datetime | None = None,
) -> dict | None:
    if db is None:
        return None
    requested_at = now or datetime.now(timezone.utc)
    platform_result = USIntradayMarketPlatform(db).read_quote(
        symbol=normalize_us_symbol(symbol),
        now=requested_at,
    )
    projection, source_status = _project_us_quote_temporal_contract(
        platform_result,
        now=requested_at,
    )
    quote = projection.get("quote")
    if projection.get("facts_usable") is not True or not isinstance(quote, dict):
        return None
    latest_price = watchlist_workflows._finite_float(quote.get("last_trade_price"))
    if latest_price is None:
        return None
    selected_session = projection.get("selected_session")

    try:
        quote_at = datetime.fromisoformat(str(quote.get("event_at") or projection.get("selected_event_at")).replace("Z", "+00:00"))
        if quote_at.utcoffset() is None or quote_at > requested_at:
            return None
    except ValueError:
        return None
    quote_date = quote_at.astimezone(US_MARKET_TIMEZONE).date()
    if quote.get("trade_date") is not None and str(quote["trade_date"]) != quote_date.isoformat():
        return None
    from app.us_market.session_policy import us_session_for_timestamp
    if selected_session != us_session_for_timestamp(quote_at).value:
        return None
    reference, _daily = _read_us_daily_previous_close_reference(
        db, symbol=symbol, now=requested_at, quote_trade_date=quote_date)
    return {
        "time": quote.get("event_at") or projection.get("selected_event_at"),
        "session": selected_session,
        "close": float(latest_price),
        "trade_date": quote_date,
        "previous_close": reference.get("prior_regular_close"),
        "previous_close_trade_date": reference.get("prior_regular_close_trade_date"),
        "previous_close_status": reference.get("prior_regular_close_status"),
        "source": projection.get("selected_source"),
        "provider": projection.get("selected_provider"),
        "has_extended_hours": selected_session in {"pre_open", "post_close"},
        "selection_reason": projection.get("selection_reason"),
        "fallback_used": bool(projection.get("fallback_used")),
        "is_live": bool(
            source_status.get("is_live_window")
            and source_status.get("decision_usable")
        ),
        "limitations": list(projection.get("limitations") or ()),
    }


def get_us_watchlist_ranking(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    rank_by: str = "none",
    sort_order: str = "asc",
    use_current_quote: bool = False,
    use_intraday: bool = False,
    intraday_limit: int = 30,
    intraday_session_scope: str = "regular",
) -> dict:
    return watchlist_workflows.get_us_watchlist_ranking(
        db,
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        rank_by=rank_by,
        sort_order=sort_order,
        use_current_quote=use_current_quote,
        use_intraday=use_intraday,
        intraday_limit=intraday_limit,
        intraday_session_scope=intraday_session_scope,
    )

def get_us_watchlist_technical_radar(
    db: Session,
    *,
    group_id: int,
    include_children: bool = True,
    enabled_only: bool = True,
    mode: str = "action",
    max_results: int = 30,
    calculation_limit: int = 100,
    use_intraday: bool = False,
    intraday_limit: int = 30,
) -> dict:
    ranking = get_us_watchlist_ranking(
        db=db,
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        rank_by="none",
        sort_order="asc",
        use_intraday=use_intraday,
        intraday_limit=intraday_limit,
    )
    symbols = [
        normalize_us_symbol(row.get("symbol"))
        for row in ranking.get("results", [])
        if normalize_us_symbol(row.get("symbol"))
    ]
    histories: dict[str, list[TechnicalRadarBar]] = {}
    dependencies = _us_watchlist_workflow_dependencies()
    resolved_daily_by_symbol = dependencies.resolved_daily_batch_loader(
        db=db,
        symbols=symbols,
        bars=calculation_limit,
    )

    for symbol in symbols:
        resolved_daily = resolved_daily_by_symbol.get(symbol, {})
        history: list[TechnicalRadarBar] = []
        for bar in resolved_daily.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            trade_date = _parse_us_row_trade_date(bar.get("start_at"))
            open_price = watchlist_workflows._finite_float(bar.get("open_price"))
            high_price = watchlist_workflows._finite_float(bar.get("high_price"))
            low_price = watchlist_workflows._finite_float(bar.get("low_price"))
            close_price = watchlist_workflows._finite_float(bar.get("close_price"))
            volume_value = watchlist_workflows._finite_float(bar.get("volume"))
            if (
                trade_date is None
                or open_price is None
                or high_price is None
                or low_price is None
                or close_price is None
            ):
                continue
            history.append(
                TechnicalRadarBar(
                    trade_date=trade_date,
                    open=open_price,
                    high=high_price,
                    low=low_price,
                    close=close_price,
                    volume=(
                        int(volume_value)
                        if volume_value is not None and volume_value >= 0
                        else None
                    ),
                    volume_unit=bar.get("volume_unit"),
                    volume_source=bar.get("source"),
                )
            )
        histories[symbol] = history

    radar = build_technical_watchlist_radar(
        ranking=ranking,
        histories=histories,
        market="US",
        include_children=include_children,
        mode=mode,
        max_results=max_results,
    )
    radar["group_id"] = radar.get("group_id") or group_id
    return radar


def refresh_us_watchlist_daily_prices(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 12.0,
    progress_callback: ProgressCallback | None = None,
    explicit_operation: bool = False,
) -> dict:
    return watchlist_workflows.refresh_us_watchlist_daily_prices(
        db,
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        outputsize=outputsize,
        adjusted=adjusted,
        sleep_seconds=sleep_seconds,
        progress_callback=progress_callback,
        explicit_operation=explicit_operation,
    )


_compact_us_resource_result = watchlist_workflows._compact_us_resource_result


def _refresh_us_symbol_resources(
    db: Session,
    *,
    symbol: str,
    include_daily: bool,
    include_sec_facts: bool,
    include_profile: bool,
    include_actions: bool,
    outputsize: str,
    adjusted: bool,
) -> dict:
    return watchlist_workflows._refresh_us_symbol_resources(
        db,
        dependencies=_us_watchlist_workflow_dependencies(),
        symbol=symbol,
        include_daily=include_daily,
        include_sec_facts=include_sec_facts,
        include_profile=include_profile,
        include_actions=include_actions,
        outputsize=outputsize,
        adjusted=adjusted,
    )


def refresh_us_watchlist_resources(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    include_daily: bool = True,
    include_sec_facts: bool = True,
    include_profile: bool = True,
    include_actions: bool = False,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 12.0,
    progress_callback: ProgressCallback | None = None,
    checkpoint=None,
    resume_state: dict | None = None,
    symbols_filter: list[str] | None = None,
) -> dict:
    return watchlist_workflows.refresh_us_watchlist_resources(
        db,
        **({"symbols_filter": symbols_filter} if symbols_filter is not None else {}),
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        include_daily=include_daily,
        include_sec_facts=include_sec_facts,
        include_profile=include_profile,
        include_actions=include_actions,
        outputsize=outputsize,
        adjusted=adjusted,
        sleep_seconds=sleep_seconds,
        progress_callback=progress_callback,
        checkpoint=checkpoint,
        resume_state=resume_state,
    )

def update_us_watchlist_item(
    db: Session,
    item_id: int,
    payload: USWatchlistItemUpdate,
) -> dict:
    item = get_us_watchlist_item(db, item_id)
    update_data = payload.model_dump(exclude_unset=True)

    if "group_id" in update_data:
        get_us_watchlist_group(db, update_data["group_id"])

    if "symbol" in update_data:
        stock = _ensure_us_stock_exists(db, update_data["symbol"])
        update_data["symbol"] = stock.symbol

    for key, value in update_data.items():
        setattr(item, key, value)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise USWatchlistDuplicateItemError(
            "Duplicate US symbol in the same watchlist group."
        ) from exc

    db.refresh(item)
    return _us_watchlist_item_to_dict(db, item)


delete_us_watchlist_item = watchlist_store.delete_us_watchlist_item
