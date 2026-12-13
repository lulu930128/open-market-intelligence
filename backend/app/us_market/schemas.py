from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from app.us_market.session_summary import USSessionSummaryRead
from app.us_market.market_truth_contracts import USRegularSessionCoverage
from app.us_market.corporate_event_schemas import USCorporateActionCoverageRead
from app.watchlists.schemas import WatchlistGroupRadarRead, WatchlistRadarItemRead


class USStockMasterRead(BaseModel):
    id: int

    symbol: str
    security_name: str | None = None
    exchange: str | None = None
    asset_type: str
    listing_source: str

    market_category: str | None = None
    financial_status: str | None = None
    cqs_symbol: str | None = None
    nasdaq_symbol: str | None = None

    cik: str | None = None
    sec_company_name: str | None = None

    is_etf: bool | None = None
    is_test_issue: bool
    round_lot_size: int | None = None

    is_active: bool
    first_seen_at: datetime
    last_seen_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USSymbolSyncResultRead(BaseModel):
    status: str
    as_of: str | None = None
    scanned_count: int
    created_count: int
    updated_count: int
    deactivated_count: int = 0
    missing_count: int = 0
    message: str


class USDailyPriceRead(BaseModel):
    id: int

    provider: str
    symbol: str
    trade_date: date
    currency: str

    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    close_price: float | None = None
    adjusted_close: float | None = None

    trade_volume: int | None = None
    dividend_amount: float | None = None
    split_coefficient: float | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USDailyPriceRefreshResultRead(BaseModel):
    status: str
    provider: str
    symbol: str
    fetched_count: int
    eligible_count: int = 0
    skipped_count: int = 0
    inserted_count: int
    updated_count: int
    unchanged_count: int = 0
    expected_trade_date: date | None = None
    latest_eligible_trade_date: date | None = None
    selected_event_at: datetime | None = None
    selected_source: str | None = None
    fallback_used: bool = False
    selection_reason: str | None = None
    external_call_count: int = 0
    providers_attempted: list[str] = Field(default_factory=list)
    resource_attempts: list[dict[str, str]] = Field(default_factory=list)
    persistence_committed: bool = False
    postcondition_satisfied: bool = False
    raw_result_ids: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    message: str


class USDailyPriceQualityRepairResultRead(BaseModel):
    status: str
    dry_run: bool
    symbol: str | None = None
    provider: str
    limit: int
    total_dirty_count: int
    candidate_count: int
    remaining_dirty_count: int
    affected_symbol_count: int
    deleted_count: int
    refreshed_symbol_count: int = 0
    refresh_error_count: int = 0
    affected_symbols: list[str] = Field(default_factory=list)
    sample_rows: list[dict] = Field(default_factory=list)
    refresh_results: list[dict] = Field(default_factory=list)
    errors: list[dict] = Field(default_factory=list)
    message: str


class USOhlcPointRead(BaseModel):
    time: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: int | None = None


class USProvisionalDailyOverlayRead(BaseModel):
    contract_version: Literal["omi.us.provisional_daily.v1"] = "omi.us.provisional_daily.v1"
    trade_date: date
    point: USOhlcPointRead
    display_timeframe: Literal["daily", "weekly", "monthly"] = "daily"
    display_point: USOhlcPointRead | None = None
    display_missing_trade_dates: list[date] = Field(default_factory=list)
    finalization: Literal["provisional"] = "provisional"
    authority: Literal["derived"] = "derived"
    release_status: Literal["pending_release", "unavailable"]
    market_session: str
    freshness: str
    coverage: USRegularSessionCoverage
    source_interval: Literal["1m"] = "1m"
    event_at: datetime
    selected_provider: str | None
    selected_source: str | None
    decision_usable: Literal[False] = False
    limitations: list[str]


class USOhlcChartRead(BaseModel):
    symbol: str
    timeframe: str
    bars: int
    lookback_days: int
    from_date: date
    to_date: date
    point_count: int
    points: list[USOhlcPointRead]
    volume_unit: str | None = None
    volume_semantics: str | None = None
    volume_status: str = "not_provided"
    backfill: dict | None = None
    intraday_overlay: USProvisionalDailyOverlayRead | None = None
    latest_data_date: date | None = None
    latest_trade_date: date | None = None
    latest_finalized_data_date: date | None = None
    expected_data_date: date | None = None
    expected_trade_date: date | None = None
    freshness_status: str = "missing"
    coverage_status: str = "missing"
    request_coverage_status: str = "missing"
    continuity_status: str = "missing"
    history_status: str = "missing"
    history_boundary: dict | None = None
    history_fetch_scope: str = "unknown"
    first_data_date: date | None = None
    continuity_start_date: date | None = None
    contiguous_through_date: date | None = None
    latest_expected_date_present: bool = False
    missing_trade_date_count: int = 0
    missing_trade_dates: list[date] = Field(default_factory=list)
    missing_trade_dates_truncated: bool = False
    requested_bar_count: int = 0
    available_bar_count: int = 0
    expected_previous_close_trade_date: date | None = None
    previous_close: float | None = None
    previous_close_trade_date: date | None = None
    previous_close_provider: str | None = None
    previous_close_fetched_at: datetime | None = None
    previous_close_status: str = "missing"
    is_current: bool = False
    refresh_recommended: bool = True
    coverage_refresh_recommended: bool = True
    selected_provider: str | None = None
    selected_source: str | None = None
    selected_event_at: datetime | None = None
    fallback_used: bool = False
    selection_reason: str | None = None
    facts_usable: bool = False
    decision_usable: bool = False
    usability_status: str = "unusable"
    limitations: list[str] = Field(default_factory=list)


class USIntradayTrendPointRead(BaseModel):
    time: str
    contributing_sources: list[str] | None = None
    provider: str | None = None
    source: str | None = None
    observation_id: str | None = None
    session: str = "regular"
    price: float
    volume: int | None = None
    volume_status: str | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    finalized: bool | None = None
    is_partial: bool | None = None
    ema_fast: float | None = None
    ema_slow: float | None = None
    rsi_value: float | None = None
    macd_value: float | None = None
    macd_signal_value: float | None = None
    macd_histogram_value: float | None = None
    vwap_value: float | None = None
    twap_value: float | None = None
    technical_algorithm_version: str | None = None
    price_basis: str | None = None
    calculation_role: str | None = None
    bar_status: str | None = None
    decision_usable: bool = False
    volume_based_decision_usable: bool = False


class USIntradaySourceStatusRead(BaseModel):
    contributing_sources: list[str] = Field(default_factory=list)
    facts_usable: bool | None = None
    research_usable: bool | None = None
    requested_trade_date: str | None = None
    is_historical: bool = False
    is_partial: bool | None = None
    is_live: bool = False
    session_coverage: dict | None = None
    provider: str = "unresolved"
    source: str | None = None
    status: str = "unavailable"
    resolved_status: str | None = None
    freshness_status: str = "missing"
    market_phase: str | None = None
    is_live_window: bool = False
    as_of: str | None = None
    lag_seconds: float | None = None
    provider_snapshot_as_of: str | None = None
    provider_snapshot_lag_seconds: float | None = None
    provider_snapshot_freshness: str = "unknown"
    trade_state: str = "unknown"
    trade_recency: str = "unknown"
    expected_trade_date: str | None = None
    event_trade_date: str | None = None
    current_session_expected: bool = False
    current_session_satisfied: bool = False
    is_fallback: bool = False
    has_usable_data: bool = False
    decision_usable: bool = False
    selection_reason: str | None = None
    limitations: list[str] = Field(default_factory=list)
    message: str | None = None


class USCapabilityExpectationRead(BaseModel):
    contract_version: str = "omi.us.capability_expectation.v1"
    capability_id: str
    market_phase: str
    expectation: str
    expected_now: bool
    required_now: bool
    expected_session_scope: str
    requested_session_scope: str
    applicability: str
    support_status: str
    live_support_status: str
    availability: str
    evidence_freshness: str
    provider_snapshot_freshness: str
    trade_state: str
    trade_recency: str
    requirement_satisfied: bool | None = None
    outcome: str
    reason_code: str


class USResolvedQuoteValueRead(BaseModel):
    market: str
    symbol: str
    venue: str | None = None
    instrument_type: str
    trade_date: str | None = None
    currency: str | None = None
    state: str
    trade_state: str
    last_trade_price: str | None = None
    open_price: str | None = None
    high_price: str | None = None
    low_price: str | None = None
    previous_close: str | None = None
    previous_close_trade_date: str | None = None
    previous_close_source: str | None = None
    previous_close_provider: str | None = None
    previous_close_price_basis: Literal["raw", "adjusted", "provider_default"] | None = None
    previous_close_reason_code: str | None = None
    provider_previous_close_hint: str | None = None
    provider_previous_close_hint_trade_date: str | None = None
    provider_previous_close_hint_price_basis: Literal["raw", "adjusted", "provider_default"] | None = None
    provider_previous_close_hint_limitations: list[str] = Field(default_factory=list)
    event_at: str | None = None
    received_at: str | None = None
    fetched_at: str | None = None


class USResolvedQuoteSnapshotRead(BaseModel):
    kind: str
    schema_version: str
    compatibility_schema_versions: list[str] = Field(default_factory=list)
    status: str
    selected_provider: str | None = None
    selected_source: str | None = None
    selected_session: str | None = None
    selected_event_at: str | None = None
    fallback_used: bool = False
    selection_reason: str | None = None
    facts_usable: bool = False
    research_usable: bool = False
    limitations: list[str] = Field(default_factory=list)
    candidates: list[dict] = Field(default_factory=list)
    eligible_providers: list[str] = Field(default_factory=list)
    eligible_provider_count: int = 0
    single_source: bool = False
    quote: USResolvedQuoteValueRead | None = None
    market_phase: str | None = None
    capability_expectation: USCapabilityExpectationRead | None = None
    source_status: USIntradaySourceStatusRead | None = None
    session_date_relation: dict | None = None


class USIntradayCurrentObservationRead(BaseModel):
    value: float | None = None
    observed_at: str | None = None
    confirmed_at: str | None = None
    price_semantics: str
    provider: str | None = None
    source: str | None = None
    status: str = "unknown"
    is_fallback: bool = False
    limitations: list[str] = Field(default_factory=list)
    previous_close: float | None = None
    previous_close_provider: str | None = None
    previous_close_source: str | None = None
    previous_close_trade_date: str | None = None
    expected_previous_close_trade_date: str | None = None
    previous_close_status: str = "unknown"
    prior_regular_close: float | None = None
    prior_regular_close_source: str | None = None
    prior_regular_close_trade_date: str | None = None
    prior_regular_close_provider: str | None = None
    prior_regular_close_status: str = "unknown"
    current_day_regular_close: float | None = None
    current_day_regular_close_source: str | None = None
    current_day_regular_close_trade_date: str | None = None
    current_day_regular_close_provider: str | None = None
    current_day_regular_close_status: str = "unknown"
    change_reference_price: float | None = None
    change_reference_source: str | None = None
    change_reference_trade_date: str | None = None
    change_reference_provider: str | None = None
    change_reference_type: str = "unavailable"
    change_reference_status: str = "missing"
    change_reference_reason_code: str = "CHANGE_REFERENCE_UNAVAILABLE"
    freshness_status: str
    decision_usable: bool = False


class USIntradaySessionSlotsRead(BaseModel):
    expected_point_count: int
    elapsed_slot_count: int | None = None
    pending_slot_count: int | None = None
    observed_slot_count: int
    unverified_slot_count: int | None = None
    source_absent_slot_count: int | None = None
    unfinalized_count: int | None = None
    coverage_status: str | None = None


class USIntradaySessionCoverageRead(BaseModel):
    sessions: dict[str, USIntradaySessionSlotsRead] = Field(default_factory=dict)
    source_absent_slot_count: int | None = None
    absent_slot_evidence: str | None = None
    raw_result_id: int | None = None
    coverage_status: str | None = None
    regular_coverage_status: str | None = None
    expected_point_count: int | None = None
    point_count: int | None = None
    missing_slot_count: int | None = None
    gap_count: int | None = None
    duplicate_count: int | None = None
    non_monotonic_count: int | None = None
    off_grid_count: int | None = None
    unfinalized_count: int | None = None
    first_bar_time: str | None = None
    last_bar_time: str | None = None
    trade_date: str | None = None
    expected_trade_date: str | None = None
    latest_available_trade_date: str | None = None
    current_session_expected: bool = False
    current_session_satisfied: bool = False
    selection_reason: str = "NO_INTRADAY_SESSION_AVAILABLE"
    regular_point_count: int = 0
    extended_point_count: int = 0
    has_extended_hours: bool = False
    requested_scope: str = "regular"
    requested_point_count: int = 0


class USIntradayTrendRead(BaseModel):
    facts_usable: bool | None = None
    research_usable: bool | None = None
    session_summary: USSessionSummaryRead | None = None
    requested_trade_date: str | None = None
    is_historical: bool = False
    is_partial: bool | None = None
    is_live: bool = False
    decision_usable: bool = False
    stock_id: str
    symbol: str | None = None
    source: str
    interval: str = "1m"
    source_interval: str = "1m"
    effective_interval: str = "1m"
    source_point_count: int = 0
    sampling_mode: str = "source"
    aggregation_method: str = "session_anchored_ohlcv.v1"
    bar_finalization_status: str = "completed"
    partial_bar_count: int = 0
    technical_algorithm_version: str | None = None
    technical_parameter_contract: dict = Field(default_factory=dict)
    session_scope: str = "regular"
    session_phase: str | None = None
    market_phase: str | None = None
    has_extended_hours: bool = False
    regular_point_count: int = 0
    extended_point_count: int = 0
    session_coverage: USIntradaySessionCoverageRead = Field(
        default_factory=USIntradaySessionCoverageRead
    )
    previous_close: float | None = None
    previous_close_source: str | None = None
    previous_close_trade_date: str | None = None
    previous_close_provider: str | None = None
    expected_previous_close_trade_date: str | None = None
    previous_close_status: str = "unknown"
    rejected_previous_close_trade_date: str | None = None
    prior_regular_close: float | None = None
    prior_regular_close_source: str | None = None
    prior_regular_close_trade_date: str | None = None
    prior_regular_close_provider: str | None = None
    prior_regular_close_status: str = "unknown"
    current_day_regular_close: float | None = None
    current_day_regular_close_source: str | None = None
    current_day_regular_close_trade_date: str | None = None
    current_day_regular_close_provider: str | None = None
    current_day_regular_close_status: str = "unknown"
    change_reference_price: float | None = None
    change_reference_source: str | None = None
    change_reference_trade_date: str | None = None
    change_reference_provider: str | None = None
    change_reference_type: str = "unavailable"
    change_reference_status: str = "missing"
    change_reference_reason_code: str = "CHANGE_REFERENCE_UNAVAILABLE"
    regular_session_close: float | None = None
    regular_session_close_time: str | None = None
    point_count: int
    points: list[USIntradayTrendPointRead]
    snapshot_revision: str
    snapshot_point_count: int = 0
    base_revision: str | None = None
    latest_bar_time: str | None = None
    response_mode: str = "full"
    volume_unit: str | None = None
    volume_semantics: str | None = None
    volume_status: str = "not_provided"
    volume_coverage: dict = Field(default_factory=dict)
    volume_pace: dict | None = None
    quote_snapshot: USResolvedQuoteSnapshotRead | None = None
    session_date_relation: dict | None = None
    current_observation: USIntradayCurrentObservationRead | None = None
    current_source_status: USIntradaySourceStatusRead | None = None
    bar_source_status: USIntradaySourceStatusRead | None = None
    capability_expectation: dict[str, USCapabilityExpectationRead] = Field(
        default_factory=dict
    )
    source_status: USIntradaySourceStatusRead = Field(
        description="Deprecated compatibility alias; use bar_source_status.",
        deprecated=True,
    )
    source_url: str | None = None
    warnings: list[str] = Field(default_factory=list)


class USMarketResearchRead(BaseModel):
    kind: str
    schema_version: str
    market: str
    symbol: str
    timeframe: str = "daily"
    status: str
    as_of: str | None = None
    daily_ohlcv: dict = Field(default_factory=dict)
    technical_indicators: dict = Field(default_factory=dict)
    technical_structure: dict = Field(default_factory=dict)
    corporate_action_coverage: USCorporateActionCoverageRead = Field(default_factory=USCorporateActionCoverageRead)
    market_coverage: dict = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class USSecCompanyFactRead(BaseModel):
    id: int

    fact_key: str
    cik: str
    symbol: str | None = None
    entity_name: str | None = None

    taxonomy: str
    tag: str
    label: str | None = None
    description: str | None = None
    unit: str

    fiscal_year: int | None = None
    fiscal_period: str | None = None
    form: str | None = None
    filed_date: date | None = None
    period_start_date: date | None = None
    period_end_date: date | None = None
    accession_number: str | None = None
    frame: str | None = None

    value_numeric: float | None = None
    value_text: str | None = None

    source_url: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USSecFactRefreshResultRead(BaseModel):
    status: str
    symbol: str
    cik: str
    fetched_count: int
    inserted_count: int
    updated_count: int
    submissions_fetched_count: int = 0
    submissions_cache_persisted: bool = False
    sic_classification: dict | None = None
    filing_archives: list[dict] = Field(default_factory=list)
    missing_accessions: list[str] = Field(default_factory=list)
    prior_local_accession_number: str | None = None
    latest_local_accession_number: str | None = None
    latest_remote_accession_number: str | None = None
    freshness: dict | None = None
    message: str


class USSecFundamentalMetricRead(BaseModel):
    metric: str
    tag: str
    label: str | None = None
    unit: str

    value_numeric: float | None = None
    value_text: str | None = None

    fiscal_year: int | None = None
    fiscal_period: str | None = None
    form: str | None = None
    filed_date: date | None = None
    period_start_date: date | None = None
    period_end_date: date | None = None
    accession_number: str | None = None
    source_url: str | None = None


class USSecFundamentalSummaryRead(BaseModel):
    symbol: str
    cik: str | None = None
    entity_name: str | None = None
    metric_count: int
    metrics: list[USSecFundamentalMetricRead]


class USSecFinancialQualityRead(BaseModel):
    freshness: str
    filing_freshness: dict = Field(default_factory=dict)
    continuity: str
    semantic_validity: str
    supplemental_semantic_validity: str = "valid"
    completeness: str
    decision_usable: bool
    issues: list[str] = Field(default_factory=list)
    decision_blocking_issues: list[str] = Field(default_factory=list)
    non_blocking_issues: list[str] = Field(default_factory=list)
    revenue_continuity: dict = Field(default_factory=dict)


class USSecFinancialContractRead(BaseModel):
    contract_version: str
    target: dict
    as_of: datetime
    mode: str
    as_reported: dict
    normalized: dict
    derived: dict
    valuation: dict
    quality: USSecFinancialQualityRead
    source_refs: list[dict] = Field(default_factory=list)


class USSecInsiderTransactionsRead(BaseModel):
    contract_version: str
    symbol: str
    cik: str | None = None
    status: str
    as_of: str | None = None
    freshness: dict = Field(default_factory=dict)
    summary: dict = Field(default_factory=dict)
    transactions: list[dict] = Field(default_factory=list)
    quality: dict = Field(default_factory=dict)
    source_refs: list[dict] = Field(default_factory=list)
    pagination: dict = Field(default_factory=dict)


class USSecForm4SyncRequest(BaseModel):
    scope: str = Field(default="symbol", pattern="^(symbol|watchlist)$")
    symbol: str | None = None
    group_id: int | None = Field(default=None, ge=1)
    include_children: bool = True
    enabled_only: bool = True
    from_date: date | None = None
    to_date: date | None = None
    max_symbols: int = Field(default=25, ge=1, le=100)
    max_filings_per_symbol: int = Field(default=50, ge=1, le=100)


class USSec13FInstitutionalHoldingsRead(BaseModel):
    contract_version: str
    symbol: str
    cik: str | None = None
    status: str
    as_of: str | None = None
    freshness: dict = Field(default_factory=dict)
    summary: dict = Field(default_factory=dict)
    quarters: list[dict] = Field(default_factory=list)
    managers: list[dict] = Field(default_factory=list)
    quality: dict = Field(default_factory=dict)
    source_refs: list[dict] = Field(default_factory=list)


class USSec13FCoverageRead(BaseModel):
    contract_version: str
    status: str
    as_of: str
    warehouse: dict = Field(default_factory=dict)
    mapping: dict = Field(default_factory=dict)
    quality: dict = Field(default_factory=dict)


class USSec13FQuarterSyncRequest(BaseModel):
    period_key: str = Field(..., min_length=4, max_length=40)
    source_url: str = Field(
        ...,
        pattern=r"^https://www\.sec\.gov/",
        max_length=500,
    )
    force_download: bool = False
    force_rebuild: bool = False


class USSec13FHistorySyncRequest(BaseModel):
    max_releases: int = Field(default=4, ge=1, le=60)
    refresh_manifest: bool = True
    include_completed: bool = False
    force_download: bool = False
    force_rebuild: bool = False
    stop_on_error: bool = False
    rebuild_projections: bool = True


class USSec13FMappingSyncRequest(BaseModel):
    cusips: list[str] = Field(default_factory=list, max_length=100)
    max_identifiers: int = Field(default=25, ge=1, le=5000)
    refresh: bool = False
    rebuild_projections: bool = True


class USCompanyProfileRead(BaseModel):
    id: int

    provider: str
    symbol: str
    company_name: str | None = None
    description: str | None = None

    exchange: str | None = None
    sector: str | None = None
    industry: str | None = None
    country: str | None = None
    currency: str | None = None

    market_cap: int | None = None
    ebitda: int | None = None
    pe_ratio: float | None = None
    peg_ratio: float | None = None
    beta: float | None = None
    dividend_yield: float | None = None
    eps: float | None = None
    revenue_ttm: int | None = None
    profit_margin: float | None = None

    fiscal_year_end: str | None = None
    latest_quarter: date | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USCorporateActionRead(BaseModel):
    id: int

    provider: str
    symbol: str
    action_type: str
    event_date: date

    declaration_date: date | None = None
    record_date: date | None = None
    payment_date: date | None = None

    amount: float | None = None
    split_from: float | None = None
    split_to: float | None = None
    split_ratio: float | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USShortVolumeDailyRead(BaseModel):
    id: int

    provider: str
    symbol: str
    trade_date: date
    market_center: str

    short_volume: float | None = None
    short_exempt_volume: float | None = None
    total_volume: float | None = None
    short_ratio: float | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MacroSeriesObservationRead(BaseModel):
    id: int

    provider: str
    series_id: str
    series_name: str | None = None
    observation_date: date
    value: float | None = None
    unit: str | None = None
    frequency: str | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USResourceRefreshResultRead(BaseModel):
    status: str
    provider: str
    symbol: str | None = None
    trade_date: date | None = None
    series_id: str | None = None
    fetched_count: int
    inserted_count: int
    updated_count: int
    message: str
    reconciled_symbol_count: int = 0


class USSourceHealthEntryRead(BaseModel):
    resource: str
    provider: str
    target: str
    status: str
    ok: bool
    row_count: int
    latest_data_date: date | None = None
    latest_fetched_at: datetime | None = None
    expected_data_date: date | None = None
    freshness_lag_days: int | None = None
    latest_row_finalized: bool | None = None
    latest_finalized_data_date: date | None = None
    finalization_expected_at: datetime | None = None
    source_url: str | None = None
    data_quality: str
    reason: str
    rate_limited: bool = False
    retry_after_seconds: int | None = None
    error_message: str | None = None
    latest_accession_number: str | None = None
    expected_accession_number: str | None = None
    latest_filing_date: date | None = None
    last_checked_at: datetime | None = None
    freshness_basis: str | None = None
    latest_observed_at: datetime | None = None
    provider_snapshot_age_seconds: int | None = None
    event_age_seconds: int | None = None
    limitations: list[str] = Field(default_factory=list)
    latest_event_id: int | None = None
    latest_event_at: datetime | None = None
    latest_event_status: str | None = None
    latest_event_severity: str | None = None
    latest_event_message: str | None = None
    recent_event_count: int = 0
    recent_error_count: int = 0
    consecutive_error_count: int = 0


class USSourceHealthSummaryRead(BaseModel):
    entry_count: int
    ok_count: int
    empty_count: int
    stale_count: int
    partial_count: int = 0
    error_count: int


class USSourceHealthRead(BaseModel):
    kind: str
    generated_at: datetime
    filters: dict[str, str | None] = Field(default_factory=dict)
    expected_daily_price_date: date | None = None
    summary: USSourceHealthSummaryRead
    entries: list[USSourceHealthEntryRead] = Field(default_factory=list)


class USWatchlistGroupCreate(BaseModel):
    parent_id: int | None = None
    group_name: str = Field(..., min_length=1, max_length=120)
    description: str | None = None
    sort_order: int = 100
    is_active: bool = True


class USWatchlistGroupUpdate(BaseModel):
    parent_id: int | None = None
    group_name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class USWatchlistGroupRead(BaseModel):
    id: int
    parent_id: int | None = None
    group_name: str
    description: str | None = None
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class USWatchlistGroupTreeRead(BaseModel):
    id: int
    parent_id: int | None = None
    group_name: str
    description: str | None = None
    sort_order: int
    is_active: bool
    children: list["USWatchlistGroupTreeRead"] = []


class USWatchlistGroupDeleteResultRead(BaseModel):
    deleted_group_id: int
    deleted_item_count: int
    deleted_group_count: int


class USWatchlistItemCreate(BaseModel):
    group_id: int
    symbol: str = Field(..., min_length=1, max_length=32)
    note: str | None = None
    priority: int = 100
    tags: str | None = None
    enabled: bool = True


class USWatchlistItemUpdate(BaseModel):
    group_id: int | None = None
    symbol: str | None = Field(default=None, min_length=1, max_length=32)
    note: str | None = None
    priority: int | None = None
    tags: str | None = None
    enabled: bool | None = None


class USWatchlistItemRead(BaseModel):
    id: int
    group_id: int
    symbol: str
    security_name: str | None = None
    exchange: str | None = None
    asset_type: str | None = None
    note: str | None = None
    priority: int
    tags: str | None = None
    enabled: bool
    created_at: datetime
    updated_at: datetime


class USWatchlistRadarItemRead(WatchlistRadarItemRead):
    volume_unit: str | None = None
    volume_source: str | None = None
    volume_trade_date: date | None = None
    volume_semantics: str | None = None


class USWatchlistGroupRadarRead(WatchlistGroupRadarRead):
    results: list[USWatchlistRadarItemRead]


class USWatchlistRankingItemRead(BaseModel):
    rank: int
    symbol: str
    security_name: str | None = None
    exchange: str | None = None
    asset_type: str | None = None
    group_id: int
    trade_date: date | None = None
    daily_trade_date: date | None = None
    price_trade_date: date | None = None
    volume_trade_date: date | None = None
    volume_semantics: str | None = None
    volume_unit: str | None = None
    volume_source: str | None = None
    previous_close_trade_date: date | None = None
    previous_close_status: str = "missing"
    time: str | None = None
    session: str | None = None
    close: float | None = None
    previous_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    status: str
    source: str | None = None
    selected_provider: str | None = None
    selected_source: str | None = None
    selected_session: str | None = None
    selection_reason: str | None = None
    fallback_used: bool = False
    price_basis: str | None = "raw_unadjusted"
    has_extended_hours: bool = False
    intraday_previous_close: float | None = None
    intraday_points: list[dict] = Field(default_factory=list)
    current_quote_overlay_applied: bool = False
    quote_is_live: bool = False
    quote_limitations: list[str] = Field(default_factory=list)
    error_message: str | None = None


class USWatchlistRankingRead(BaseModel):
    group_id: int | None = None
    include_children: bool
    rank_by: str
    sort_order: str
    requested_symbol_count: int
    ranked_count: int
    no_data_count: int
    error_count: int
    trade_date: date | None = None
    target_trade_date: date | None = None
    is_current: bool = True
    current_symbol_count: int = 0
    stale_symbol_count: int = 0
    underlying_trade_date: date | None = None
    coverage_ratio: float = 0.0
    is_live: bool = False
    is_full: bool = False
    ranking_semantics: str = "resolved_completed_daily_bars"
    results: list[USWatchlistRankingItemRead]
