from datetime import date, datetime
from app.market_data.contracts import AuctionObservation, AuctionBreadthObservation, BreadthLimitObservation, PublishedBreadthLimits
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.market.financial_metric_semantics import source_reported_financial_semantics


class TaiwanDecisionPriceRead(BaseModel):
    """Market-owned price qualification; absence never authorizes alias fallback."""

    value: float | None = None
    decision_usable: bool = False
    execution_usable: bool = False
    source_kind: str = "unavailable"
    source: str | None = None
    provider: str | None = None
    event_time: datetime | None = None
    trade_date: date | None = None
    age_seconds: float | None = None
    semantics: str = "unavailable"
    quality: dict[str, Any] = Field(default_factory=dict)
    reason: str = "QUALIFIED_PRICE_UNAVAILABLE"


class MarketCalendarReleaseWindowRead(BaseModel):
    key: str
    label: str
    release_time: str
    release_at: datetime
    next_release_at: datetime
    expected_trade_date: date | None = None
    expected_data_key: str | None = None
    status: str
    is_released: bool
    assumption: str | None = None


class MarketCalendarSessionRead(BaseModel):
    preopen_time: str | None = None
    pre_market_open_time: str | None = None
    open_time: str
    close_time: str
    after_hours_close_time: str | None = None
    lunch_start_time: str | None = None
    lunch_end_time: str | None = None
    next_session_start_at: datetime
    is_polling_window: bool
    is_extended_polling_window: bool = False
    is_after_close: bool


class MarketCalendarPresentationSessionRead(BaseModel):
    trade_date: date
    state: str
    is_current_trading_day: bool
    rollover_time: str
    next_transition_at: datetime


class MarketCalendarMarketStatusRead(BaseModel):
    market: str
    timezone: str
    checked_at: datetime
    date: date
    is_trading_day: bool
    phase: str
    current_session_trade_date: date | None = None
    reason: str
    holiday_name: str | None = None
    previous_trading_day: date
    previous_completed_trading_day: date | None = None
    next_trading_day: date
    session: MarketCalendarSessionRead
    presentation_session: MarketCalendarPresentationSessionRead | None = None
    release_windows: dict[str, MarketCalendarReleaseWindowRead] = Field(default_factory=dict)
    calendar_source: str | None = None
    calendar_verified_years: list[int] = Field(default_factory=list)
    calendar_limit: str | None = None
    calendar_cache_status: str = "fallback"
    calendar_last_refreshed_at: datetime | None = None
    calendar_source_url: str | None = None
    calendar_warning: str | None = None


class MarketCalendarStatusRead(BaseModel):
    kind: str
    generated_at: datetime
    markets: dict[str, MarketCalendarMarketStatusRead] = Field(default_factory=dict)


class MarketCalendarRefreshResultRead(BaseModel):
    market: str
    status: str
    provider: str
    source_url: str | None = None
    fetched_at: datetime | None = None
    holiday_count: int = 0
    verified_years: list[int] = Field(default_factory=list)
    error_message: str | None = None


class MarketCalendarRefreshRead(BaseModel):
    kind: str
    started_at: datetime
    completed_at: datetime
    requested_markets: list[str] = Field(default_factory=list)
    request_limit: int
    success_count: int
    error_count: int
    results: dict[str, MarketCalendarRefreshResultRead] = Field(default_factory=dict)


class TaiwanDispositionSecurityRead(BaseModel):
    provider: str
    market: str
    source_url: str
    announced_date: date | None = None
    stock_id: str
    stock_name: str | None = None
    start_date: date
    end_date: date
    matching_interval_minutes: int | None = None
    reason: str | None = None
    measure: str | None = None
    requires_full_precollection: bool = False
    margin_trading_suspended: bool = False
    detail: str | None = None
    status: str
    is_active: bool


class TaiwanDispositionStatusRead(BaseModel):
    stock_id: str
    checked_at: datetime
    is_disposition: bool
    is_active: bool
    status: str
    cache_status: str
    cache_fetched_at: datetime | None = None
    warning: str | None = None
    provider: str | None = None
    market: str | None = None
    source_url: str | None = None
    announced_date: date | None = None
    stock_name: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    matching_interval_minutes: int | None = None
    reason: str | None = None
    measure: str | None = None
    requires_full_precollection: bool = False
    margin_trading_suspended: bool = False
    detail: str | None = None


class TaiwanDispositionSourceStatusRead(BaseModel):
    provider: str
    market: str
    source: str
    source_url: str
    status: str
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_error: str | None = None
    warning: str | None = None
    entry_count: int = 0


class TaiwanDispositionListRead(BaseModel):
    kind: str
    generated_at: datetime
    as_of: date
    active_count: int
    upcoming_count: int
    result_count: int
    sources: dict[str, TaiwanDispositionSourceStatusRead] = Field(default_factory=dict)
    results: list[TaiwanDispositionSecurityRead] = Field(default_factory=list)


class TaiwanDispositionRefreshProviderRead(BaseModel):
    provider: str
    market: str
    status: str
    entry_count: int
    source_url: str
    error_message: str | None = None


class TaiwanDispositionRefreshRead(BaseModel):
    kind: str
    started_at: datetime
    completed_at: datetime
    request_limit: int
    success_count: int
    error_count: int
    active_count: int
    upcoming_count: int
    results: dict[str, TaiwanDispositionRefreshProviderRead] = Field(default_factory=dict)


class TaiwanCorporateEventRead(BaseModel):
    event_id: str
    event_type: str
    timing_status: str
    provider: str
    market: str
    source_name: str
    source_url: str
    stock_id: str
    stock_name: str | None = None
    start_date: date
    end_date: date
    start_time: str | None = None
    title: str
    summary: str | None = None
    location: str | None = None
    cash_dividend: float | None = None
    stock_dividend_ratio: float | None = None
    financial_report_related: bool = False
    related_event_id: str | None = None
    company_url: str | None = None
    video_url: str | None = None
    status: str
    days_until: int


class TaiwanCorporateEventWindowFailureRead(BaseModel):
    provider: str
    market: str
    window: str
    stage: str
    status: str
    exception_type: str
    attempt_count: int
    retryable: bool
    message: str
    http_status_code: int | None = None
    rate_limited: bool = False
    retry_after_seconds: int | None = None


class TaiwanCorporateEventSourceStatusRead(BaseModel):
    provider: str
    market: str
    source: str
    source_url: str
    status: str
    fetched_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_error: str | None = None
    last_failure_details: list[TaiwanCorporateEventWindowFailureRead] = Field(
        default_factory=list
    )
    partial_success: bool = False
    successful_windows: list[str] = Field(default_factory=list)
    recovered_windows: list[str] = Field(default_factory=list)
    retry_count: int = 0
    warning: str | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None
    entry_count: int = 0


class TaiwanCorporateEventListRead(BaseModel):
    kind: str
    generated_at: datetime
    as_of: date
    date_from: date
    date_to: date
    stock_id: str | None = None
    market: str | None = None
    event_types: list[str] = Field(default_factory=list)
    result_count: int
    warning: str | None = None
    sources: dict[str, TaiwanCorporateEventSourceStatusRead] = Field(default_factory=dict)
    results: list[TaiwanCorporateEventRead] = Field(default_factory=list)


class TaiwanStockEventSummaryRead(BaseModel):
    stock_id: str
    checked_at: datetime
    reminder_days: int
    cache_status: str
    cache_fetched_at: datetime | None = None
    warning: str | None = None
    result_count: int
    results: list[TaiwanCorporateEventRead] = Field(default_factory=list)


class TaiwanStockEventHistoryRead(BaseModel):
    stock_id: str
    checked_at: datetime
    history_years: int
    cache_status: str
    cache_fetched_at: datetime | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None
    warning: str | None = None
    total_count: int
    result_count: int
    results: list[TaiwanCorporateEventRead] = Field(default_factory=list)


class TaiwanCorporateEventRefreshProviderRead(BaseModel):
    provider: str
    market: str
    status: str
    entry_count: int
    request_count: int
    retry_count: int = 0
    successful_windows: list[str] = Field(default_factory=list)
    recovered_windows: list[str] = Field(default_factory=list)
    failure_details: list[TaiwanCorporateEventWindowFailureRead] = Field(
        default_factory=list
    )
    source_url: str
    error_message: str | None = None


class TaiwanCorporateEventRefreshRead(BaseModel):
    kind: str
    started_at: datetime
    completed_at: datetime
    request_limit: int
    request_count: int
    success_count: int
    partial_count: int = 0
    error_count: int
    event_count: int
    results: dict[str, TaiwanCorporateEventRefreshProviderRead] = Field(default_factory=dict)


class TaiwanSourceHealthEntryRead(BaseModel):
    resource: str
    label: str
    frequency: str
    target: str
    status: str
    ok: bool
    row_count: int
    required: bool = True
    latest_data_date: date | None = None
    latest_data_key: str | None = None
    latest_updated_at: datetime | None = None
    expected_data_date: date | None = None
    expected_data_key: str | None = None
    freshness_lag_days: int | None = None
    release_status: str | None = None
    release_is_released: bool | None = None
    data_quality: str
    reason: str
    provider: str | None = None
    source: str | None = None
    latest_observed_at: datetime | None = None
    age_seconds: int | None = None
    stale_after_seconds: int | None = None
    latest_event_id: int | None = None
    latest_event_at: datetime | None = None
    latest_event_status: str | None = None
    latest_event_severity: str | None = None
    latest_event_message: str | None = None
    recent_event_count: int = 0
    recent_error_count: int = 0
    consecutive_error_count: int = 0
    health_dimensions: dict[str, Any] = Field(default_factory=dict)
    status_dimensions: dict[str, Any] = Field(default_factory=dict)


class TaiwanSourceHealthSummaryRead(BaseModel):
    entry_count: int
    ok_count: int
    empty_count: int
    stale_count: int
    not_applicable_count: int
    error_count: int
    status_dimensions: dict[str, Any] = Field(default_factory=dict)


class TaiwanSourceHealthRead(BaseModel):
    kind: str
    generated_at: datetime
    filters: dict[str, str | None] = Field(default_factory=dict)
    market_calendar: dict[str, Any] = Field(default_factory=dict)
    summary: TaiwanSourceHealthSummaryRead
    entries: list[TaiwanSourceHealthEntryRead] = Field(default_factory=list)


class MarketDailyPriceRead(BaseModel):
    id: int

    source_id: int
    raw_result_id: int

    trade_date: date

    stock_id: str
    stock_name: str | None = None

    trade_volume: int | None = None
    trade_value: int | None = None

    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    close_price: float | None = None

    price_change: float | None = None
    transaction_count: int | None = None

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ParseTwseDailyResultRead(BaseModel):
    raw_result_id: int
    source_id: int
    parser_type: str
    status: str

    parsed_count: int
    skipped_count: int
    inserted_count: int
    replaced_trade_dates: list[date]

    message: str | None = None


class MarketDailyChartRead(BaseModel):
    time: date

    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None

    volume: int | None = None
    trade_value: int | None = None
    trade_value_unit: str | None = None
    transaction_count: int | None = None
    finalization: str | None = None
    release_status: str | None = None
    trading_scope: str | None = None
    official_final: bool | None = None
    indicator_eligible: bool | None = None
    technical_eligible: bool | None = None
    is_partial: bool | None = None
    finalized: bool | None = None
    limitations: list[str] = Field(default_factory=list)
    raw_receipt_id: str | None = None
    source: str | None = None


class TwseBackfillMonthRead(BaseModel):
    month: str
    url: str

    fetch_log_id: int | None = None
    raw_result_id: int | None = None

    http_status_code: int | None = None
    data_quality_status: str | None = None
    data_quality_message: str | None = None
    row_count: int | None = None

    parsed_count: int = 0
    skipped_count: int = 0

    status: str
    error_message: str | None = None


class TwseBackfillResultRead(BaseModel):
    stock_id: str
    stock_name: str | None = None
    source_id: int

    start_date: date
    end_date: date

    requested_month_count: int
    fetched_month_count: int
    skipped_existing_month_count: int = 0

    parsed_count: int
    inserted_count: int
    skipped_count: int

    status: str
    message: str

    months: list[TwseBackfillMonthRead]


class MarketOhlcChartRead(BaseModel):
    stock_id: str
    timeframe: str
    bars: int
    requested_bar_count: int
    available_bar_count: int
    returned_point_count: int
    earliest_available_trade_date: date | None = None
    latest_available_trade_date: date | None = None
    expected_minimum_bar_count: int
    missing_session_count: int
    coverage_status: str
    bootstrap_recommended: bool
    limitations: list[str] = Field(default_factory=list)
    bars_legacy_count: int
    deprecated_fields: list[str] = Field(default_factory=list)
    lookback_days: int
    from_date: date
    to_date: date
    requested_to_date: date | None = None
    point_count: int
    points: list[MarketDailyChartRead]
    backfill: dict | None = None
    intraday_overlay: dict[str, Any] | None = None
    volume_unit: str | None = None
    trade_value_unit: str | None = None
    currency: str | None = None
    volume_semantics: str = "not_provided"
    volume_status: str = "not_provided"
    data_quality: str = "ok"
    warnings: list[str] = Field(default_factory=list)
    latest_data_date: date | None = None
    latest_finalized_data_date: date | None = None
    base_latest_data_date: date | None = None
    base_official_final: bool | None = None
    display_latest_data_date: date | None = None
    display_has_provisional: bool = False
    expected_data_date: date | None = None
    freshness_status: str = "missing"
    is_current: bool = False
    refresh_recommended: bool = True
    release_status: str | None = None
    official_final: bool | None = None
    trading_scope: str | None = None
    research_usable: bool = False
    decision_usable: bool = False


class ChartDrawingSnapshotWrite(BaseModel):
    label: str | None = None
    time_mode: str | None = None
    selected_drawing_id: str | None = None
    drawings: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] | None = None
    source: str = "frontend"


class ChartDrawingSnapshotRead(BaseModel):
    id: int
    market: str
    symbol: str
    timeframe: str
    label: str | None = None
    time_mode: str | None = None
    selected_drawing_id: str | None = None
    drawing_count: int
    drawings: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] | None = None
    source: str
    created_at: datetime
    updated_at: datetime


class HistoricalAuctionFreshnessRead(BaseModel):
    status: Literal["historical"] = "historical"
    is_current: Literal[False] = False
    is_live: Literal[False] = False


class TaiwanCompletedAuctionBreadthRead(AuctionBreadthObservation):
    status: Literal["historical"] = "historical"
    coverage_count: int = Field(ge=0)
    market_session: str
    as_of: datetime
    received_at: datetime
    is_provisional: Literal[True] = True
    decision_usable: Literal[False] = False
    freshness: HistoricalAuctionFreshnessRead


class MarketBreadthRead(BaseModel):
    market: str
    version: str | None = None
    state_contract_version: str | None = None
    status: str | None = None
    market_session: str | None = None
    price_semantics: str | None = None
    decision_usable: bool = False
    is_provisional: bool = False
    official: bool = False
    finalization: str = "unknown"
    session_semantics: str | None = None
    universe_source: str | None = None
    scope: str | None = None
    label: str | None = None
    trade_date: date | None = None
    as_of: datetime | None = None
    snapshot_as_of: datetime | None = None
    oldest_price_as_of: datetime | None = None
    newest_price_as_of: datetime | None = None
    advance_count: int
    decline_count: int
    unchanged_count: int
    total_count: int
    received_count: int | None = None
    received_coverage_ratio: float | None = None
    classified_coverage_ratio: float | None = None
    observation_coverage_count: int | None = Field(default=None, ge=0)
    observation_coverage_ratio: float | None = Field(default=None, ge=0, le=1)
    observation_coverage_status: str = "unknown"
    directional_coverage_count: int | None = Field(default=None, ge=0)
    directional_coverage_ratio: float | None = Field(default=None, ge=0, le=1)
    directional_coverage_status: str = "unknown"
    directional_unavailable_count: int | None = Field(default=None, ge=0)
    valid_no_trade_count: int | None = Field(default=None, ge=0)
    trade_state_resolution_status: str = "unknown"
    observation_received_at: datetime | None = None
    observation_received_freshness: str | None = None
    last_trade_recency: str | None = None
    acquisition_diagnostics: dict[str, Any] | None = None
    classification_summary: dict[str, int | None] = Field(default_factory=dict)
    classification_reason_counts: dict[str, int] = Field(default_factory=dict)
    classification_diagnostics: dict[str, int] = Field(default_factory=dict)
    limits: BreadthLimitObservation | None = None
    published_limits: PublishedBreadthLimits | None = None
    limit_up_count: int | None = None
    limit_down_count: int | None = None
    trade_value: int | None = None
    coverage_count: int | None = None
    classified_count: int | None = None
    coverage_ratio: float | None = None
    universe_definition: dict[str, Any] | None = None
    universe_count: int | None = None
    unknown_count: int | None = None
    received_unclassified_count: int | None = None
    message_count: int | None = None
    missing_count: int | None = None
    not_received_count: int | None = None
    coverage_reason_counts: dict[str, int | None] = Field(default_factory=dict)
    reconciliation_status: str | None = None
    reconciliation_formula: str | None = None
    partition_total: int | None = None
    warnings: list[str] = Field(default_factory=list)
    source: str | None = None
    provider: str | None = None
    raw_result_id: str | None = None
    trade_value_is_estimate: bool | None = None
    trade_value_semantics: str | None = None
    trade_value_confidence: str | None = None
    official_flag: bool | None = None
    lineage: dict[str, Any] | None = None
    auction_breadth: dict[str, Any] | None = None
    latest_completed_auctions: list[TaiwanCompletedAuctionBreadthRead] = Field(default_factory=list)


class MarketBreadthStatusRead(BaseModel):
    slot: str = "market_breadth"
    status: str
    scope: str | None = None
    source: str | None = None
    market_session: str | None = None
    decision_usable: bool = False
    reason: str | None = None
    warnings: list[str] = Field(default_factory=list)


class MarketIndexSnapshotRead(BaseModel):
    index_id: str
    label: str
    short_label: str
    market: str
    symbol: str
    source: str
    as_of: datetime | None = None
    time: date | None = None

    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    previous_close: float | None = None
    previous_close_trade_date: date | None = None
    previous_close_source: str | None = None
    previous_close_provider: str | None = None
    previous_close_authority: str | None = None
    previous_close_finalization: str | None = None
    previous_close_status: str = "missing"
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    estimated_volume: int | None = None
    trade_value: int | None = None
    estimated_trade_value: int | None = None

    ma20: float | None = None
    price_vs_ma20: float | None = None
    point_count: int = 0
    points: list[MarketDailyChartRead] = Field(default_factory=list)
    breadth: MarketBreadthRead | None = None
    latest_completed_auctions: list[TaiwanCompletedAuctionBreadthRead] = Field(default_factory=list)
    breadth_status: MarketBreadthStatusRead
    error_message: str | None = None
    resolution_version: str | None = None
    resolution_id: str | None = None
    acquisition_policy: str | None = None
    current_observation: dict[str, Any] | None = None
    official_close: dict[str, Any] | None = None
    completed_official_index: dict[str, Any] | None = None
    completed_official_breadth: dict[str, Any] | None = None
    data_core: dict[str, Any] | None = None
    breadth_lanes: dict[str, Any] | None = None
    current_data_core: dict[str, Any] | None = None
    data_core_projection_scope: dict[str, str] | None = None
    decision_usable: bool = False
    resolution: dict[str, Any] | None = None


class MarketIndexSummaryRead(BaseModel):
    as_of: datetime
    source: str
    indices: list[MarketIndexSnapshotRead]
    cache_status: str = "unknown"
    refresh_recommended: bool = False
    warnings: list[str] = Field(default_factory=list)
    resolution_version: str | None = None
    acquisition_policy: str | None = None
    data_core_contract_version: str | None = None


class TaiwanMarketVolumeBaselineRead(BaseModel):
    requested_days: int
    sample_days: int
    qualified_sample_days: int = Field(default=0, ge=0)
    qualification_reason_codes: list[str] = Field(default_factory=list)
    median_cumulative_trade_value: int | None = None
    pace_ratio: float | None = None
    status: str = "warming_up"
    readiness_status: str | None = None
    remaining_sample_days: int | None = Field(default=None, ge=0)
    expected_ready_after_sessions: int | None = Field(default=None, ge=0)
    next_fill: str | None = None
    backfill_status: str | None = None
    sample_status: str = "empty"
    authority_status: str = "unavailable"
    decision_usable: bool = False
    pace_ratio_status: str = "insufficient_history"
    comparison_minute: str | None = None
    comparison_trade_date: str | None = None
    component_scope: dict[str, list[Any]] = Field(default_factory=dict)
    comparison_identity: dict[str, dict[str, Any]] = Field(default_factory=dict)
    samples: list[dict[str, Any]] = Field(default_factory=list)


class TaiwanMarketTradeValueQualificationRead(BaseModel):
    status: Literal["qualified", "best_effort", "unverified"] = "unverified"
    decision_usable: bool = False
    acquisition_complete: bool | None = None
    price_coverage_ratio: float | None = Field(default=None, ge=0, le=1)
    reason_codes: list[str] = Field(default_factory=list)


class TaiwanMarketVolumeMarketRead(BaseModel):
    market: str
    index_id: str
    cumulative_trade_value: int | None = None
    estimated_full_day_trade_value: int | None = None
    advance_count: int | None = None
    decline_count: int | None = None
    unchanged_count: int | None = None
    total_count: int | None = None
    session_status: str
    quality_status: str
    source: str
    source_category: str
    official_flag: bool
    derived_flag: bool
    component_raw_result_ids: list[str] = Field(default_factory=list)
    component_time_skew_seconds: int | None = None
    calculation_version: str | None = None
    lineage_complete: bool = False
    scope: str | None = None
    breadth_contract_version: str | None = None
    trade_value_semantics: str | None = None
    trade_value_is_estimate: bool | None = None
    comparison_identity: dict[str, Any] = Field(default_factory=dict)
    acquisition_diagnostics: dict[str, Any] | None = None
    coverage_reason_counts: dict[str, int] | None = None
    trade_value_qualification: TaiwanMarketTradeValueQualificationRead = Field(
        default_factory=TaiwanMarketTradeValueQualificationRead
    )


class TaiwanMarketVolumeStateRead(BaseModel):
    kind: str
    generated_at: datetime
    as_of: datetime | None = None
    trade_date: date | None = None
    status: str
    session_status: str
    comparison_minute: str | None = None
    calculation_basis: str | None = None
    current_cumulative_trade_value: int | None = None
    available_cumulative_trade_value: int | None = None
    estimated_cumulative_trade_value: int | None = None
    official_cumulative_trade_value: int | None = None
    vendor_reported_cumulative_trade_value: int | None = None
    trade_value_available: bool = False
    trade_value_complete: bool = False
    # Completeness above describes aligned values; qualification proves scope
    # representativeness independently and fails closed for legacy payloads.
    trade_value_qualification: TaiwanMarketTradeValueQualificationRead = Field(
        default_factory=TaiwanMarketTradeValueQualificationRead
    )
    baseline_readiness_status: str = "warming_up"
    expected_5d_ready_after_sessions: int | None = Field(default=None, ge=0)
    expected_20d_ready_after_sessions: int | None = Field(default=None, ge=0)
    next_fill: str | None = None
    missing: list[str] = Field(default_factory=list)
    field_status: dict[str, Any] = Field(default_factory=dict)
    currency: str = "TWD"
    trade_value_unit: str = "TWD"
    trade_value_coverage_status: str = "missing"
    trade_value_authority_status: str = "unavailable"
    trade_value_status: str = "missing"
    baseline_diagnostics: dict[str, Any] = Field(default_factory=dict)
    comparison_identity: dict[str, dict[str, Any]] = Field(default_factory=dict)
    previous_minute_cumulative_trade_value: int | None = None
    one_minute_trade_value_change: int | None = None
    same_time_baseline_5d: TaiwanMarketVolumeBaselineRead
    same_time_baseline_20d: TaiwanMarketVolumeBaselineRead
    history_trade_dates: list[str] = Field(default_factory=list)
    markets: list[TaiwanMarketVolumeMarketRead] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MarketIndexDailyStatRefreshRead(BaseModel):
    status: str
    index_id: str
    market: str
    source: str | None = None
    requested_month_count: int
    fetched_month_count: int
    skipped_existing_month_count: int
    inserted_count: int
    updated_count: int
    errors: list[dict[str, Any]] = Field(default_factory=list)
    message: str


class MarketChipResourceStatusRead(BaseModel):
    resource: str
    status: str
    data_date: date | None = None
    expected_data_date: date | None = None
    pending_trade_date: date | None = None
    source: str | None = None
    reason: str | None = None
    coverage_count: int | None = None
    total_count: int | None = None
    warnings: list[str] = Field(default_factory=list)


class MarketChipDailyRead(BaseModel):
    id: int
    index_id: str
    market: str
    trade_date: date

    close_value: float | None = None
    price_change: float | None = None
    price_change_pct: float | None = None
    trade_value: int | None = None

    foreign_futures_net_oi: int | None = None
    foreign_futures_net_oi_change: int | None = None
    retail_futures_net_oi: int | None = None
    retail_futures_net_oi_change: int | None = None

    put_volume: int | None = None
    call_volume: int | None = None
    put_call_volume_ratio_pct: float | None = None
    put_open_interest: int | None = None
    call_open_interest: int | None = None
    put_call_open_interest_ratio_pct: float | None = None

    total_institutional_net_value: int | None = None
    foreign_investor_net_value: int | None = None
    investment_trust_net_value: int | None = None
    dealer_net_value: int | None = None
    dealer_self_net_value: int | None = None
    dealer_hedge_net_value: int | None = None
    government_bank_net_value: int | None = None

    margin_balance_change_value: int | None = None
    margin_balance_change_shares: int | None = None
    short_balance_change_shares: int | None = None
    margin_status: MarketChipResourceStatusRead
    government_bank_status: MarketChipResourceStatusRead

    source_grade: str
    source_details: dict[str, Any] | None = None

    created_at: datetime
    updated_at: datetime


class MarketIndexListItemRead(BaseModel):
    rank: int
    market: str
    name: str
    close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    trade_date: date | None = None


class MarketIndexListRead(BaseModel):
    contract_version: str = "tw.market_index.directory.v1"
    status: str = "missing"
    freshness_status: str = "unknown"
    market: str
    source: str
    as_of: datetime | None = None
    latest_trade_date: date | None = None
    expected_trade_date: date | None = None
    transport_fresh: bool = False
    observation_current: bool = False
    count: int
    items: list[MarketIndexListItemRead]
    warnings: list[str] = Field(default_factory=list)


class MarketIndexContributionItemRead(BaseModel):
    rank: int
    stock_id: str
    stock_name: str | None = None
    close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    contribution_points: float | None = None
    market_value_change: float | None = None
    trade_value: int | None = None
    currency: str = "TWD"
    price_unit: str = "TWD"
    market_value_unit: str = "TWD"
    trade_value_unit: str = "TWD"
    contribution_unit: str = "index_points"


class MarketIndexContributionRead(BaseModel):
    index_id: str
    market: str
    source: str
    method: str
    method_version: str = "v1"
    is_official: bool = False
    currency: str = "TWD"
    price_unit: str = "TWD"
    market_value_unit: str = "TWD"
    trade_value_unit: str = "TWD"
    contribution_unit: str = "index_points"
    as_of: datetime
    trade_date: date | None = None
    index_close: float | None = None
    index_change: float | None = None
    total_market_value: float | None = None
    component_universe_count: int = 0
    covered_component_count: int = 0
    components_missing_issued_shares: int = 0
    issued_shares_evidence_source: str | None = None
    coverage_ratio: float | None = None
    estimated_total_contribution_points: float | None = None
    actual_index_change_points: float | None = None
    residual_points: float | None = None
    residual_pct: float | None = None
    reconciliation_status: str = "unavailable"
    confidence: str = "low"
    component_policy: str = "regular_four_digit_cash_equities_only"
    corporate_action_adjustment: str = "not_applied"
    status: str = "unavailable"
    availability_status: str = "unavailable"
    is_complete: bool = False
    decision_usable: bool = False
    current_for_requested_session: bool = False
    reason_codes: list[str] = Field(default_factory=list)
    quality: dict[str, Any] = Field(default_factory=dict)
    positive: list[MarketIndexContributionItemRead]
    negative: list[MarketIndexContributionItemRead]


class IntradayTrendPointRead(BaseModel):
    time: datetime
    price: float
    volume: int | None = None
    cumulative_volume: int | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    session: str | None = None
    bar_type: str | None = None
    source_event_type: str | None = None
    market_event: str | None = None
    finalized: bool | None = None
    finalization: str | None = None
    is_partial: bool | None = None
    display_eligible: bool | None = None
    indicator_eligible: bool | None = None
    price_semantics: str | None = None
    synthetic: bool = False
    session_phase: str | None = None
    gap_reason: str | None = None
    bar_close_time: datetime | None = None
    evidence_trade_date: date | None = None
    evidence_finalization: str | None = None
    evidence_event_time: datetime | None = None
    provider: str | None = None
    source: str | None = None
    session_close_price: float | None = None
    session_close_trade_date: date | None = None
    session_close_event_time: datetime | None = None
    session_close_provider: str | None = None
    session_close_source: str | None = None
    official_close_price: float | None = None
    official_close_trade_date: date | None = None
    official_close_event_time: datetime | None = None
    official_close_provider: str | None = None
    official_close_source: str | None = None
    closing_match_volume_shares: int | None = None
    closing_match_volume_lots: float | None = None
    closing_match_volume_semantics: str | None = None
    closing_match_volume_source_field: str | None = None
    session_cumulative_volume_shares: int | None = None
    session_cumulative_volume_lots: float | None = None
    session_cumulative_volume_trade_date: date | None = None
    session_cumulative_volume_event_time: datetime | None = None
    session_cumulative_volume_source_field: str | None = None
    volume_provider: str | None = None
    volume_source: str | None = None
    volume_event_time: datetime | None = None
    volume_scope: str | None = None
    volume_status: str | None = None
    trade_value_status: str | None = None


class IntradayTrendCapabilitiesRead(BaseModel):
    supports_volume: bool = True
    supports_vwap: bool = True
    supports_price_limit: bool = True
    supports_quote_depth: bool = True


class IntradayCurrentObservationRead(BaseModel):
    value: float | None = None
    observed_at: datetime | None = None
    confirmed_at: datetime | None = None
    price_semantics: str = "unavailable"
    provider: str | None = None
    freshness_status: str = "unknown"
    decision_usable: bool = False


class IntradayTrendRead(BaseModel):
    stock_id: str
    symbol: str | None = None
    source: str
    source_provenance: dict[str, Any] | None = None
    provider: str | None = None
    price_provider: str | None = None
    volume_provider: str | None = None
    source_components: list[dict[str, Any]] = Field(default_factory=list)
    interval: str | None = None
    source_interval: str | None = None
    effective_interval: str | None = None
    source_point_count: int | None = None
    projection_event_count: int = 0
    trade_date: date | None = None
    coverage_status: str | None = None
    is_partial: bool = False
    volume_unit: str | None = None
    volume_semantics: str | None = None
    warnings: list[str] = Field(default_factory=list)
    previous_close: float | None = None
    point_count: int
    trading_mode: str = "continuous"
    analysis_basis: str = "time_bars"
    batch_interval_minutes: int | None = None
    disposition_start_date: date | None = None
    disposition_end_date: date | None = None
    effective_match_count: int | None = None
    bar_contract_version: str | None = None
    bar_type_counts: dict[str, int] = Field(default_factory=dict)
    partial_bar_count: int = 0
    finalized_bar_count: int = 0
    indicator_eligible_count: int = 0
    post_close_summary_count: int = 0
    history_price_source: str | None = None
    latest_history_time: datetime | None = None
    latest_history_price: float | None = None
    latest_actual_trade_time: datetime | None = None
    latest_actual_trade_price: float | None = None
    current_price_source: str | None = None
    lag_seconds: float | None = None
    current_trade_available: bool = False
    current_trade_unavailable_reason: str | None = None
    current_price_applied_to_history: bool = False
    capabilities: IntradayTrendCapabilitiesRead = Field(
        default_factory=IntradayTrendCapabilitiesRead
    )
    current_observation: IntradayCurrentObservationRead | None = None
    observations: list[IntradayCurrentObservationRead] = Field(default_factory=list)
    resolution_version: str | None = None
    resolution_id: str | None = None
    acquisition_policy: str | None = None
    acquisition_status: str | None = None
    canonical_observation: dict[str, Any] | None = None
    decision_usable: bool = False
    resolution: dict[str, Any] | None = None
    bar_resolution: dict[str, Any] | None = None
    bar_candidate_rejections: list[dict[str, Any]] = Field(default_factory=list)
    bar_component_raw_result_ids: list[str] = Field(default_factory=list)
    bar_calculation_versions: list[str] = Field(default_factory=list)
    series_coverage: dict[str, Any] | None = None
    points: list[IntradayTrendPointRead]


class TaiwanStockQuoteDepthLevelRead(BaseModel):
    level: int
    price: float | None = None
    size_lots: int | None = None
    volume_lots: int | None = None
    order_count: int | None = None
    order_count_status: str = "not_provided"


class TaiwanStockQuoteDepthFreshnessRead(BaseModel):
    status: str
    is_live: bool
    is_stale: bool
    age_seconds: int | None = None
    fetch_age_seconds: int | None = None
    expected_trade_date: date | None = None
    message: str
    source_error: str | None = None
    source_error_detail: dict[str, Any] | None = None


class TaiwanRealtimeQuoteLeaseCreate(BaseModel):
    stock_id: str
    owner_kind: Literal["frontend_viewer", "acceptance_probe"] = "frontend_viewer"


class TaiwanRealtimeQuoteLeaseRead(BaseModel):
    materialization_job_id: int | None = None
    materialization_error_code: str | None = None
    lease_id: str | None = None
    stock_id: str
    provider: str
    owner_kind: Literal["frontend_viewer", "acceptance_probe"]
    status: str
    expires_in_seconds: int | None = None
    fallback_source: str
    message: str
    error: str | None = None


class TaiwanRealtimeQuoteLeaseSummaryRead(BaseModel):
    provider: str
    total_active_leases: int
    active_symbol_count: int
    leases_by_owner_kind: dict[str, int]
    leases_by_symbol: dict[str, int]
    bridge_process_running: bool
    idle_shutdown_pending: bool
    subscription_worker_count: int


class TaiwanRealtimeTradeRead(BaseModel):
    event_id: str
    sequence: int
    event_time: datetime | None = None
    received_at: datetime
    manager_ingested_at: datetime | None = None
    session_phase: str | None = None
    provider_delay_raw: Any | None = None
    provider_delay_unit: Literal["unknown"] = "unknown"
    price: float
    volume_lots: int
    total_volume_lots: int | None = None
    amount: float | None = None
    price_direction: str
    direction_semantics: str


class TaiwanRealtimeAuctionObservationRead(BaseModel):
    event_id: str
    sequence: int
    event_time: datetime | None = None
    received_at: datetime
    manager_ingested_at: datetime | None = None
    session_phase: str | None = None
    provider_delay_raw: Any | None = None
    provider_delay_unit: Literal["unknown"] = "unknown"
    indicative_match_price: float | None = None
    indicative_match_volume_lots: int | None = None
    best_bid_price: float | None = None
    best_ask_price: float | None = None
    top5_bid_volume_lots: int | None = None
    top5_ask_volume_lots: int | None = None
    top5_imbalance: float | None = None
    diff_bid_volume_lots: list[int | None] = Field(default_factory=list)
    diff_ask_volume_lots: list[int | None] = Field(default_factory=list)
    semantics: str


class TaiwanRealtimeMinuteKBarRead(BaseModel):
    event_id: str
    sequence: int
    event_time: datetime
    provider_event_time: datetime | None = None
    canonical_start_at: datetime | None = None
    timestamp_semantics: str | None = None
    received_at: datetime
    timeframe_minutes: int
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume_lots: int | None = None
    average_price: float | None = None
    total_amount: float | None = None
    total_amount_semantics: str | None = None


class TaiwanRealtimeDepthMetricsRead(BaseModel):
    event_time: datetime | None = None
    received_at: datetime
    best_bid_price: float | None = None
    best_ask_price: float | None = None
    spread: float | None = None
    spread_pct: float | None = None
    top5_bid_volume_lots: int | None = None
    top5_ask_volume_lots: int | None = None
    top5_imbalance: float | None = None
    top5_imbalance_formula: str | None = None
    diff_bid_volume_lots: list[int | None] = Field(default_factory=list)
    diff_ask_volume_lots: list[int | None] = Field(default_factory=list)
    simtrade: bool = False


class TaiwanRealtimeDepthLevelRead(BaseModel):
    level: int
    price: float | None = None
    price_state: str
    size_shares: float | None = None
    size_lots: float | None = None


class TaiwanRealtimeDepthRead(BaseModel):
    provider: str
    source: str
    capability: str
    state: str
    event_time: datetime | None = None
    received_at: datetime | None = None
    manager_ingested_at: datetime | None = None
    stream_sampled_at: datetime
    freshness_status: str
    is_stale: bool
    age_seconds: float | None = None
    bid_levels: list[TaiwanRealtimeDepthLevelRead] = Field(default_factory=list)
    ask_levels: list[TaiwanRealtimeDepthLevelRead] = Field(default_factory=list)


class TaiwanRealtimeLatencyRead(BaseModel):
    event_at: datetime | None = None
    bridge_received_at: datetime | None = None
    manager_ingested_at: datetime | None = None
    stream_sampled_at: datetime
    event_to_bridge_ms: float | None = None
    bridge_to_manager_ms: float | None = None
    manager_to_stream_ms: float | None = None
    event_to_stream_ms: float | None = None
    provider_delay_raw: Any | None = None
    provider_delay_unit: Literal["unknown"] = "unknown"
    provider_delay_semantics: Literal[
        "provider_reported_raw_value_unit_not_verified"
    ] = "provider_reported_raw_value_unit_not_verified"


class TaiwanRealtimeCallbackDiagnosticRead(BaseModel):
    sequence: int
    event_time: datetime | None = None
    received_at: datetime
    manager_ingested_at: datetime | None = None
    session_phase: str | None = None
    provider_trial_flag: bool = False
    actual_trade_evidence: bool = False
    cumulative_volume_lots: int | None = None
    previous_cumulative_volume_lots: int | None = None
    cumulative_relation: Literal[
        "baseline",
        "advanced",
        "unchanged",
        "decreased",
        "missing",
        "invalid",
        "cross_date_rejected",
    ]
    projection_action: Literal[
        "baseline_only",
        "trade_added",
        "auction_added",
        "same_cumulative_suppressed",
        "decreasing_cumulative_suppressed",
        "trade_signature_suppressed",
        "auction_signature_suppressed",
        "non_trade_suppressed",
        "cross_date_rejected",
    ]
    projection_event_id: str | None = None


class TaiwanRealtimeDiagnosticCountersRead(BaseModel):
    callback_count: int = Field(default=0, ge=0)
    baseline_only_count: int = Field(default=0, ge=0)
    cumulative_advanced_count: int = Field(default=0, ge=0)
    same_cumulative_count: int = Field(default=0, ge=0)
    decreasing_cumulative_count: int = Field(default=0, ge=0)
    missing_cumulative_count: int = Field(default=0, ge=0)
    invalid_cumulative_count: int = Field(default=0, ge=0)
    trade_addition_count: int = Field(default=0, ge=0)
    auction_addition_count: int = Field(default=0, ge=0)
    trade_signature_suppression_count: int = Field(default=0, ge=0)
    auction_signature_suppression_count: int = Field(default=0, ge=0)
    non_trade_suppression_count: int = Field(default=0, ge=0)
    trial_leak_count: int = Field(default=0, ge=0)
    cross_date_rejected_count: int = Field(default=0, ge=0)


class TaiwanRealtimeMarketStreamRead(BaseModel):
    projection_scope: Literal["presentation_only"]
    canonical_truth: Literal[False]
    decision_usable: Literal[False]
    research_usable: Literal[False]
    provider_specific: Literal[True]
    kind: str
    contract_version: str
    stock_id: str
    provider: str
    source: str
    status: str
    active_leases: int
    sequence: int
    generated_at: datetime
    event_time: datetime | None = None
    received_at: datetime | None = None
    session_phase: str | None = None
    selection_reason: str
    fallback_used: bool = False
    is_stale: bool
    capability_status: dict[str, str] = Field(default_factory=dict)
    limits: dict[str, int] = Field(default_factory=dict)
    recent_trades: list[TaiwanRealtimeTradeRead] = Field(default_factory=list)
    auction_observations: list[TaiwanRealtimeAuctionObservationRead] = Field(
        default_factory=list
    )
    minute_kbars: list[TaiwanRealtimeMinuteKBarRead] = Field(default_factory=list)
    depth_metrics: TaiwanRealtimeDepthMetricsRead | None = None
    depth: TaiwanRealtimeDepthRead | None = None
    latency: TaiwanRealtimeLatencyRead | None = None
    diagnostic_counters: TaiwanRealtimeDiagnosticCountersRead = Field(
        default_factory=TaiwanRealtimeDiagnosticCountersRead
    )
    diagnostic_events: list[TaiwanRealtimeCallbackDiagnosticRead] = Field(
        default_factory=list
    )
    warnings: list[str] = Field(default_factory=list)


TaiwanKgiDataResource = Literal[
    "market_snapshot",
    "today_trades",
    "minute_kbars",
    "price_volume",
]


class TaiwanKgiDataBackfillRequest(BaseModel):
    resources: list[TaiwanKgiDataResource] = Field(
        default_factory=lambda: [
            "market_snapshot",
            "today_trades",
            "minute_kbars",
            "price_volume",
        ],
        min_length=1,
        max_length=4,
    )
    trade_date: date | None = None
    timeframe_minutes: Literal[1, 3, 5, 15, 30, 60] = 1
    price_volume_days: int = Field(default=1, ge=1, le=5)
    limit: int = Field(default=200, ge=1, le=500)

    @model_validator(mode="after")
    def deduplicate_resources(self):
        self.resources = list(dict.fromkeys(self.resources))
        return self


class TaiwanKgiDataResourceRead(BaseModel):
    resource: TaiwanKgiDataResource
    status: str
    table: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    row_count: int = 0
    returned_count: int = 0
    truncated: bool = False
    columns: list[str] = Field(default_factory=list)
    records: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class TaiwanKgiDataBackfillRead(BaseModel):
    kind: str = "taiwan_kgi_data_backfill"
    contract_version: str = "tw-kgi-data-v1"
    stock_id: str
    provider: str = "kgi_superpy"
    status: str
    trade_date: date
    requested_at: datetime
    provider_request_count: int
    resources: list[TaiwanKgiDataResourceRead]
    warnings: list[str] = Field(default_factory=list)
    persistence: str = "none_raw_bounded_response"
    read_path_side_effects: bool = False


class TaiwanStockQuoteVolumeReconciliationRead(BaseModel):
    reference_dataset: str = "market_daily_price"
    reference_source: str | None = None
    reference_trade_date: date | None = None
    reference_volume_shares: int | None = None
    reference_volume_scope: str = "official_daily_aggregate"
    snapshot_trade_date: date | None = None
    snapshot_volume_shares: int | None = None
    snapshot_volume_scope: str = "regular_session_board_lot_cumulative"
    difference_shares: int | None = None
    difference_pct: float | None = None
    difference_semantics: str = "informational_cross_scope_difference"
    tolerance_pct: float | None = None
    status: str = "not_comparable"
    reason: str | None = None
    decision_usable: bool = False


class TaiwanQuoteProviderAttemptRead(BaseModel):
    provider: str
    status: str
    error: str | None = None


class TaiwanQuoteEvidenceAcquisitionScopeRead(BaseModel):
    contract_version: str
    requested_capabilities: list[str] = Field(default_factory=list)
    acquired_resources: list[str] = Field(default_factory=list)
    materialized_capabilities: list[str] = Field(default_factory=list)
    providers_attempted: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class TaiwanChangeReferenceRead(BaseModel):
    """Comparison basis, independent of the provider's raw previous_close."""

    price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    applies_to_trade_date: date | None = None
    trade_date: date | None = None
    type: Literal[
        "prior_regular_close", "exchange_reference_price",
        "provider_reference_price", "official_change_reference", "unavailable",
    ] = "unavailable"
    provider: str | None = None
    source: str | None = None
    authority: str | None = None
    source_field: str | None = None
    lineage: dict[str, Any] = Field(default_factory=dict)
    prior_close_lineage: dict[str, Any] = Field(default_factory=dict)
    status: Literal["current", "partial", "missing"] = "missing"
    reason_code: str = "TW_CHANGE_REFERENCE_MISSING"
    calculation_eligible: bool = False
    display_usable: bool = False
    research_usable: bool = False

    depth_usable: bool = False
    auction_usable: bool = False
    auction_change: float | None = Field(default=None, allow_inf_nan=False)
    auction_change_pct: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_reference(self) -> "TaiwanChangeReferenceRead":
        usable = (
            self.calculation_eligible or self.display_usable or self.research_usable
            or self.depth_usable or self.auction_usable
        )
        if usable and (self.price is None or self.applies_to_trade_date is None):
            raise ValueError("usable comparison reference requires price and target session")
        if self.status == "missing" and (self.price is not None or usable):
            raise ValueError("missing comparison reference cannot carry usable price")
        if self.status == "current" and self.trade_date is None:
            raise ValueError("current comparison reference requires an evidenced basis date")
        if self.research_usable and self.status != "current":
            raise ValueError("partial comparison reference is not research usable")
        if self.type == "prior_regular_close" and (
            self.trade_date is None or self.applies_to_trade_date is None
            or self.trade_date >= self.applies_to_trade_date
        ):
            raise ValueError("prior close must precede the target session")
        return self


class TaiwanAuctionHistoryRead(BaseModel):
    stock_id: str
    trade_date: date
    auction_type: str
    requested_as_of: datetime
    event_time: datetime | None = None
    capture_status: Literal["captured", "missing"]
    historical: Literal[True] = True
    provisional: Literal[True] = True
    price_semantics: Literal["indicative"] = "indicative"
    decision_usable: Literal[False] = False
    indicator_usable: Literal[False] = False
    execution_grade_usable: Literal[False] = False
    cache_only: Literal[True] = True
    observations: list[AuctionObservation] = Field(default_factory=list, max_length=8)
    limitations: list[str] = Field(default_factory=list)


class TaiwanPublishedSessionLimitsRead(BaseModel):
    trade_date: date
    lower: float
    upper: float
    source: str
    raw_receipt_id: str


class TaiwanStockQuoteDepthRead(BaseModel):
    session_price_limits: TaiwanPublishedSessionLimitsRead | None = None
    cumulative_trade_value: float | None = None
    cumulative_trade_value_evidence: dict[str, Any] | None = None
    change_reference: TaiwanChangeReferenceRead = Field(default_factory=TaiwanChangeReferenceRead)
    stock_id: str
    stock_name: str | None = None
    market: str | None = None
    provider: str
    source: str
    source_url: str | None = None
    source_chain: list[str] = Field(default_factory=list)
    primary_provider: str | None = None
    provider_attempts: list[TaiwanQuoteProviderAttemptRead] = Field(
        default_factory=list
    )
    provider_attempts_by_capability: dict[str, Any] = Field(default_factory=dict)
    primary_source_status: str | None = None
    primary_source_error: str | None = None
    fallback_reason: str | None = None
    exchange_channel: str | None = None
    session_phase: str
    presentation_trade_date: date | None = None
    presentation_session_state: str = "completed"
    presentation_session_transition_at: datetime | None = None
    market_calendar_phase: str = "unknown"
    instrument_phase: str = "unknown"
    observation_reason_code: str | None = None
    actual_trade_reason_code: str | None = None
    observation_semantics: str = "unavailable"
    market_status: str
    phase_label: str
    timezone: str | None = None
    session_start: str | None = None
    session_end: str | None = None
    holiday_name: str | None = None
    trade_date: date | None = None
    quote_time: datetime | None = None
    snapshot_time: datetime | None = None
    snapshot_time_basis: str | None = None
    provider_event_time: datetime | None = None
    fetched_at: datetime | None = None

    last_price: float | None = None
    previous_close: float | None = None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    headline_price: float | None = None
    headline_reference_price: float | None = None
    headline_change: float | None = None
    headline_change_pct: float | None = None
    headline_event_time: datetime | None = None
    headline_trade_date: date | None = None
    headline_basis: str = "unavailable"
    headline_finalization: str = "unknown"
    headline_authority: str = "unknown"
    headline_source: str | None = None
    headline_decision_usable: bool = False
    total_volume_lots: int | None = None
    cumulative_volume_lots: int | None = None
    cumulative_volume_shares: int | None = None
    last_trade_volume_lots: int | None = None
    last_trade_volume_shares: int | None = None
    lot_size: int = 1000
    volume_unit: str = "lots"
    canonical_volume_unit: str = "shares"
    provider_volume_unit: str = "lots"
    volume_semantics: str = "session_cumulative_provider_volume"
    volume_scope: str = "provider_reported_scope"
    volume_source: str = "twse_mis"
    volume_source_field: str = "v"
    volume_status: str = "unavailable"
    provider_volume_available: bool = False
    last_trade_volume_semantics: str = "provider_reported_last_match_volume"
    last_trade_volume_source_field: str = "tv"
    last_trade_volume_status: str = "not_provided"
    official_daily_volume_shares: int | None = None
    official_daily_volume_trade_date: date | None = None
    official_daily_volume_source: str | None = None
    official_daily_volume_scope: str = "official_daily_aggregate"
    volume_includes_odd_lot: bool | None = None
    volume_includes_after_hours: bool | None = None
    volume_includes_closing_auction: bool | None = None
    volume_reconciliation: TaiwanStockQuoteVolumeReconciliationRead = Field(
        default_factory=TaiwanStockQuoteVolumeReconciliationRead
    )
    volume_decision_usable: bool = False

    best_bid_price: float | None = None
    best_bid_size_lots: int | None = None
    best_ask_price: float | None = None
    best_ask_size_lots: int | None = None
    bid_total_size_lots: int | None = None
    ask_total_size_lots: int | None = None
    spread: float | None = None
    spread_pct: float | None = None

    bid_levels: list[TaiwanStockQuoteDepthLevelRead]
    ask_levels: list[TaiwanStockQuoteDepthLevelRead]
    bid_depth: list[TaiwanStockQuoteDepthLevelRead] = Field(default_factory=list)
    ask_depth: list[TaiwanStockQuoteDepthLevelRead] = Field(default_factory=list)
    bid_depth_status: str = "unavailable"
    ask_depth_status: str = "unavailable"
    depth_volume_unit: str = "lots"
    depth_order_count_status: str = "not_provided"
    top5_bid_volume_lots: int | None = None
    top5_ask_volume_lots: int | None = None
    top5_imbalance: float | None = None
    top5_imbalance_formula: str | None = None
    depth_available: bool
    depth_live_available: bool = False
    depth_snapshot_available: bool = False
    depth_snapshot_status: str = "unavailable"
    depth_snapshot_semantics: str = "unavailable"
    depth_snapshot_event_time: datetime | None = None
    depth_snapshot_trade_date: date | None = None
    depth_snapshot_provider: str | None = None
    depth_snapshot_source: str | None = None
    depth_snapshot_session: str | None = None
    depth_snapshot_decision_usable: bool = False
    ohlc_summary: dict[str, Any]
    quote_semantics: str
    delivery_status: str
    fallback_used: bool
    price_available: bool
    last_trade_available: bool
    last_trade_price: float | None = None
    last_trade_time: datetime | None = None
    last_trade_is_current_session: bool
    actual_trade_occurred: bool = False
    actual_trade_price_cached: bool = False
    actual_trade_price_source: str | None = None
    actual_trade_price_lineage: dict[str, Any] = Field(default_factory=dict)
    actual_trade_price_as_of: datetime | None = None
    last_trade_before_auction: bool = False
    auction_book_available: bool = False
    auction_book_status: str = "unavailable"
    auction_book_time: datetime | None = None
    auction_best_bid: float | None = None
    auction_best_ask: float | None = None
    auction_indicative_available: bool
    auction_indicative_status: str
    auction_indicative_source: str | None = None
    auction_phase: str | None = None
    auction_history: TaiwanAuctionHistoryRead | None = None
    auction_event_time: datetime | None = None
    indicative_match_available: bool
    indicative_match_price: float | None = None
    indicative_match_volume_lots: int | None = None
    indicative_match_price_source_field: str | None = None
    indicative_match_volume_source_field: str | None = None
    indicative_match_status_source_field: str | None = None
    indicative_unmatched_buy_volume_lots: int | None = None
    indicative_unmatched_sell_volume_lots: int | None = None
    indicative_match_status: str = "not_provided"
    indicative_price_available: bool
    indicative_price: float | None = None
    indicative_bid: float | None = None
    indicative_ask: float | None = None
    official_close_available: bool
    official_close_status: str
    official_close_price: float | None = None
    official_close_trade_date: date | None = None
    official_close_source: str | None = None
    official_close_raw: str | None = None
    official_close_display: str | None = None
    official_close_precision: int | None = None
    official_close_precision_semantics: str
    session_close_available: bool = False
    session_close_status: str = "unavailable"
    session_close_price: float | None = None
    session_close_trade_date: date | None = None
    session_close_event_time: datetime | None = None
    session_close_confirmed_at: datetime | None = None
    refresh_outcome: str = "not_attempted"
    freshness: TaiwanStockQuoteDepthFreshnessRead
    data_core_result_kinds: list[str] = Field(default_factory=list)
    data_core_components: dict[str, dict[str, Any]] = Field(default_factory=dict)
    acquisition_scope: TaiwanQuoteEvidenceAcquisitionScopeRead | None = None
    read_policy: str | None = None


class TaiwanQuoteContractReplaySnapshotRead(BaseModel):
    capture_slot: str
    status: str
    capture_transport_status: str = "failed"
    required_capabilities: list[str] = Field(default_factory=list)
    scheduled_at: datetime | None = None
    captured_at: datetime | None = None
    quote_time: datetime | None = None
    freshness_status: str | None = None
    semantic_status: str = "captured_partial"
    semantic_ready: bool = False
    semantic_acceptance: str = "captured_partial"
    semantic_reason: str | None = None
    refresh_outcome: str | None = None
    error: str | None = None
    quote: dict[str, Any] | None = None


class TaiwanQuoteContractReplayRead(BaseModel):
    kind: str
    stock_id: str
    trade_date: date | None = None
    timezone: str
    required_slots: list[str]
    required_count: int
    captured_count: int
    semantic_ready_count: int = 0
    coverage_ratio: float
    complete: bool
    missing_slots: list[str]
    snapshots: list[TaiwanQuoteContractReplaySnapshotRead]
    source: str
    replay_semantics: str
    read_path_side_effects: bool


class TaiwanIndexContractReplaySnapshotRead(BaseModel):
    capture_slot: str
    status: str
    scheduled_at: datetime | None = None
    captured_at: datetime | None = None
    session_phase: str | None = None
    selected_candidate: str | None = None
    selected_value: float | None = None
    selection_reason: str | None = None
    official_close_status: str | None = None
    resolution_version: str | None = None
    resolution_id: str | None = None
    error: str | None = None
    payload: dict[str, Any] | None = None


class TaiwanIndexContractReplayRead(BaseModel):
    kind: str
    index_id: str
    trade_date: date | None = None
    timezone: str
    required_slots: list[str]
    required_count: int
    captured_count: int
    coverage_ratio: float
    complete: bool
    missing_slots: list[str]
    snapshots: list[TaiwanIndexContractReplaySnapshotRead]
    source: str
    replay_semantics: str
    read_path_side_effects: bool


class MarketIntradayChartPointRead(BaseModel):
    time: datetime

    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None

    volume: int | None = None
    cumulative_volume: int | None = None
    volume_shares: int | None = None
    volume_lots: float | None = None
    canonical_volume_unit: str = "shares"
    provider_volume_unit: str = "unknown"
    volume_status: str = "not_provided"
    trade_value: int | None = None
    approx_trade_value: float | None = None
    trade_value_method: str | None = None
    trade_value_currency: str | None = None
    trade_value_authority: str | None = None
    trade_value_official: bool = False
    trade_value_asof: datetime | None = None
    trade_value_asof_basis: str | None = None
    trade_value_status: str = "not_provided"
    transaction_count: int | None = None
    bar_close_time: datetime | None = None
    elapsed_seconds: int | None = None
    is_partial: bool = False
    finalized: bool = False
    finalization: str | None = None
    bar_type: str | None = None
    source_event_type: str | None = None
    market_event: str | None = None
    display_eligible: bool | None = None
    indicator_eligible: bool | None = None
    price_semantics: str | None = None
    synthetic: bool = False
    session_phase: str | None = None
    gap_reason: str | None = None
    evidence_trade_date: date | None = None
    evidence_finalization: str | None = None
    evidence_event_time: datetime | None = None
    provider: str | None = None
    source: str | None = None
    session_close_price: float | None = None
    session_close_trade_date: date | None = None
    session_close_event_time: datetime | None = None
    session_close_provider: str | None = None
    session_close_source: str | None = None
    official_close_price: float | None = None
    official_close_trade_date: date | None = None
    official_close_event_time: datetime | None = None
    official_close_provider: str | None = None
    official_close_source: str | None = None
    closing_match_volume_shares: int | None = None
    closing_match_volume_lots: float | None = None
    closing_match_volume_semantics: str | None = None
    closing_match_volume_source_field: str | None = None
    session_cumulative_volume_shares: int | None = None
    session_cumulative_volume_lots: float | None = None
    session_cumulative_volume_trade_date: date | None = None
    session_cumulative_volume_event_time: datetime | None = None
    session_cumulative_volume_source_field: str | None = None
    volume_provider: str | None = None
    volume_source: str | None = None
    volume_event_time: datetime | None = None
    volume_scope: str | None = None
    raw_result_id: str | None = None
    source_interval: str | None = None
    calculation_version: str | None = None
    component_raw_result_ids: list[int] = Field(default_factory=list)


class MarketIntradayVolumeReconciliationRead(BaseModel):
    status: str = "unavailable"
    trade_date: date | None = None
    exchange_cumulative_shares: int | None = None
    bar_volume_sum_shares: int | None = None
    difference_shares: int | None = None
    difference_lots: float | None = None
    difference_pct: float | None = None
    exchange_event_time: datetime | None = None
    bar_latest_time: datetime | None = None
    time_skew_seconds: int | None = None
    reason: str | None = None


class MarketIntradayChartRead(BaseModel):
    window_trade_value: float | None = None
    trade_value_coverage: dict[str, Any] | None = None
    materialization_jobs: list[dict[str, Any]] = Field(default_factory=list)
    repair_scope: dict[str, Any] | None = None
    stock_id: str
    symbol: str | None = None
    interval: str
    requested_interval: str
    source_interval: str
    effective_interval: str
    interval_status: str
    range: str
    provider: str
    source: str
    from_time: datetime | None = None
    to_time: datetime | None = None
    point_count: int
    cached_count: int
    projection_event_count: int = 0
    refreshed_count: int
    cache_status: str | None = None
    cache_hit: bool = False
    cache_trade_date: date | None = None
    cache_latest_time: datetime | None = None
    fallback_used: bool = False
    trading_mode: str = "continuous"
    analysis_basis: str = "time_bars"
    batch_interval_minutes: int | None = None
    disposition_start_date: date | None = None
    disposition_end_date: date | None = None
    effective_match_count: int | None = None
    canonical_volume_unit: str = "shares"
    provider_volume_unit: str = "unknown"
    volume_conversion: str = "unknown"
    volume_semantics: str = "latest_trade_date_interval_bar_sum_fallback"
    volume_scope: str = "latest_trade_date_interval_bar_sum"
    bar_volume_sum_shares: int | None = None
    bar_volume_sum_lots: float | None = None
    bar_volume_trade_date: date | None = None
    bar_volume_latest_time: datetime | None = None
    bar_volume_scope: str = "latest_trade_date_interval_bar_sum"
    bar_volume_provider: str | None = None
    window_volume_sum_shares: int | None = None
    window_volume_sum_lots: float | None = None
    window_volume_scope: str = "query_window_interval_bar_sum"
    window_trade_date_count: int = 0
    closing_match_volume_shares: int | None = None
    closing_match_volume_lots: float | None = None
    closing_match_volume_source: str | None = None
    closing_match_volume_source_field: str | None = None
    closing_match_volume_event_time: datetime | None = None
    session_cumulative_volume_shares: int | None = None
    session_cumulative_volume_lots: int | None = None
    session_cumulative_volume_trade_date: date | None = None
    session_cumulative_volume_source: str | None = None
    session_cumulative_volume_source_field: str | None = None
    session_cumulative_volume_event_time: datetime | None = None
    session_cumulative_volume_status: str = "unavailable"
    cumulative_volume_shares: int | None = None
    cumulative_volume_lots: float | None = None
    cumulative_volume_trade_date: date | None = None
    cumulative_volume_source: str | None = None
    cumulative_volume_source_field: str | None = None
    cumulative_volume_event_time: datetime | None = None
    cumulative_volume_status: str = "unavailable"
    unallocated_volume_shares: int | None = None
    unallocated_volume_lots: float | None = None
    volume_reconciliation: MarketIntradayVolumeReconciliationRead = Field(
        default_factory=MarketIntradayVolumeReconciliationRead
    )
    cumulative_trade_value: int | None = None
    available_cumulative_trade_value: int | None = None
    estimated_cumulative_trade_value: int | None = None
    trade_value_unit: str = "TWD"
    trade_value_status: str = "not_provided"
    official_vwap: float | None = None
    approx_vwap: float | None = None
    vwap_method: str = "unavailable"
    vwap_confidence: str = "unavailable"
    vwap_volume_scope: str = "latest_trade_date_interval_bars"
    partial_bar_count: int = 0
    indicator_eligible_point_count: int = 0
    partial_bar_policy: str = "exclude_partial_bars_from_indicators"
    read_policy: str = "cache_only"
    acquisition_status: str | None = None
    resolved_health: dict[str, Any] | None = None
    candidate_rejections: list[dict[str, Any]] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    component_raw_result_ids: list[str] = Field(default_factory=list)
    calculation_versions: list[str] = Field(default_factory=list)
    series_coverage: dict[str, Any] | None = None
    points: list[MarketIntradayChartPointRead]


class TaiwanFuturesProductRead(BaseModel):
    symbol: str
    product_code: str
    product_name: str
    official_code: str
    taifex_cid: str
    multiplier: int
    tick_size: float
    underlying_index_id: str
    regular_session: str
    after_hours_session: str


class TaiwanFuturesMarketStatusRead(BaseModel):
    status: str
    is_open: bool
    phase: str
    reason: str
    timezone: str
    checked_at: datetime
    holiday_name: str | None = None
    regular_session: str
    after_hours_session: str
    current_session: str | None = None
    current_session_start_at: datetime | None = None
    current_session_end_at: datetime | None = None
    last_session: str | None = None
    last_session_start_at: datetime | None = None
    last_session_end_at: datetime | None = None
    next_session: str | None = None
    next_session_start_at: datetime | None = None
    next_session_end_at: datetime | None = None


class TaiwanFuturesQuoteFreshnessRead(BaseModel):
    status: str
    is_live: bool
    is_stale: bool
    is_session_mismatch: bool
    expected_session: str
    age_seconds: int | None = None
    message: str
    source_error: str | None = None
    last_session_quote_lag_seconds: int | None = None
    market_status: TaiwanFuturesMarketStatusRead


class TaiwanFuturesVolumeRead(BaseModel):
    instrument_type: Literal["futures"] = "futures"
    volume_unit: Literal["contracts"] | None = None
    volume_semantics: Literal["interval_contracts", "session_cumulative_contracts", "trading_day_contracts"] | None = None
    volume_contract_version: str | None = None


class TaiwanFuturesQuoteRead(TaiwanFuturesVolumeRead):
    id: int
    provider: str
    market: str
    symbol: str
    product_code: str
    product_name: str
    contract_symbol: str
    contract_month: str | None = None
    session: str
    trade_date: date | None = None
    quote_time: datetime

    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    last_price: float | None = None
    reference_price: float | None = None
    settlement_price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    amplitude_pct: float | None = None

    total_volume: int | None = None
    open_interest: int | None = None
    bid_price: float | None = None
    bid_size: int | None = None
    ask_price: float | None = None
    ask_size: int | None = None

    source: str
    source_url: str | None = None
    fetched_at: datetime
    freshness: TaiwanFuturesQuoteFreshnessRead
    created_at: datetime
    updated_at: datetime


class TaiwanFuturesIntradayBarRead(TaiwanFuturesVolumeRead):
    id: int
    provider: str
    market: str
    symbol: str
    product_code: str
    product_name: str
    contract_symbol: str
    contract_month: str | None = None
    session: str
    interval: str
    bar_time: datetime

    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    close_price: float | None = None
    total_volume: int | None = None
    open_interest: int | None = None

    source: str
    source_url: str | None = None
    created_at: datetime
    updated_at: datetime


class TaiwanFuturesDailyBarRead(TaiwanFuturesVolumeRead):
    id: int
    provider: str
    market: str
    symbol: str
    product_code: str
    product_name: str
    contract_symbol: str
    contract_month: str
    trade_date: date

    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    close_price: float | None = None
    settlement_price: float | None = None
    change: float | None = None
    change_pct: float | None = None

    after_hours_volume: int | None = None
    regular_volume: int | None = None
    total_volume: int | None = None
    open_interest: int | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    historical_high_price: float | None = None
    historical_low_price: float | None = None

    source: str
    source_url: str | None = None
    fetched_at: datetime
    created_at: datetime
    updated_at: datetime


class TaiwanFuturesDailyRefreshRead(BaseModel):
    status: str
    postcondition_met: bool
    coverage: dict[str, Any]
    failures: list[dict[str, str]] = Field(default_factory=list)
    symbol: str
    requested_end_date: date
    effective_end_date: date
    latest_released_trade_date: date
    release_time: str
    skipped_unreleased_end_date: bool = False
    refreshed_row_count: int = 0
    warning: str | None = None
    rows: list[TaiwanFuturesDailyBarRead] = Field(default_factory=list)


class TaiwanOptionChainDailyRead(BaseModel):
    id: int
    provider: str
    trade_date: date
    product_code: str
    contract_month: str
    expiry_date: date | None = None
    strike_price: float
    option_type: str
    session: str
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    close_price: float | None = None
    settlement_price: float | None = None
    volume: int | None = None
    open_interest: int | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    historical_high_price: float | None = None
    historical_low_price: float | None = None
    official_delta: float | None = None
    implied_volatility_pct: float | None = None
    gamma: float | None = None
    vega_per_vol_pct: float | None = None
    theta_per_day: float | None = None
    spot_reference: float | None = None
    pricing_source: str | None = None
    calculation_model: str | None = None
    calculation_status: str
    risk_free_rate: float | None = None
    dividend_yield: float | None = None
    source: str
    source_url: str | None = None
    delta_source_url: str | None = None
    fetched_at: datetime
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class TaiwanDerivativesLargeTraderDailyRead(BaseModel):
    id: int
    provider: str
    trade_date: date
    instrument_type: str
    contract_code: str
    contract_name: str | None = None
    option_type: str
    settlement_bucket: str
    trader_type: str
    top5_buy: int | None = None
    top5_sell: int | None = None
    top10_buy: int | None = None
    top10_sell: int | None = None
    market_open_interest: int | None = None
    top5_buy_concentration_pct: float | None = None
    top5_sell_concentration_pct: float | None = None
    top10_buy_concentration_pct: float | None = None
    top10_sell_concentration_pct: float | None = None
    source: str
    source_url: str | None = None
    fetched_at: datetime
    created_at: datetime
    updated_at: datetime


class TaiwanFuturesTermStructureDailyRead(BaseModel):
    id: int
    provider: str
    trade_date: date
    symbol: str
    product_code: str
    contract_month: str
    expiry_date: date | None = None
    last_price: float | None = None
    settlement_price: float | None = None
    open_interest: int | None = None
    spot_close: float | None = None
    basis_points: float | None = None
    basis_pct: float | None = None
    annualized_basis_pct: float | None = None
    calculation_status: str
    source: str
    source_url: str | None = None
    fetched_at: datetime
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class TaiwanDerivativesRefreshRead(BaseModel):
    status: str
    as_of: date | None = None
    expected_trade_date: date
    is_stale: bool
    dataset_trade_dates: dict[str, date | None] = Field(default_factory=dict)
    stale_datasets: list[str] = Field(default_factory=list)
    unverified_date_datasets: list[str] = Field(default_factory=list)
    rejected_datasets: list[str] = Field(default_factory=list)
    file_receipts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    provider: str
    provider_request_count: int
    successful_request_count: int
    failed_request_count: int
    counts: dict[str, int]
    calculation: dict[str, Any]
    errors: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class TechnicalReportRowRead(BaseModel):
    key: str
    label: str
    description: str
    value: Any = None
    display_value: str
    direction: float | None = None
    tone: str = "neutral"
    basis: str
    source: str


class TechnicalReportBadgeRead(BaseModel):
    label: str
    tone: str


class TechnicalReportRead(BaseModel):
    kind: str
    stock_id: str
    timeframe: str
    phase: str
    confidence: str
    generated_at: datetime
    title: str
    summary: str
    score: int | None
    status: str | None = None
    decision_usable: bool | None = None
    value: float | None = None
    value_label: str
    rows: list[TechnicalReportRowRead]
    badges: list[TechnicalReportBadgeRead] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, str]] = Field(default_factory=list)


class OvernightImpactSymbolMoveRead(BaseModel):
    symbol: str
    change_pct: float | None = None


class OvernightImpactFactorRead(BaseModel):
    key: str
    symbol: str
    label: str
    role: str
    trade_date: date | None = None
    close: float | None = None
    previous_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    score_change_pct: float | None = None
    weight: float
    normalized_weight: float | None = None
    weighted_contribution: float | None = None
    tone: str = "neutral"
    source: str
    provider: str | None = None


class OvernightImpactBasketRead(BaseModel):
    group_id: int
    group_name: str
    role: str
    trade_date: date | None = None
    symbol_count: int
    valid_count: int
    missing_count: int = 0
    average_change_pct: float | None = None
    score_change_pct: float | None = None
    weight: float
    normalized_weight: float | None = None
    weighted_contribution: float | None = None
    tone: str = "neutral"
    top_symbols: list[OvernightImpactSymbolMoveRead] = Field(default_factory=list)
    bottom_symbols: list[OvernightImpactSymbolMoveRead] = Field(default_factory=list)
    source: str


class OvernightImpactMappingRead(BaseModel):
    stock_id: str
    stock_name: str | None = None
    market: str | None = None
    industry: str | None = None
    category: str | None = None
    profiles: list[str] = Field(default_factory=list)
    reason: str


class AdrParityMappingRead(BaseModel):
    stock_id: str
    stock_name: str
    adr_symbol: str
    adr_name: str
    adr_exchange: str
    local_shares_per_adr: int
    source_label: str
    source_url: str
    verified_on: date


class AdrParityMappingResolutionRead(BaseModel):
    selected_source: str
    registry_status: str
    shadow_status: str
    shadow_differences: list[str] = Field(default_factory=list)
    relation_id: int | None = None
    relation_version: int | None = None
    relation_valid_from: date | None = None
    relation_valid_to: date | None = None
    relation_verified_at: datetime | None = None
    evidence_ids: list[int] = Field(default_factory=list)
    registry_schema_version: str | None = None
    warnings: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class AdrParityRead(BaseModel):
    kind: str
    status: str
    is_current: bool
    stock_id: str
    stock_name: str | None = None
    mapping: AdrParityMappingRead
    mapping_resolution: AdrParityMappingResolutionRead | None = None
    formula: str
    adr_close_usd: float | None = None
    adr_trade_date: date | None = None
    adr_provider: str | None = None
    expected_adr_trade_date: date | None = None
    usd_twd: float | None = None
    fx_source_symbol: str | None = None
    fx_provider: str | None = None
    fx_as_of: datetime | None = None
    fx_age_seconds: int | None = None
    fx_freshness: dict[str, Any] | None = None
    tw_reference_price_twd: float | None = None
    tw_reference_trade_date: date | None = None
    tw_reference_semantics: str
    target_tw_trade_date: date | None = None
    implied_tw_price_twd: float | None = None
    implied_gap_pct: float | None = None
    parity_adr_price_usd: float | None = None
    tw_comparison_price_twd: float | None = None
    tw_comparison_trade_date: date | None = None
    tw_comparison_as_of: datetime | None = None
    tw_comparison_source: str | None = None
    tw_comparison_semantics: str
    tw_session_phase: str | None = None
    comparison_mode: str
    remaining_gap_pct: float | None = None
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, str]] = Field(default_factory=list)
    freshness: dict[str, Any] = Field(default_factory=dict)


class FxTrendRead(BaseModel):
    status: str
    source_symbol: str | None = None
    provider: str | None = None
    usd_twd: float | None = None
    data_date: date | None = None
    as_of: datetime | None = None
    age_seconds: int | None = None
    freshness: dict[str, Any] = Field(default_factory=dict)
    history_points: int = 0
    observed_history_points: int = 0
    excluded_provisional_points: int = 0
    usd_twd_change_1d_pct: float | None = None
    usd_twd_change_5d_pct: float | None = None
    usd_twd_change_20d_pct: float | None = None
    twd_change_1d_pct: float | None = None
    twd_change_5d_pct: float | None = None
    twd_change_20d_pct: float | None = None
    regime: str


class ForeignFlowWindowRead(BaseModel):
    days: int
    available_days: int
    net_value_twd: int | None = None
    turnover_twd: int | None = None
    turnover_ratio_pct: float | None = None
    net_shares: int | None = None


class ForeignFlowRead(BaseModel):
    scope: str
    status: str
    state: str
    state_basis_days: int | None = None
    trade_date: date | None = None
    expected_trade_date: date
    windows: list[ForeignFlowWindowRead] = Field(default_factory=list)


class FxFlowContextRead(BaseModel):
    kind: str
    status: str
    is_current: bool
    stock_id: str
    signal: str
    signal_horizon_days: int
    causality: str
    fx: FxTrendRead
    market_foreign: ForeignFlowRead
    stock_foreign: ForeignFlowRead
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, str]] = Field(default_factory=list)
    freshness: dict[str, Any] = Field(default_factory=dict)


class OvernightImpactRead(BaseModel):
    kind: str
    stock_id: str
    stock_name: str | None = None
    as_of: date | None = None
    generated_at: datetime
    stance: str
    title: str
    summary: str
    score: int | None
    weighted_change_pct: float | None = None
    confidence: str
    tw_mapping: OvernightImpactMappingRead
    adr_parity: AdrParityRead | None = None
    cross_market_context: dict[str, Any] | None = None
    context_status: str | None = None
    decision_usable: bool | None = None
    signals: list[dict[str, Any]] = Field(default_factory=list)
    bucket_scores: dict[str, float | None] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    methodology_version: str | None = None
    relation_snapshot_version: str | None = None
    snapshot_id: str | None = None
    limitations: list[str] = Field(default_factory=list)
    source: str | None = None
    fx_flow_context: FxFlowContextRead | None = None
    refresh_decision: dict[str, Any] = Field(default_factory=dict)
    refresh_plan: dict[str, Any] = Field(default_factory=dict)
    factors: list[OvernightImpactFactorRead] = Field(default_factory=list)
    baskets: list[OvernightImpactBasketRead] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, str]] = Field(default_factory=list)
    freshness: dict[str, Any] = Field(default_factory=dict)
    evidence_passport: dict[str, Any] = Field(default_factory=dict)


class SqueezePointRead(BaseModel):
    state: Literal["on", "off", "neutral"] | None = None
    on: bool | None = None
    off: bool | None = None
    released: bool | None = None
    momentum: float | None = None
    direction: Literal["positive", "negative", "neutral"] | None = None
    momentum_change: float | None = None
    bb_upper: float | None = None
    bb_lower: float | None = None
    kc_upper: float | None = None
    kc_lower: float | None = None


class DailyIndicatorPointRead(BaseModel):
    time: date

    algorithm_version: str | None = None
    price_basis: str | None = None
    calculation_role: str | None = None
    parameter_contract: dict[str, Any] = Field(default_factory=dict)

    close: float | None = None
    volume: int | None = None

    change: float | None = None
    change_pct: float | None = None

    ma: dict[str, float | None]
    volume_ma: dict[str, float | None]
    ema: dict[str, float | None] = Field(default_factory=dict)
    macd: dict[str, float | None] = Field(default_factory=dict)
    rsi: dict[str, float | None] = Field(default_factory=dict)
    atr: dict[str, float | None] = Field(default_factory=dict)
    adx: dict[str, float | None] = Field(default_factory=dict)
    roc: dict[str, float | None] = Field(default_factory=dict)
    mfi: dict[str, float | None] = Field(default_factory=dict)
    cmf: dict[str, float | None] = Field(default_factory=dict)
    cci: dict[str, float | None] = Field(default_factory=dict)
    keltner: dict[str, float | None] = Field(default_factory=dict)
    supertrend: dict[str, float | None] = Field(default_factory=dict)
    williams_r: dict[str, float | None] = Field(default_factory=dict)
    squeeze: SqueezePointRead | None = None
    donchian: dict[str, float | None] = Field(default_factory=dict)
    bollinger: dict[str, float | None] = Field(default_factory=dict)
    kd: dict[str, float | None] = Field(default_factory=dict)
    pvo: dict[str, float | None] = Field(default_factory=dict)
    support_resistance: dict[str, float | None] = Field(default_factory=dict)


class InstitutionalTradeDailyRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    trade_date: date
    stock_id: str
    stock_name: str | None = None
    foreign_investor_buy: int | None = None
    foreign_investor_sell: int | None = None
    foreign_investor_net: int | None = None
    foreign_dealer_buy: int | None = None
    foreign_dealer_sell: int | None = None
    foreign_dealer_net: int | None = None
    investment_trust_buy: int | None = None
    investment_trust_sell: int | None = None
    investment_trust_net: int | None = None
    dealer_self_buy: int | None = None
    dealer_self_sell: int | None = None
    dealer_self_net: int | None = None
    dealer_hedge_buy: int | None = None
    dealer_hedge_sell: int | None = None
    dealer_hedge_net: int | None = None
    dealer_buy: int | None = None
    dealer_sell: int | None = None
    dealer_net: int | None = None
    total_institutional_net: int | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class InstitutionalHoldingRatioPointRead(BaseModel):
    trade_date: date
    foreign_investor_ratio: float | None = None
    investment_trust_ratio: float | None = None
    dealer_ratio: float | None = None


class InstitutionalHoldingRatioRead(BaseModel):
    stock_id: str
    stock_name: str | None = None
    trade_date: date | None = None
    foreign_investor_ratio: float | None = None
    investment_trust_ratio: float | None = None
    dealer_ratio: float | None = None
    source_name: str
    source_url: str
    fetched_at: datetime
    history: list[InstitutionalHoldingRatioPointRead] = Field(default_factory=list)
    classification: Literal["compatibility_cache"] = "compatibility_cache"
    lineage_status: Literal["raw_receipt_not_persisted"] = (
        "raw_receipt_not_persisted"
    )
    canonical_truth: Literal[False] = False
    decision_usable: Literal[False] = False
    raw_receipt_id: None = None
    limitations: list[str] = Field(
        default_factory=lambda: [
            "NSTOCK_HOLDING_RATIO_COMPATIBILITY_CACHE",
            "RAW_RECEIPT_NOT_PERSISTED",
        ]
    )


class MarginTradingDailyRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    trade_date: date
    stock_id: str
    stock_name: str | None = None
    margin_buy: int | None = None
    margin_sell: int | None = None
    margin_cash_repayment: int | None = None
    margin_previous_balance: int | None = None
    margin_today_balance: int | None = None
    margin_next_limit: int | None = None
    short_covering: int | None = None
    short_sale: int | None = None
    short_stock_repayment: int | None = None
    short_previous_balance: int | None = None
    short_today_balance: int | None = None
    short_next_limit: int | None = None
    offset: int | None = None
    note: str | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class StockChipCoverageRead(BaseModel):
    stock_id: str
    shareholding_latest_date: date | None = None
    shareholding_week_count: int = 0
    shareholding_row_count: int = 0
    margin_latest_trade_date: date | None = None
    margin_row_count: int = 0
    has_shareholding: bool = False
    has_margin: bool = False


class BrokerBranchTradeDailyRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    trade_date: date
    stock_id: str
    stock_name: str | None = None
    branch_code: str
    branch_name: str
    buy_lots: int | None = None
    sell_lots: int | None = None
    net_lots: int | None = None
    buy_avg_price: float | None = None
    sell_avg_price: float | None = None
    buy_rank: int | None = None
    sell_rank: int | None = None
    source_label: str | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class BrokerBranchTradeDailySummaryRead(BaseModel):
    stock_id: str
    stock_name: str | None = None
    trade_date: date | None = None
    source_name: str | None = None
    source_url: str
    source_label: str | None = None
    is_latest: bool = False
    requested_days: int = 1
    available_days: int = 0
    trade_dates: list[date] = Field(default_factory=list)
    is_partial: bool = False
    row_count: int = 0
    buy_top: list[BrokerBranchTradeDailyRead] = Field(default_factory=list)
    sell_top: list[BrokerBranchTradeDailyRead] = Field(default_factory=list)


class ShareholdingDistributionWeeklyRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    data_date: date
    stock_id: str
    stock_name: str | None = None
    holding_level: str
    holding_level_order: int | None = None
    holder_count: int | None = None
    share_count: int | None = None
    share_ratio: float | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class MonthlyRevenueRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    report_date: date | None = None
    period: date
    stock_id: str
    stock_name: str | None = None
    market: str | None = None
    industry: str | None = None
    monthly_revenue: int | None = None
    previous_month_revenue: int | None = None
    previous_year_month_revenue: int | None = None
    month_over_month_pct: float | None = None
    year_over_year_pct: float | None = None
    cumulative_revenue: int | None = None
    previous_year_cumulative_revenue: int | None = None
    cumulative_year_over_year_pct: float | None = None
    note: str | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class FinancialMetricQuarterlyRead(BaseModel):
    id: int
    source_id: int
    raw_result_id: int
    report_date: date | None = None
    released_at: date | None = None
    filed_at: date | None = None
    fiscal_year: int
    quarter: int
    period: str
    stock_id: str
    stock_name: str | None = None
    market: str | None = None
    revenue: float | None = None
    gross_profit: float | None = None
    operating_income: float | None = None
    net_income: float | None = None
    net_income_attributable_parent: float | None = None
    eps: float | None = None
    total_assets: float | None = None
    total_equity: float | None = None
    parent_equity: float | None = None
    book_value_per_share: float | None = None
    roe: float | None = None
    roa: float | None = None
    period_scope: str | None = None
    months_covered: int | None = None
    flow_semantics: str | None = None
    eps_semantics: str | None = None
    raw_eps: float | None = None
    single_quarter_eps: float | None = None
    adjusted_eps_ytd: float | None = None
    ttm_eps: float | None = None
    source_restated_status: str | None = None
    share_basis_status: str | None = None
    date_semantics_status: str | None = None
    normalization_status: str | None = None
    valuation_status: str | None = None
    decision_usable: bool | None = None
    normalization_warnings: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def add_source_reported_semantics(self) -> "FinancialMetricQuarterlyRead":
        semantics = source_reported_financial_semantics(self)
        for key, value in semantics.items():
            current = getattr(self, key)
            if current is None or (key == "normalization_warnings" and not current):
                setattr(self, key, value)
        return self


class TaiwanFinancialQualityRead(BaseModel):
    freshness: str
    continuity: str
    semantic_validity: str
    decision_usable: bool
    issues: list[str] = Field(default_factory=list)
    revenue_continuity: dict[str, Any] = Field(default_factory=dict)


class TaiwanFinancialContractRead(BaseModel):
    contract_version: str
    target: dict[str, Any]
    as_of: str
    mode: str
    as_reported: dict[str, Any]
    normalized: dict[str, Any]
    derived: dict[str, Any]
    valuation: dict[str, Any]
    basis_assessment: dict[str, Any] | None = None
    quality: TaiwanFinancialQualityRead
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
