"""Market-owned capability catalog for Taiwan intraday bar providers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

from app.market_data.contracts import AuthorityClass, InstrumentType, Market, MarketSession
from app.market_data.provider_catalog import (
    AcquisitionMode,
    DescriptorTargetKind,
    ProviderCapabilityDescriptorV2,
)


TW_INTRADAY_BARS_CAPABILITY_ID = "intraday.bars"

FUGLE_INTRADAY_PROVIDER = "fugle_marketdata"
FUGLE_INTRADAY_SOURCE = "fugle_candles_stream"
FUGLE_INTRADAY_RESOURCE_ID = "tw.fugle.candles.stream"
FUGLE_INTRADAY_PARSER_VERSION = "fugle.websocket.candles.v1"
FUGLE_HTTP_INTRADAY_SOURCE = "fugle_intraday_candles"
FUGLE_HTTP_INTRADAY_RESOURCE_ID = "tw.fugle.candles.http"
FUGLE_HTTP_INTRADAY_PARSER_VERSION = "fugle.http.candles.v1"
FUGLE_HISTORY_SOURCE = "fugle_historical_candles"
FUGLE_HISTORY_RESOURCE_ID = "tw.fugle.historical.candles.http"
FUGLE_HISTORY_PARSER_VERSION = "fugle.http.historical.candles.v1"
# https://developer.fugle.tw/docs/data/http-api/historical/candles/
FUGLE_MINUTE_HISTORY_START = date(2023, 5, 23)
FUGLE_MINUTE_HISTORY_RELEASE = time(16, 30)

KGI_INTRADAY_PROVIDER = "kgi_superpy"
KGI_INTRADAY_SOURCE = "kgi_superpy_minute_kbars"
KGI_INTRADAY_RESOURCE_ID = "tw.kgi.minute_kbars.stream"
# v1 treated the provider callback timestamp as the canonical bucket start and
# projected ``total_amount`` as minute turnover. Production overlap against
# NStock showed the timestamp identifies the bucket end, while KGI documents
# ``total_amount`` as cumulative. v2 intentionally makes old v1 rows fail the
# repository binding check instead of silently mixing shifted and corrected bars.
KGI_INTRADAY_PARSER_VERSION = "kgi.superpy.minute_kbars.v2"

NSTOCK_INTRADAY_PROVIDER = "nstock"
NSTOCK_INTRADAY_SOURCE = "nstock_minute_stock_data"
NSTOCK_INTRADAY_RESOURCE_ID = "tw.nstock.minute.bars"
NSTOCK_INTRADAY_PARSER_VERSION = "nstock.minute-stock-data.v1"

YAHOO_INTRADAY_PROVIDER = "yahoo_finance_chart"
YAHOO_INTRADAY_SOURCE = "yahoo_finance_chart"
YAHOO_INTRADAY_RESOURCE_ID = "tw.yahoo.chart.intraday"
# v1 trusted Yahoo's epoch timestamp as an exact canonical minute boundary.
# Production payloads can carry a stable seconds offset (for example 09:01:10),
# which overlaps exchange-aligned NStock/KGI bars after composition. v2 keeps
# that raw provider timestamp in lineage and canonicalizes the bucket itself to
# the Taiwan minute grid. Persisted v1 rows therefore fail closed at the
# repository binding instead of being silently reinterpreted.
YAHOO_INTRADAY_PARSER_VERSION = "yahoo.chart.v8.intraday.v2"


NSTOCK_INTRADAY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=NSTOCK_INTRADAY_PROVIDER,
    market=Market.TW,
    capability_id=TW_INTRADAY_BARS_CAPABILITY_ID,
    resource_id=NSTOCK_INTRADAY_RESOURCE_ID,
    supported_sessions=(MarketSession.CONTINUOUS, MarketSession.CLOSING_AUCTION,
                        MarketSession.CLOSE_RESOLUTION, MarketSession.POST_CLOSE, MarketSession.CLOSED),
    authority=AuthorityClass.VENDOR,
    target_kinds=(DescriptorTargetKind.INSTRUMENT,),
    venue_scope=("TWSE", "TPEX"),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1m",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=10,
    can_produce_live=True,
    can_produce_final=False,
    max_timeout_seconds=20,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=1,
    # The date-stamped last session may survive a closure. Only the market
    # calendar owner can extend this binding for that specific session.
    supports_current_date_window=True,
    health_ttl_seconds=60,
    allow_unknown_health=True,
    limitations=("CURRENT_SESSION_ONLY", "VENDOR_BEST_EFFORT"),
)

FUGLE_INTRADAY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=FUGLE_INTRADAY_PROVIDER,
    market=Market.TW,
    capability_id=TW_INTRADAY_BARS_CAPABILITY_ID,
    resource_id=FUGLE_INTRADAY_RESOURCE_ID,
    authority=AuthorityClass.VENDOR,
    target_kinds=(DescriptorTargetKind.INSTRUMENT,),
    venue_scope=("TWSE", "TPEX"),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1m",),
    acquisition_modes=(AcquisitionMode.SUBSCRIPTION,),
    priority=5,
    can_produce_live=True,
    can_produce_final=False,
    max_timeout_seconds=20,
    max_external_calls_per_attempt=0,
    max_subscriptions_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=1,
    health_ttl_seconds=30,
    allow_unknown_health=True,
    allow_disconnected_connect=True,
    limitations=(
        "API_KEY_REQUIRED",
        "ACTIVE_STOCK_ONLY",
        "BASIC_PLAN_ONE_CONNECTION_FIVE_SUBSCRIPTIONS",
        "BOARD_LOTS_CONVERTED_TO_SHARES",
        "BACKGROUND_MATERIALIZATION_REQUIRED",
    ),
)

KGI_INTRADAY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=KGI_INTRADAY_PROVIDER,
    market=Market.TW,
    capability_id=TW_INTRADAY_BARS_CAPABILITY_ID,
    resource_id=KGI_INTRADAY_RESOURCE_ID,
    authority=AuthorityClass.BROKER,
    target_kinds=(DescriptorTargetKind.INSTRUMENT,),
    venue_scope=("TWSE", "TPEX"),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1m",),
    acquisition_modes=(AcquisitionMode.SUBSCRIPTION,),
    priority=8,
    can_produce_live=True,
    can_produce_final=True,
    max_timeout_seconds=5,
    max_external_calls_per_attempt=0,
    max_subscriptions_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=1,
    health_ttl_seconds=30,
    allow_unknown_health=True,
    limitations=(
        "ACTIVE_KGI_LEASE_REQUIRED",
        "MATERIALIZED_FROM_BOUNDED_STREAM_BUFFER",
        "BROKER_AUTHORITY",
        "PROVIDER_BUCKET_END_NORMALIZED_TO_CANONICAL_START",
        "PROVIDER_TOTAL_AMOUNT_CUMULATIVE_NOT_MINUTE_TURNOVER",
    ),
)

YAHOO_INTRADAY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=YAHOO_INTRADAY_PROVIDER,
    market=Market.TW,
    capability_id=TW_INTRADAY_BARS_CAPABILITY_ID,
    resource_id=YAHOO_INTRADAY_RESOURCE_ID,
    authority=AuthorityClass.VENDOR,
    target_kinds=(DescriptorTargetKind.INSTRUMENT,),
    venue_scope=("TWSE", "TPEX"),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1m",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=20,
    can_produce_live=False,
    can_produce_final=False,
    max_timeout_seconds=20,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=5,
    supports_dated_queries=True,
    # Dated period1/period2 is independent of the relative range. Probed
    # successfully at 27 days and HTTP 422 at 30 days. Never a retention SLA.
    max_lookback_days=29,
    health_ttl_seconds=300,
    allow_unknown_health=True,
    limitations=(
        "VENDOR_DELAY_POSSIBLE",
        "PROVIDER_DEFAULT_ADJUSTMENT",
        "BASE_1M_ONLY",
        "PROVIDER_TIMESTAMP_NORMALIZED_TO_MINUTE_GRID",
        "PROVIDER_RAW_TIMESTAMP_PRESERVED_IN_LINEAGE",
    ),
)

FUGLE_HTTP_INTRADAY_DESCRIPTOR = NSTOCK_INTRADAY_DESCRIPTOR.model_copy(update={
    "provider_key": FUGLE_INTRADAY_PROVIDER,
    "resource_id": FUGLE_HTTP_INTRADAY_RESOURCE_ID,
    "priority": 6,
    "max_timeout_seconds": 5,
    "limitations": ("API_KEY_REQUIRED", "CURRENT_SESSION_ONLY", "ROUND_LOT_ONLY",
                    "CUMULATIVE_AVERAGE_NOT_MINUTE_TURNOVER"),
})

FUGLE_HISTORY_DESCRIPTOR = FUGLE_HTTP_INTRADAY_DESCRIPTOR.model_copy(update={
    "resource_id": FUGLE_HISTORY_RESOURCE_ID, "priority": 7,
    # Inclusive span strictly shorter than one calendar year. The HTTP owner
    # also checks month/day. The shared 5,000-row cap binds 1m requests first.
    "max_range_days": 366,
    "can_produce_live": False, "supports_current_date_window": False,
    "supports_dated_queries": True, "supported_sessions": (MarketSession.CLOSED,),
    "limitations": ("API_KEY_REQUIRED", "ROUND_LOT_ONLY", "HISTORICAL_ONLY"),
})

TW_INTRADAY_DESCRIPTORS = (
    FUGLE_INTRADAY_DESCRIPTOR,
    FUGLE_HTTP_INTRADAY_DESCRIPTOR,
    KGI_INTRADAY_DESCRIPTOR,
    NSTOCK_INTRADAY_DESCRIPTOR,
    YAHOO_INTRADAY_DESCRIPTOR,
)


@dataclass(frozen=True, slots=True)
class TaiwanIntradaySourceBinding:
    descriptor: ProviderCapabilityDescriptorV2
    source: str
    parser_version: str
    source_type: str = "api"
    auth_type: str = "none"
    reliability_level: str = "vendor"


_BINDINGS = (
    TaiwanIntradaySourceBinding(
        descriptor=FUGLE_HISTORY_DESCRIPTOR, source=FUGLE_HISTORY_SOURCE,
        parser_version=FUGLE_HISTORY_PARSER_VERSION, auth_type="api_key",
    ),
    TaiwanIntradaySourceBinding(
        descriptor=FUGLE_HTTP_INTRADAY_DESCRIPTOR,
        source=FUGLE_HTTP_INTRADAY_SOURCE,
        parser_version=FUGLE_HTTP_INTRADAY_PARSER_VERSION,
        auth_type="api_key",
    ),
    TaiwanIntradaySourceBinding(
        descriptor=FUGLE_INTRADAY_DESCRIPTOR,
        source=FUGLE_INTRADAY_SOURCE,
        parser_version=FUGLE_INTRADAY_PARSER_VERSION,
        source_type="stream",
        auth_type="api_key",
        reliability_level="vendor",
    ),
    TaiwanIntradaySourceBinding(
        descriptor=KGI_INTRADAY_DESCRIPTOR,
        source=KGI_INTRADAY_SOURCE,
        parser_version=KGI_INTRADAY_PARSER_VERSION,
        source_type="stream",
        auth_type="broker_credentials",
        reliability_level="broker",
    ),
    TaiwanIntradaySourceBinding(
        descriptor=NSTOCK_INTRADAY_DESCRIPTOR,
        source=NSTOCK_INTRADAY_SOURCE,
        parser_version=NSTOCK_INTRADAY_PARSER_VERSION,
    ),
    TaiwanIntradaySourceBinding(
        descriptor=YAHOO_INTRADAY_DESCRIPTOR,
        source=YAHOO_INTRADAY_SOURCE,
        parser_version=YAHOO_INTRADAY_PARSER_VERSION,
    ),
)


MATERIALIZATION_TARGET_PREFIX = "tw-demand:"


def minute_materialization_target(venue, symbol, day):
    return f"{MATERIALIZATION_TARGET_PREFIX}TW:{venue}:{symbol}:{day}:tw.intraday.1m:1m"


def intraday_session_descriptors(*, target, now, fugle_available, descriptors=TW_INTRADAY_DESCRIPTORS):
    """Bind calendar-specific reach before the shared planner orders routes."""
    from app.market.trading_calendar import TAIWAN_TZ, taiwan_presentation_session
    local = now.astimezone(TAIWAN_TZ)
    catalog = tuple(descriptors)
    if not fugle_available:
        catalog = tuple(d for d in catalog if d.resource_id not in {
            FUGLE_HTTP_INTRADAY_RESOURCE_ID, FUGLE_HISTORY_RESOURCE_ID})
    if target is None or target >= local.date():
        return catalog
    if target == taiwan_presentation_session(local)["trade_date"]:
        # Never advertise previous-day coverage to a live quote or to an
        # arbitrary date. Both adapters still verify their response date.
        return tuple(d.model_copy(update={"supports_dated_queries": True,
            "max_lookback_days": (local.date() - target).days}) if d.supports_current_date_window else d
            for d in catalog)
    if (target >= FUGLE_MINUTE_HISTORY_START and FUGLE_HTTP_INTRADAY_DESCRIPTOR in catalog
            and not any(d.resource_id == FUGLE_HISTORY_RESOURCE_ID for d in catalog)):
        catalog += (FUGLE_HISTORY_DESCRIPTOR.model_copy(update={
            "max_lookback_days": (local.date() - FUGLE_MINUTE_HISTORY_START).days}),)
    return catalog


def intraday_source_binding(
    *,
    provider: str,
    source: str,
    resource_id: str | None = None,
) -> TaiwanIntradaySourceBinding | None:
    for binding in _BINDINGS:
        if (
            binding.descriptor.provider_key == provider
            and binding.source == source
            and (
                resource_id is None
                or binding.descriptor.resource_id == resource_id
            )
        ):
            return binding
    return None


__all__ = [
    "FUGLE_INTRADAY_DESCRIPTOR",
    "FUGLE_INTRADAY_PARSER_VERSION",
    "FUGLE_INTRADAY_PROVIDER",
    "FUGLE_INTRADAY_RESOURCE_ID",
    "FUGLE_INTRADAY_SOURCE",
    "KGI_INTRADAY_DESCRIPTOR",
    "KGI_INTRADAY_PARSER_VERSION",
    "KGI_INTRADAY_PROVIDER",
    "KGI_INTRADAY_RESOURCE_ID",
    "KGI_INTRADAY_SOURCE",
    "NSTOCK_INTRADAY_DESCRIPTOR",
    "NSTOCK_INTRADAY_PARSER_VERSION",
    "NSTOCK_INTRADAY_PROVIDER",
    "NSTOCK_INTRADAY_RESOURCE_ID",
    "NSTOCK_INTRADAY_SOURCE",
    "TW_INTRADAY_BARS_CAPABILITY_ID",
    "TW_INTRADAY_DESCRIPTORS",
    "TaiwanIntradaySourceBinding",
    "YAHOO_INTRADAY_DESCRIPTOR",
    "YAHOO_INTRADAY_PARSER_VERSION",
    "YAHOO_INTRADAY_PROVIDER",
    "YAHOO_INTRADAY_RESOURCE_ID",
    "YAHOO_INTRADAY_SOURCE",
    "intraday_source_binding",
]
