from pathlib import Path

from decimal import Decimal
import os
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "open_market_intelligence.db"


DEFAULT_COLD_STORAGE_ROOT = Path(r"E:\data\Open Market Intelligence") if os.name == "nt" else None


def _clean_secret(value: str | None) -> str | None:
    if value is None:
        return None

    cleaned = value.strip().strip('"').strip("'")
    return cleaned or None


def _read_env_file_secret(path_value: str | None, names: tuple[str, ...]) -> str | None:
    cleaned_path = _clean_secret(path_value)
    if not cleaned_path:
        return None

    path = Path(cleaned_path).expanduser()
    if not path.is_file():
        return None

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue

        key, value = stripped.split("=", 1)
        if key.strip() in names:
            secret = _clean_secret(value)
            if secret:
                return secret

    return None


class Settings(BaseSettings):
    app_name: str = "Open Market Intelligence"
    app_env: str = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8400

    database_url: str = Field(default=f"sqlite:///{DEFAULT_DB_PATH.as_posix()}", repr=False)
    postgres_publication_id: UUID | None = None
    postgres_journal_maintenance_url: SecretStr | None = None
    tw_screen_reclamation_enabled: bool = True
    tw_screen_transaction_mib: int = Field(default=64, ge=1)
    runtime_lock_dir: Path = DEFAULT_DB_PATH.parent / ".runtime"
    us_intraday_minute_repair_audit_dir: Path = (
        DEFAULT_DB_PATH.parent / "maintenance" / "us-yahoo-intraday"
    )
    us_index_intraday_volume_repair_audit_dir: Path = (
        DEFAULT_DB_PATH.parent / "maintenance" / "us-index-volume"
    )
    us_sec_submissions_cache_path: Path = (
        DEFAULT_DB_PATH.parent / "us_sec_submissions.json"
    )
    us_sec_ownership_cache_path: Path = (
        DEFAULT_DB_PATH.parent / "cache" / "us_sec" / "ownership"
    )
    # Resolve categories only inside an explicit cold-storage operation.
    omi_cold_storage_root: Path | None = DEFAULT_COLD_STORAGE_ROOT
    market_history_cold_enabled: bool = False
    raw_response_cold_enabled: bool = False
    us_sec_13f_cold_enabled: bool = False

    us_sec_13f_warehouse_path: Path = (
        DEFAULT_DB_PATH.parent / "cache" / "us_sec" / "ownership" / "warehouse" / "form-13f"
    )
    us_sec_13f_projection_temp_path: Path = (
        DEFAULT_DB_PATH.parent / "cache" / "us_sec" / "ownership" / "projection-tmp"
    )
    us_sec_13f_projection_memory_limit: str = "1536MB"
    us_sec_ownership_observation_hours: int = 24
    us_sec_form4_max_filings_per_symbol: int = 100
    us_sec_ownership_max_archive_bytes: int = 512 * 1024 * 1024
    us_sec_ownership_max_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024
    us_sec_ownership_storage_budget_gb: float = 20.0
    us_sec_13f_storage_budget_gb: float = 32.0
    us_sec_ownership_min_free_space_gb: float = 5.0
    us_sec_13f_parquet_compression: str = "zstd"
    openfigi_api_key: str | None = None
    openfigi_timeout_seconds: int = 30
    openfigi_mapping_version: str = "openfigi.v3"
    openfigi_max_jobs_per_sync: int = 5000
    runtime_schema_lock_timeout_seconds: float = 60.0

    enable_exit_plan_scheduler: bool = False
    enable_scheduler: bool = False
    timezone: str = "Asia/Taipei"
    job_worker_max_concurrency: int = 1
    taiwan_fixed_research_concurrency: int = Field(default=2, ge=1)
    job_dedupe_active: bool = True
    enable_stock_master_bootstrap: bool = True

    technical_ma_windows: str = "5,20,60"
    technical_volume_ma_windows: str = "5,20"
    technical_macd_fast_period: int = 12
    technical_macd_slow_period: int = 26
    technical_macd_signal_period: int = 9
    technical_pvo_fast_period: int = 12
    technical_pvo_slow_period: int = 26
    technical_pvo_signal_period: int = 9
    technical_rsi_period: int = 14
    technical_atr_period: int = 14
    technical_adx_period: int = 14
    technical_roc_period: int = 12
    technical_mfi_period: int = 14
    technical_cmf_period: int = 20
    technical_cci_period: int = 20
    technical_keltner_period: int = 20
    technical_keltner_atr_period: int = 10
    technical_keltner_multiplier: float = 2.0
    technical_supertrend_atr_period: int = 10
    technical_supertrend_multiplier: float = 3.0
    technical_williams_r_period: int = 14
    technical_squeeze_kc_multiplier: float = 1.5
    technical_squeeze_momentum_period: int = 20
    technical_donchian_period: int = 20
    technical_bollinger_period: int = 20
    technical_bollinger_std_dev: float = 2.0
    technical_kd_period: int = 9
    technical_kd_smooth_period: int = 3
    technical_kd_overbought_k: float = 80.0
    technical_kd_overbought_d: float = 70.0
    technical_kd_oversold_k: float = 20.0
    technical_kd_oversold_d: float = 30.0
    technical_support_resistance_period: int = 20
    technical_max_gap_days: int = 10
    technical_volume_ratio_threshold: float = 1.5
    technical_breakout_volume_ratio_threshold: float = 1.2
    technical_near_level_threshold_pct: float = 2.0
    technical_adx_trend_threshold: float = 25.0
    technical_rsi_bull_min: float = 50.0
    technical_rsi_bull_max: float = 70.0
    technical_rsi_weak_below: float = 40.0
    technical_rsi_overheated_at: float = 80.0
    technical_mfi_inflow_min: float = 50.0
    technical_mfi_inflow_max: float = 80.0
    technical_mfi_outflow_below: float = 35.0
    technical_atr_high_volatility_pct: float = 5.0
    technical_atr_expansion_multiplier: float = 1.2
    technical_atr_expansion_min_pct: float = 2.0
    technical_bollinger_squeeze_bandwidth_pct: float = 8.0
    scheduler_market_refresh_time: str = "15:15"
    scheduler_market_refresh_lookback_days: int = 7
    scheduler_market_refresh_sleep_seconds: float = 0.2
    enable_market_daily_repair_scheduler: bool = True
    scheduler_market_daily_repair_interval_minutes: int = 30
    scheduler_market_daily_repair_base_backoff_seconds: int = 900
    scheduler_market_daily_repair_max_backoff_seconds: int = 7200
    scheduler_market_daily_repair_max_attempts: int = 4
    scheduler_market_daily_repair_provider_cooldown_seconds: int = 1800
    scheduler_market_chip_refresh_time: str = "15:10"
    enable_market_chip_daily_scheduler: bool = True
    scheduler_market_chip_refresh_retry_delay_minutes: int = 30
    scheduler_market_chip_margin_refresh_time: str = "21:10"
    enable_market_chip_margin_scheduler: bool = True
    scheduler_market_margin_refresh_time: str = "21:10"
    enable_market_calendar_scheduler: bool = True
    scheduler_market_calendar_refresh_time: str = "07:15"
    market_calendar_http_timeout_seconds: int = 20
    market_calendar_cache_stale_days: int = 14
    market_calendar_cache_path: Path = DEFAULT_DB_PATH.parent / "market_calendars.json"
    enable_tw_disposition_scheduler: bool = True
    scheduler_tw_disposition_refresh_time: str = "07:20"
    tw_disposition_http_timeout_seconds: int = 20
    tw_disposition_cache_stale_hours: int = 96
    tw_disposition_cache_path: Path = DEFAULT_DB_PATH.parent / "tw_dispositions.json"
    enable_tw_corporate_event_scheduler: bool = True
    scheduler_tw_corporate_event_refresh_time: str = "07:25"
    tw_corporate_event_http_timeout_seconds: int = 20
    tw_corporate_event_mops_max_attempts: int = 2
    tw_corporate_event_cache_stale_hours: int = 48
    tw_corporate_event_lookahead_months: int = 2
    tw_corporate_event_reminder_days: int = 7
    tw_corporate_event_history_years: int = 5
    tw_corporate_event_history_refresh_days: int = 7
    scheduler_tw_corporate_event_history_refresh_time: str = "16:35"
    scheduler_tw_corporate_event_history_refresh_day_of_week: str = "mon-fri"
    tw_corporate_event_cache_path: Path = (
        DEFAULT_DB_PATH.parent / "tw_corporate_events.json"
    )
    tw_institutional_holding_ratio_cache_path: Path = (
        DEFAULT_DB_PATH.parent / "tw_institutional_holding_ratios.json"
    )
    enable_tw_broker_branch_scheduler: bool = True
    scheduler_tw_broker_branch_refresh_time: str = "16:05"
    scheduler_tw_broker_branch_refresh_day_of_week: str = "mon-fri"
    scheduler_tw_broker_branch_sleep_seconds: float = 0.5
    scheduler_tw_broker_branch_max_stocks: int = 2500
    scheduler_tw_broker_branch_max_runtime_seconds: int = 7200
    scheduler_tw_broker_branch_reconcile_interval_minutes: int = 30
    scheduler_tw_broker_branch_reconcile_until: str = "20:00"
    enable_tw_broker_branch_behavior_shadow_scheduler: bool = False
    scheduler_tw_broker_branch_behavior_shadow_time: str = "20:15"
    scheduler_tw_broker_branch_behavior_lookback_sessions: int = 120
    enable_tw_stock_detail_scheduler: bool = True
    scheduler_tw_institutional_refresh_time: str = "20:05"
    scheduler_tw_margin_refresh_time: str = "21:05"
    scheduler_tw_shareholding_refresh_time: str = "12:05"
    scheduler_tw_revenue_refresh_time: str = "00:05"
    scheduler_tw_financial_refresh_time: str = "00:05"
    scheduler_market_chip_refresh_index_ids: str = "TAIEX,TPEX"
    scheduler_market_chip_refresh_force: bool = False
    enable_taiwan_market_index_scheduler: bool = True
    scheduler_taiwan_market_index_interval_seconds: int = 5
    enable_taiwan_market_breadth_scheduler: bool = True
    scheduler_taiwan_market_breadth_interval_seconds: int = 60
    enable_taiwan_source_health_scheduler: bool = True
    scheduler_taiwan_source_health_interval_seconds: int = 120
    enable_taiwan_quote_contract_scheduler: bool = True
    scheduler_taiwan_quote_contract_symbols: str = "2330"
    scheduler_taiwan_quote_contract_max_symbols: int = 3
    enable_taiwan_intraday_bar_scheduler: bool = True
    taiwan_completed_materialization_concurrency: int = Field(default=3, ge=1, le=4)
    # Two snapshot readers measured ~498 completed-session projections/minute.
    # A value of one uses the synchronous canonical read in the audit owner.
    taiwan_completed_coverage_read_workers: int = Field(default=2, ge=1)
    scheduler_taiwan_completed_materialization_batch_size: int = Field(default=16, ge=1, le=64)
    scheduler_taiwan_completed_materialization_interval_seconds: int = Field(default=2, ge=1)
    scheduler_taiwan_intraday_repair_max_symbols_per_window: int | None = Field(
        default=None, ge=0,
        description="Optional operator limit across target dates and restarts. Default follows worker and provider capacity.",
    )
    scheduler_taiwan_intraday_repair_window_seconds: int = Field(default=300, ge=60)
    scheduler_taiwan_intraday_repair_interval_seconds: int = Field(default=2, ge=1)
    scheduler_taiwan_intraday_bar_interval_seconds: int = 300
    scheduler_taiwan_intraday_bar_max_symbols: int = Field(
        default=32,
        ge=1,
        description="Maximum submissions per scheduler poll, independent of the eligible universe.",
    )
    scheduler_taiwan_intraday_close_tail_max_symbols: int = Field(
        default=3,
        ge=1,
        le=20,
    )
    enable_taiwan_session_close_scheduler: bool = True
    enable_taiwan_price_map_snapshot_scheduler: bool = False
    enable_taiwan_mid_swing_research_scheduler: bool = True
    # Continue the same released-session checkpoint on verified market closures.
    taiwan_mid_swing_closed_day_continuation: bool = True
    taiwan_mid_swing_research_horizon_sessions: Annotated[Literal[20, 40], BeforeValidator(
        lambda value: int(value) if isinstance(value, str) else value)] = 20
    # Hypothetical paper sizing only, never a user's risk tolerance or an order.
    taiwan_mid_swing_research_risk_budget_twd: Decimal = Field(default=Decimal("12000"), gt=0, allow_inf_nan=False)
    taiwan_mid_swing_research_lot_size: Annotated[Literal[1, 1000], BeforeValidator(
        lambda value: int(value) if isinstance(value, str) else value)] = 1000
    taiwan_mid_swing_research_atr_multiple: Decimal = Field(default=Decimal("1"), ge=Decimal("0.5"), le=3, allow_inf_nan=False)
    taiwan_mid_swing_research_max_notional_twd: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    taiwan_mid_swing_research_entry_validity_sessions: int = Field(default=5, ge=1, le=20)
    enable_us_watchlist_research_scheduler: bool = True
    # CPU-only read-ahead. One keeps the same in-process evaluation path.
    taiwan_swing_research_score_workers: int = Field(default=4, ge=1)
    taiwan_swing_research_batch_size: Annotated[Literal[50, 100], BeforeValidator(
        lambda value: int(value) if isinstance(value, str) else value)] = 50
    taiwan_swing_research_interval_minutes: Annotated[Literal[5, 10], BeforeValidator(
        lambda value: int(value) if isinstance(value, str) else value)] = 5
    taiwan_swing_research_external_calls: int = Field(default=4, ge=0, le=4)
    # Reserve one stock's complete preparation in the existing history lane.
    taiwan_mid_swing_history_external_calls: int = Field(default=64, ge=1, le=64)
    taiwan_history_completion_time_budget_seconds: int = Field(default=600, ge=30, le=900)
    taiwan_swing_research_time_budget_seconds: int = Field(default=60, ge=15, le=120)
    taiwan_price_map_snapshot_stock_ids: str = ""
    taiwan_price_map_snapshot_timeframes: str = "daily"
    scheduler_taiwan_session_close_max_symbols: int = Field(
        default=32,
        ge=1,
        le=100,
    )
    enable_taiwan_futures_scheduler: bool = True
    taiwan_futures_quote_provider: str = "taifex_mis"
    scheduler_taiwan_futures_symbols: str = "TXF,MXF,TMF"
    scheduler_taiwan_futures_session: str = "auto"
    scheduler_taiwan_futures_interval_seconds: int = 30
    scheduler_taiwan_futures_failure_backoff_seconds: int = 300
    scheduler_taiwan_futures_success_event_interval_seconds: int = 300
    enable_taiwan_derivatives_scheduler: bool = True
    scheduler_taiwan_derivatives_refresh_time: str = "16:20"
    scheduler_taiwan_derivatives_refresh_day_of_week: str = "mon-fri"
    enable_us_market_scheduler: bool = False
    us_equity_relative_strength_benchmark: str = "SPY"
    scheduler_us_market_refresh_time: str = "06:30"
    scheduler_us_market_refresh_day_of_week: str = "tue-sat"
    scheduler_us_market_refresh_outputsize: str = "compact"
    scheduler_us_market_refresh_adjusted: bool = False
    scheduler_us_market_refresh_sleep_seconds: float = 12.0
    enable_us_intraday_materializer: bool = False
    enable_us_intraday_reconciliation: bool = False
    scheduler_us_intraday_reconciliation_symbols: str = ""
    scheduler_us_intraday_reconciliation_max_symbols: int | None = Field(default=None, ge=1)
    scheduler_us_intraday_reconciliation_max_external_calls: int | None = Field(default=None, ge=1)
    enable_us_dynamic_equity_materializer_universe: bool = False
    scheduler_us_intraday_materializer_symbols: str = "AAPL,TSM"
    scheduler_us_intraday_materializer_max_symbols: int = Field(default=2, ge=1)
    scheduler_us_active_equity_materializer_symbols: str = ""
    scheduler_us_active_equity_materializer_max_symbols: int = Field(
        default=2, ge=1
    )
    scheduler_us_active_equity_materializer_max_provider_calls: int = Field(
        default=2, ge=1, le=8
    )
    scheduler_us_active_equity_materializer_max_external_calls: int = Field(
        default=4, ge=1
    )
    scheduler_us_quote_materializer_interval_seconds: int = Field(
        default=60, ge=60, le=3600
    )
    scheduler_us_intraday_materializer_interval_seconds: int = Field(
        default=60, ge=60, le=3600
    )
    scheduler_us_intraday_materializer_bars: int = Field(
        default=960, ge=60, le=1000
    )
    scheduler_us_intraday_materializer_max_provider_calls: int = Field(
        default=3, ge=1, le=8
    )
    scheduler_us_intraday_materializer_max_external_calls: int = Field(
        default=4, ge=1
    )
    enable_us_index_quote_materializer: bool = False
    enable_us_index_intraday_materializer: bool = False
    scheduler_us_index_quote_symbols: str = "^GSPC,^SOX,^DJI,^IXIC,^NDX,^VIX"
    scheduler_us_index_quote_max_symbols: int = Field(default=6, ge=1, le=6)
    scheduler_us_index_quote_max_external_calls: int = Field(default=6, ge=1, le=12)
    scheduler_us_index_quote_batch_size: int = Field(default=2, ge=1, le=6)
    scheduler_us_index_intraday_materializer_interval_seconds: int = Field(
        default=120, ge=60, le=3600
    )
    scheduler_us_index_intraday_materializer_bars: int = Field(
        default=600, ge=60, le=1000
    )
    scheduler_us_index_intraday_max_external_calls: int = Field(
        default=6, ge=1, le=12
    )
    scheduler_us_index_intraday_batch_size: int = Field(default=2, ge=1, le=6)
    enable_us_quote_retention_scheduler: bool = False
    enable_us_source_health_snapshot_scheduler: bool = False
    scheduler_us_source_health_snapshot_interval_seconds: int = Field(
        default=300, ge=60, le=3600
    )
    us_quote_snapshot_retention_days: int = Field(default=30, ge=1, le=365)
    scheduler_us_quote_cleanup_max_rows: int = Field(
        default=10_000, ge=1, le=50_000
    )
    enable_us_priority_ohlc_scheduler: bool = True
    scheduler_us_priority_ohlc_interval_minutes: int = 30
    scheduler_us_priority_ohlc_continuation_interval_seconds: int = Field(default=60, ge=60)
    scheduler_us_priority_ohlc_startup_delay_seconds: int = 0
    scheduler_us_priority_ohlc_max_runtime_seconds: int | None = Field(default=None, gt=0)
    scheduler_us_priority_ohlc_max_symbols: int | None = Field(default=None, ge=1)
    scheduler_us_priority_ohlc_max_external_calls: int | None = Field(default=None, ge=1)
    scheduler_us_priority_ohlc_max_provider_attempts: int = Field(
        default=2,
        ge=1,
        le=2,
    )
    enable_us_index_data_repair_gate: bool = True
    scheduler_us_index_data_repair_interval_minutes: int = Field(
        default=30, ge=5, le=1440
    )
    scheduler_us_index_data_repair_startup_delay_seconds: int = Field(
        default=30, ge=0, le=3600
    )
    scheduler_us_index_data_repair_cooldown_seconds: int = Field(
        default=1800, ge=60, le=86400
    )
    scheduler_us_index_data_repair_max_attempts: int = Field(
        default=2, ge=1, le=5
    )
    scheduler_us_index_data_repair_manual_attention_backoff_seconds: int = Field(
        default=21600, ge=1800, le=604800
    )
    scheduler_us_index_data_repair_max_runtime_seconds: int = Field(
        default=600, ge=30, le=3600
    )
    scheduler_us_index_data_repair_daily_max_external_calls: int = Field(
        default=12, ge=1, le=12
    )
    scheduler_us_index_data_repair_quote_max_external_calls: int = Field(
        default=12, ge=1, le=12
    )
    enable_eod_coverage_scheduler: bool = True
    enable_market_refresh_priority: bool = False
    market_refresh_priority_ttl_seconds: int = Field(default=3600, ge=60, le=7200)
    scheduler_eod_coverage_markets: str = "TW,US"
    scheduler_eod_coverage_interval_minutes: int = 30
    scheduler_eod_coverage_us_max_symbols_per_run: int = 250
    scheduler_eod_coverage_us_max_runtime_seconds: int = 600
    scheduler_eod_coverage_us_sleep_seconds: float = 1.0
    scheduler_eod_coverage_us_max_consecutive_errors: int = 5
    scheduler_eod_coverage_error_backoff_seconds: int = 1800
    scheduler_eod_coverage_tw_error_backoff_seconds: int = Field(default=900, ge=900)
    enable_us_corporate_event_scheduler: bool = True
    scheduler_us_corporate_event_refresh_hours: int = 3
    us_corporate_event_http_timeout_seconds: int = 20
    us_corporate_event_cache_stale_hours: int = 6
    us_corporate_event_reminder_days: int = 7
    enable_jp_market_scheduler: bool = False
    scheduler_jp_market_refresh_time: str = "16:10"
    scheduler_jp_market_refresh_day_of_week: str = "mon-fri"
    scheduler_jp_market_refresh_outputsize: str = "compact"
    scheduler_jp_market_refresh_provider: str = "auto"
    scheduler_jp_market_refresh_include_fundamentals: bool = True
    scheduler_jp_market_refresh_sleep_seconds: float = 15.0
    enable_kr_market_scheduler: bool = False
    scheduler_kr_market_refresh_time: str = "16:20"
    scheduler_kr_market_refresh_day_of_week: str = "mon-fri"
    scheduler_kr_market_refresh_outputsize: str = "compact"
    scheduler_kr_market_refresh_provider: str = "auto"
    scheduler_kr_market_refresh_include_investors: bool = True
    scheduler_kr_market_refresh_include_fundamentals: bool = False
    scheduler_kr_market_refresh_sleep_seconds: float = 15.0
    enable_watchlist_radar_scheduler: bool = True
    scheduler_watchlist_radar_time: str = "15:45"
    scheduler_watchlist_radar_day_of_week: str = "mon-fri"
    scheduler_watchlist_radar_group_ids: str = ""
    scheduler_watchlist_radar_modes: str = "action"
    scheduler_watchlist_radar_include_children: bool = True
    scheduler_watchlist_radar_enabled_only: bool = True
    scheduler_watchlist_radar_max_results: int = 30
    scheduler_watchlist_radar_calculation_limit: int = 100
    scheduler_watchlist_radar_use_intraday: bool = True
    scheduler_watchlist_radar_intraday_limit: int = 30
    scheduler_watchlist_radar_evaluate_lookback_days: int = 10
    scheduler_watchlist_radar_require_daily_release: bool = True
    scheduler_watchlist_radar_reconcile_interval_minutes: int = Field(default=30, ge=1)
    cross_market_radar_display_enabled: bool = True
    cross_market_radar_materialize_enabled: bool = True

    discord_market_report_webhook_url: str | None = Field(default=None, repr=False, exclude=True)
    enable_discord_market_report_scheduler: bool = True
    scheduler_discord_market_report_preopen_time: str = Field(default="08:55", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    scheduler_discord_market_report_intraday_time: str = Field(default="10:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    scheduler_discord_market_report_postclose_time: str = Field(default="16:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    dispatch_smtp_host: str | None = None
    dispatch_smtp_port: int = 587
    dispatch_smtp_username: str | None = None
    dispatch_smtp_password: str | None = None
    dispatch_smtp_from_email: str | None = None
    dispatch_smtp_from_name: str = "Open Market Intelligence"
    dispatch_smtp_use_tls: bool = True
    dispatch_smtp_use_ssl: bool = False
    dispatch_smtp_timeout_seconds: int = 30
    enable_dispatch_scheduler: bool = True
    dispatch_scheduler_v2_enabled: bool = True
    scheduler_dispatch_tick_interval_seconds: int = 60
    scheduler_dispatch_claim_limit: int = 100
    scheduler_dispatch_reconcile_interval_seconds: int = 300
    scheduler_dispatch_stale_claim_minutes: int = 5
    scheduler_dispatch_default_misfire_grace_minutes: int = 15
    scheduler_dispatch_default_retry_interval_seconds: int = 300
    scheduler_dispatch_default_max_retries: int = 2
    scheduler_dispatch_default_readiness_deadline_minutes: int = 60

    finmind_token: str | None = None
    alphavantage_api_key: str | None = None
    twelve_data_api_key: str | None = None
    massive_api_key: str | None = None
    alpaca_api_key_id: str | None = None
    alpaca_api_secret_key: str | None = None
    fred_api_key: str | None = None
    enable_kgi_superpy_quote: bool = False
    enable_fugle_realtime: bool = False
    fugle_api_key: str | None = None
    fugle_websocket_url: str = (
        "wss://api.fugle.tw/marketdata/v1.0/stock/streaming"
    )
    fugle_active_stock: str = ""
    fugle_stream_stale_seconds: int = 75
    fugle_materialize_interval_seconds: int = 5
    fugle_reconnect_max_seconds: int = 30
    canonical_market_data_mode: Literal["off", "shadow", "compare"] = "off"
    us_canonical_market_data_mode: Literal[
        "off", "shadow", "compare", "canary", "on"
    ] | None = None
    us_canonical_shadow_symbols: str = ""
    us_canonical_canary_max_symbols: int = Field(default=5, ge=1, le=50)
    kgi_superpy_person_id: str | None = None
    kgi_superpy_password: str | None = None
    kgi_superpy_simulation: bool = False
    kgi_superpy_python: str | None = None
    kgi_superpy_tw_account: str | None = None
    kgi_superpy_us_account: str | None = None
    kgi_superpy_quote_stale_seconds: int = 180
    kgi_superpy_lease_ttl_seconds: int = 60
    kgi_superpy_idle_shutdown_seconds: int = 120
    kgi_superpy_start_timeout_seconds: float = 30.0
    kgi_superpy_command_timeout_seconds: float = 45.0
    kgi_api_key: str | None = None
    kgi_api_secret: str | None = None
    kgi_account: str | None = None
    kgi_cert_path: str | None = None
    kgi_api_base_url: str | None = None
    us_sec_user_agent: str = "Open Market Intelligence local research; set US_SEC_USER_AGENT"
    us_market_http_timeout_seconds: int = 30
    jp_market_http_timeout_seconds: int = 30
    jp_canonical_daily_mode: Literal["off", "shadow", "on"] = "off"
    kr_market_http_timeout_seconds: int = 30
    kr_canonical_daily_enabled: bool = False
    resource_market_http_timeout_seconds: int = 15
    jquants_api_base_url: str = "https://api.jquants.com/v2"
    jquants_api_key: str | None = None
    jquants_id_token: str | None = None
    jquants_refresh_token: str | None = None
    jquants_mail_address: str | None = None
    jquants_password: str | None = None
    jquants_id_token_cache_seconds: int = 82800
    opendart_api_base_url: str = "https://opendart.fss.or.kr/api"
    opendart_api_key: str | None = None
    crypto_market_http_timeout_seconds: int = 15
    crypto_market_ticker_stale_seconds: int = 15
    enable_crypto_market_auto_refresh: bool = True
    crypto_market_auto_refresh_loop_seconds: float = 1.0
    crypto_market_auto_refresh_min_interval_seconds: float = 5.0
    crypto_market_auto_refresh_ohlcv_limit: int = 10
    crypto_market_auto_refresh_ohlcv_bundle_seconds: float = 900.0
    enable_crypto_market_ws_collector: bool = True
    crypto_market_ws_enabled_providers: str = "bitopro,binance"
    crypto_market_ws_message_stale_seconds: int = 10
    crypto_market_ws_reconnect_initial_seconds: float = 1.0
    crypto_market_ws_reconnect_max_seconds: float = 30.0
    crypto_market_ws_order_book_depth: int = 5
    enable_crypto_market_ws_persistence: bool = True
    crypto_market_ws_persistence_flush_seconds: float = 1.0
    crypto_market_ws_persistence_max_pending_keys: int = 500
    enable_crypto_market_history: bool = True
    crypto_market_history_sample_seconds: int = 10
    crypto_market_derivatives_history_sample_seconds: int = 60
    crypto_market_spread_history_sample_seconds: int = 10
    bitopro_api_base_url: str = "https://api.bitopro.com/v3"
    bitopro_ws_base_url: str = "wss://stream.bitopro.com:443/ws"
    binance_spot_api_base_url: str = "https://api.binance.com"
    binance_spot_ws_base_url: str = "wss://stream.binance.com:9443"
    binance_futures_api_base_url: str = "https://fapi.binance.com"
    binance_futures_ws_base_url: str = "wss://fstream.binance.com"
    okx_api_base_url: str = "https://www.okx.com"
    okx_ws_public_url: str = "wss://ws.okx.com:8443/ws/v5/public"
    coingecko_api_base_url: str = "https://api.coingecko.com/api/v3"
    coingecko_api_key: str | None = None
    coingecko_api_key_header: str = "x-cg-demo-api-key"
    coinglass_api_base_url: str = "https://open-api-v4.coinglass.com"
    coinglass_api_key: str | None = None
    crypto_market_liquidation_heatmap_range: str = "24h"
    crypto_market_liquidation_fallback_exchange: str = "Binance"
    crypto_market_liquidation_min_amount: float = 10000.0
    enable_crypto_market_liquidation_local_fallback: bool = True
    crypto_market_long_short_ratio_period: str = "5m"
    crypto_market_long_short_ratio_limit: int = 30
    omi_http_trust_env: bool = False
    omi_atlas_shadow_enabled: bool = False
    omi_atlas_news_enabled: bool = False
    omi_atlas_api_base_url: str = "http://127.0.0.1:8790"
    omi_atlas_timeout_seconds: float = Field(default=1.5, ge=0.2, le=10.0)
    omi_atlas_stock_timeout_seconds: float = Field(default=5.0, ge=0.2, le=10.0)
    omi_us_atlas_timeout_seconds: float = Field(default=5.0, ge=0.2, le=10.0)
    omi_atlas_endpoint_mode: Literal["static", "discovery"] = "static"
    omi_atlas_endpoint_state_path: str = ""
    omi_atlas_endpoint_health_timeout_seconds: float = Field(default=0.5, ge=0.1, le=2.0)
    omi_atlas_endpoint_cache_ttl_seconds: float = Field(default=5.0, ge=0.0, le=60.0)
    omi_atlas_max_events: int = Field(default=5, ge=1, le=12)
    omi_atlas_max_evidence_per_event: int = Field(default=3, ge=1, le=5)
    omi_atlas_lookback_hours: int = Field(default=168, ge=1, le=720)
    openai_api_key: str | None = None
    openai_llm_api_key: str | None = None
    omi_openai_env_file: str | None = None
    openai_model: str = "gpt-5.4-mini"
    openai_responses_url: str = "https://api.openai.com/v1/responses"
    openai_timeout_seconds: int = 120
    openai_max_output_tokens: int = 1800
    omi_ai_allow_local_trust: bool = True
    omi_ai_trusted_client_hosts: str = "127.0.0.1,::1"
    omi_ai_trust_token: str | None = None

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", PROJECT_ROOT / ".env.runtime"),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    def cold_category_path(
        self, category: Literal["history", "fundamentals", "raw", "research", "backup", "reports"]
    ) -> Path:
        if category not in {"history", "fundamentals", "raw", "research", "backup", "reports"}:
            raise ValueError("Unknown cold storage category")
        root = self.omi_cold_storage_root
        if root is None or not root.is_absolute():
            raise ValueError("Absolute OMI_COLD_STORAGE_ROOT required")
        return root / category

    @model_validator(mode="after")
    def _bind_main_database(self):
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError
        try:
            url = make_url(self.database_url)
        except (ArgumentError, ValueError):
            raise ValueError("INVALID_MAIN_DATABASE_URL") from None
        # The local primary has a fail-closed release marker. Isolated fixtures
        # using their own DATABASE_URL must never inherit a live writer login.
        if (url.get_backend_name() == "sqlite" and url.database
                and Path(url.database).resolve() == DEFAULT_DB_PATH.resolve()):
            marker = DEFAULT_DB_PATH.parent / ".omi-primary-publication"
            freeze = marker.with_name(".omi-pg-freeze")
            if freeze.is_file() and not marker.is_file():
                raise RuntimeError("MAIN_DATABASE_CUTOVER_IN_PROGRESS")
            if marker.exists():
                from app.db.postgres_profile import load_profile
                expected = UUID(marker.read_text(encoding="ascii").strip())
                if freeze.is_file() and freeze.read_text(encoding="ascii").strip() != str(expected):
                    raise RuntimeError("MAIN_DATABASE_CUTOVER_ID_MISMATCH")
                publication, writer, maintenance = load_profile(marker.with_name(f".omi-{expected}.dpapi"))
                if publication != expected or self.postgres_publication_id not in (None, expected):
                    raise ValueError("POSTGRESQL_PROFILE_IDENTITY_MISMATCH")
                self.database_url = writer
                self.postgres_journal_maintenance_url = SecretStr(maintenance)
                self.postgres_publication_id = publication
                url = make_url(writer)
        if url.get_backend_name() == "postgresql" or self.postgres_publication_id is not None:
            if url.drivername != "postgresql+psycopg" or self.postgres_publication_id is None:
                raise ValueError("POSTGRESQL_PUBLICATION_CONFIGURATION_MISMATCH")
        elif packaged := os.environ.get("OMI_PACKAGED_SQLITE_PATH"):
            # Packaged SQLite lives under the launcher's per-user data root.
            # The explicit published PG path is read only by backend settings.
            if not Path(packaged).is_absolute():
                raise ValueError("PACKAGED_SQLITE_ABSOLUTE_PATH_REQUIRED")
            self.database_url = f"sqlite:///{Path(packaged).as_posix()}"
        # An isolated database may inherit the host dotenv but never its production HDD.
        if self.postgres_publication_id is None and self.omi_cold_storage_root == DEFAULT_COLD_STORAGE_ROOT:
            self.us_sec_13f_cold_enabled = False
        return self

    @property
    def effective_openai_api_key(self) -> str | None:
        direct_key = _clean_secret(self.openai_api_key)
        if direct_key:
            return direct_key

        alias_key = _clean_secret(self.openai_llm_api_key)
        if alias_key:
            return alias_key

        return _read_env_file_secret(
            self.omi_openai_env_file,
            ("OPENAI_API_KEY", "OPENAI_LLM_API_KEY"),
        )


settings = Settings()
