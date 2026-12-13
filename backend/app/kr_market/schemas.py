from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class KRStockMasterRead(BaseModel):
    id: int

    symbol: str
    local_code: str | None = None
    security_name: str | None = None
    security_name_kr: str | None = None
    exchange: str | None = None
    market_segment: str | None = None
    sector: str | None = None
    industry: str | None = None
    asset_type: str
    listing_source: str
    currency: str
    exchange_timezone_name: str | None = None

    is_active: bool
    first_seen_at: datetime
    last_seen_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KRStockMasterSyncResultRead(BaseModel):
    status: str
    provider: str
    source_url: str | None = None
    scanned_count: int
    created_count: int
    updated_count: int
    deactivated_count: int = 0
    message: str


class KRDailyPriceRead(BaseModel):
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

    price_change: float | None = None
    change_pct: float | None = None
    trade_volume: int | None = None
    trade_value: int | None = None
    market_cap: int | None = None
    listed_shares: int | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime
    evidence_id: str | None = None
    raw_receipt_id: str | None = None
    price_basis: str | None = None
    facts_usable: bool = False
    decision_usable: bool = False
    limitations: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class KRDailyPriceRefreshResultRead(BaseModel):
    status: str
    provider: str
    symbol: str
    fetched_count: int
    inserted_count: int
    updated_count: int
    message: str
    resolved_evidence: dict | None = None


class KRMarketIndexRead(BaseModel):
    id: int | None = None
    index_id: str
    provider_symbol: str
    name: str
    short_name: str
    name_kr: str | None = None
    market_segment: str
    index_family: str
    provider: str
    currency: str
    source_url: str | None = None
    exchange_timezone_name: str
    sort_order: int
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class KRMarketIndexSyncResultRead(BaseModel):
    status: str
    provider: str
    scanned_count: int
    created_count: int
    updated_count: int
    message: str


class KRIndexDailyPriceRead(BaseModel):
    id: int
    provider: str
    index_id: str
    trade_date: date
    currency: str
    open_value: float | None = None
    high_value: float | None = None
    low_value: float | None = None
    close_value: float | None = None
    price_change: float | None = None
    change_pct: float | None = None
    trade_volume: int | None = None
    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KRMarketBreadthRead(BaseModel):
    index_id: str
    market_segment: str
    market: str = "KR"
    trade_date: date | None = None
    advance_count: int
    decline_count: int
    unchanged_count: int
    total_count: int
    coverage_count: int = 0
    universe_count: int | None = None
    coverage_ratio: float | None = None
    classified_count: int = 0
    unknown_count: int | None = None
    reconciliation_status: str | None = None
    reconciliation_formula: str | None = None
    scope: str | None = None
    positive_ratio: float | None = None
    advance_decline_ratio: float | None = None
    average_change_pct: float | None = None
    trade_value: int | None = None
    source: str | None = None
    status: str
    direct_market_breadth: bool = True
    proxy_used: bool = False
    missing: list[str] = Field(default_factory=list)
    coverage_note: str | None = None
    is_full_market: bool = False
    universe_type: str = "local_cached_market_segment"
    coverage_limitation: str | None = None


class KRMarketBreadthRefreshResultRead(BaseModel):
    status: str
    provider: str
    market_id: str
    trade_date: date | None = None
    fetched_count: int
    inserted_count: int
    updated_count: int
    message: str


class KRIndexRefreshResultRead(BaseModel):
    missing_session_count: int | None = None
    latest_data_date: date | None = None
    target_received: bool | None = None
    status: str
    provider: str
    index_id: str
    provider_symbol: str | None = None
    from_date: date | None = None
    to_date: date | None = None
    fetched_count: int
    inserted_count: int
    updated_count: int
    message: str


class KRIndexRefreshBatchResultRead(BaseModel):
    status: str
    provider: str
    requested_index_count: int
    success_count: int
    error_count: int
    fetched_count: int
    inserted_count: int
    updated_count: int
    results: list[dict]
    message: str


class KRIndexSnapshotRead(BaseModel):
    id: int | None = None
    index_id: str
    provider_symbol: str
    name: str
    short_name: str
    name_kr: str | None = None
    market_segment: str
    index_family: str
    provider: str
    currency: str
    source_url: str | None = None
    exchange_timezone_name: str
    sort_order: int
    is_active: bool
    latest_date: date | None = None
    close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    latest_provider: str | None = None
    latest_source_url: str | None = None
    status: str
    breadth: KRMarketBreadthRead | None = None


class KRIndexSummaryStatsRead(BaseModel):
    index_count: int
    current_count: int
    stale_count: int
    empty_count: int


class KRIndexSummaryRead(BaseModel):
    kind: str
    generated_at: datetime
    expected_daily_price_date: date | None = None
    summary: KRIndexSummaryStatsRead
    indices: list[KRIndexSnapshotRead]


class KRCompanyFundamentalRead(BaseModel):
    id: int

    provider: str
    symbol: str
    corp_code: str | None = None
    stock_code: str | None = None
    company_name: str | None = None

    fiscal_year: int | None = None
    report_code: str | None = None
    report_name: str | None = None
    statement_name: str | None = None
    account_name: str | None = None
    account_id: str | None = None

    current_amount: int | None = None
    previous_amount: int | None = None
    currency: str | None = None
    disclosed_date: date | None = None
    receipt_no: str | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KRInvestorTradeDailyRead(BaseModel):
    id: int

    provider: str
    symbol: str
    trade_date: date
    investor_type: str
    buy_value: int | None = None
    sell_value: int | None = None
    net_buy_value: int | None = None
    buy_volume: int | None = None
    sell_volume: int | None = None
    net_buy_volume: int | None = None

    source_url: str | None = None
    raw_payload_hash: str | None = None
    fetched_at: datetime

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KRResourceRefreshResultRead(BaseModel):
    status: str
    provider: str
    symbol: str | None = None
    fetched_count: int
    inserted_count: int
    updated_count: int
    message: str


class KROhlcPointRead(BaseModel):
    time: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: int | None = None
    lineage: dict | None = None
    finalization: str | None = None


class KROhlcChartRead(BaseModel):
    symbol: str
    timeframe: str
    bars: int
    lookback_days: int
    from_date: date
    to_date: date
    point_count: int
    points: list[KROhlcPointRead]
    volume_unit: str | None = None
    volume_semantics: str | None = None
    volume_status: str = "not_provided"
    backfill: dict | None = None
    latest_data_date: date | None = None
    expected_data_date: date | None = None
    freshness_status: str = "missing"
    is_current: bool = False
    refresh_recommended: bool = True
    resolved_evidence: dict | None = None


class KRIndexOhlcChartRead(BaseModel):
    selected_provider: str | None = None
    facts_usable: bool = False
    research_usable: bool = False
    decision_usable: bool = False
    coverage_status: str = "unknown"
    missing_session_count: int | None = None
    index_id: str
    provider_symbol: str
    name: str
    short_name: str
    timeframe: str
    bars: int
    lookback_days: int
    from_date: date
    to_date: date
    point_count: int
    points: list[KROhlcPointRead]
    volume_unit: str | None = None
    volume_semantics: str | None = None
    volume_status: str = "not_applicable"
    backfill: dict | None = None
    latest_data_date: date | None = None
    expected_data_date: date | None = None
    freshness_status: str = "missing"
    is_current: bool = False
    refresh_recommended: bool = True


class KRIndexIntradayTrendPointRead(BaseModel):
    time: str
    session: str = "regular"
    price: float
    volume: int | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    cumulative_volume: int | None = None
    trade_value: int | None = None


class KRIndexIntradayTrendRead(BaseModel):
    price_reference: dict | None = None
    stock_id: str
    symbol: str | None = None
    source: str
    session_scope: str = "regular"
    session_phase: str | None = None
    has_extended_hours: bool = False
    regular_point_count: int = 0
    extended_point_count: int = 0
    previous_close: float | None = None
    previous_close_source: str | None = None
    previous_close_trade_date: str | None = None
    previous_close_provider: str | None = None
    regular_session_close: float | None = None
    regular_session_close_time: str | None = None
    regular_session_close_source: str | None = None
    regular_session_close_provider: str | None = None
    point_count: int
    points: list[KRIndexIntradayTrendPointRead]
    as_of: str | None = None
    total_volume: int | None = None
    volume_unit: str = "thousand_shares"
    volume_semantics: str = "interval_with_cumulative_total"
    trade_value_unit: str = "million_krw"
    is_partial: bool = False
    source_url: str | None = None
    warnings: list[str] = Field(default_factory=list)
    fetched_pages: int = 0
    polling_interval_seconds: int | None = None


class KRDailyCloseReferenceRead(BaseModel):
    price: float
    trade_date: date
    provider: str
    source: Literal["kr_daily_price", "kr.daily.ohlcv"]
    price_semantics: Literal["daily_close"]
    decision_usable: Literal[False] = False
    limitations: list[str] = Field(default_factory=list)
    evidence_id: str | None = None
    raw_receipt_id: str | None = None


class KRStockIntradayTrendRead(KRIndexIntradayTrendRead):
    volume_unit: str = "shares"
    trade_value_unit: str = "krw"
    volume_pace: dict | None = None
    daily_close_reference: KRDailyCloseReferenceRead | None = None


class KRResourceSlotRead(BaseModel):
    key: str
    status: str
    available: bool
    source: str | None = None
    latest_date: date | None = None
    row_count: int = 0
    metrics: dict[str, int | float | str | None] = Field(default_factory=dict)


class KRResourceSummaryRead(BaseModel):
    symbol: str
    slots: list[KRResourceSlotRead]


class KRSourceHealthEntryRead(BaseModel):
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
    source_url: str | None = None
    data_quality: str
    reason: str
    rate_limited: bool = False
    retry_after_seconds: int | None = None
    error_message: str | None = None
    latest_event_id: int | None = None
    latest_event_at: datetime | None = None
    latest_event_status: str | None = None
    latest_event_severity: str | None = None
    latest_event_message: str | None = None
    recent_event_count: int = 0
    recent_error_count: int = 0
    consecutive_error_count: int = 0


class KRSourceHealthSummaryRead(BaseModel):
    entry_count: int
    ok_count: int
    empty_count: int
    stale_count: int
    error_count: int


class KRSourceHealthRead(BaseModel):
    resolved_datasets: dict = Field(default_factory=dict)
    kind: str
    generated_at: datetime
    filters: dict[str, str | None] = Field(default_factory=dict)
    expected_daily_price_date: date | None = None
    summary: KRSourceHealthSummaryRead
    entries: list[KRSourceHealthEntryRead] = Field(default_factory=list)


class KRWatchlistReadinessItemRead(BaseModel):
    symbol: str
    security_name: str | None = None
    group_id: int
    market_segment: str | None = None
    latest_daily_date: date | None = None
    latest_daily_provider: str | None = None
    daily_row_count: int = 0
    daily_status: str
    latest_investor_date: date | None = None
    investor_row_count: int = 0
    latest_fundamental_date: date | None = None
    fundamental_row_count: int = 0
    readiness_status: str
    missing_resources: list[str] = Field(default_factory=list)


class KRWatchlistReadinessSummaryRead(BaseModel):
    requested_symbol_count: int
    ready_count: int
    partial_count: int
    no_data_count: int
    daily_current_count: int
    daily_stale_count: int
    daily_empty_count: int
    investor_available_count: int
    fundamental_available_count: int


class KRWatchlistReadinessRead(BaseModel):
    kind: str
    group_id: int | None = None
    include_children: bool
    enabled_only: bool
    expected_daily_price_date: date | None = None
    summary: KRWatchlistReadinessSummaryRead
    results: list[KRWatchlistReadinessItemRead]


class KRWatchlistGroupCreate(BaseModel):
    parent_id: int | None = None
    group_name: str = Field(..., min_length=1, max_length=120)
    description: str | None = None
    sort_order: int = 100
    is_active: bool = True


class KRWatchlistGroupUpdate(BaseModel):
    parent_id: int | None = None
    group_name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class KRWatchlistGroupRead(BaseModel):
    id: int
    parent_id: int | None = None
    group_name: str
    description: str | None = None
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KRWatchlistGroupTreeRead(BaseModel):
    id: int
    parent_id: int | None = None
    group_name: str
    description: str | None = None
    sort_order: int
    is_active: bool
    children: list["KRWatchlistGroupTreeRead"] = Field(default_factory=list)


class KRWatchlistGroupDeleteResultRead(BaseModel):
    deleted_group_id: int
    deleted_item_count: int
    deleted_group_count: int


class KRWatchlistItemCreate(BaseModel):
    group_id: int
    symbol: str = Field(..., min_length=1, max_length=32)
    note: str | None = None
    priority: int = 100
    tags: str | None = None
    enabled: bool = True


class KRWatchlistItemUpdate(BaseModel):
    group_id: int | None = None
    symbol: str | None = Field(default=None, min_length=1, max_length=32)
    note: str | None = None
    priority: int | None = None
    tags: str | None = None
    enabled: bool | None = None


class KRWatchlistItemRead(BaseModel):
    id: int
    group_id: int
    symbol: str
    local_code: str | None = None
    security_name: str | None = None
    security_name_kr: str | None = None
    exchange: str | None = None
    market_segment: str | None = None
    sector: str | None = None
    industry: str | None = None
    asset_type: str | None = None
    note: str | None = None
    priority: int
    tags: str | None = None
    enabled: bool
    created_at: datetime
    updated_at: datetime


class KRWatchlistRankingItemRead(BaseModel):
    rank: int
    symbol: str
    security_name: str | None = None
    exchange: str | None = None
    market_segment: str | None = None
    sector: str | None = None
    industry: str | None = None
    asset_type: str | None = None
    group_id: int
    trade_date: date | None = None
    close: float | None = None
    previous_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    status: str
    source: str | None = None
    error_message: str | None = None


class KRWatchlistRankingRead(BaseModel):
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
    results: list[KRWatchlistRankingItemRead]
