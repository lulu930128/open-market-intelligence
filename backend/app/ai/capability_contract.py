from __future__ import annotations

from app.ai import atlas_read_contract
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
from typing import Any

from app.ai import capability_resolution_registry, public_contract
from app.observability.provider_health import SOURCE_HEALTH_PROBLEM_STATUSES
from app.ai.projection_temporal import series_point_sort_key, series_point_time
from app.ai.market_context import taiwan_swing_research
from app.market.tw_workspace_research import project_technical_input_quality, project_technical_snapshot
from app.market.technical_read_contract import TechnicalReadScope, technical_read_parameter_schema


OUTPUT_MODES = {"evidence_only", "decision", "decision_with_evidence"}
REALTIME_POLICIES = {"cache_only", "prefer_live", "require_live"}
DIAGNOSTIC_SCOPES = {
    "capability_status",
    "data_freshness",
    "source_health",
}
MIN_RESPONSE_BYTES = 4_096
MAX_RESPONSE_BYTES = 1_048_576
MAX_CAPABILITY_LIMIT = 500
DEFAULT_RESPONSE_BYTES = {
    "summary": 16_384,
    "compact": 32_768,
    "standard": 131_072,
    "full": 524_288,
}
ADAPTIVE_RESPONSE_BYTE_CEILINGS = {
    # Summary is a presentation-density choice, not permission to discard the
    # canonical required core.  Optional payload still follows the normal
    # trimming path; only the minimum required envelope may adapt this far.
    "summary": 65_536,
    # Combined technical/price-map evidence can exceed 64 KiB even after all
    # optional context is removed. Adapt only the required core, still bounded.
    "compact": 131_072,
    "standard": 262_144,
    "full": 786_432,
}

READY_STATUSES = {
    "available",
    "current",
    "daily_close",
    "fresh",
    "historical",
    "latest_completed_session",
    "latest_session_close",
    "live",
    "ok",
    "official_close",
    "ready",
    "ready_empty",
    "session_final",
}
LIMITED_STATUSES = {
    "cached",
    "delayed",
    "partial",
    "pending",
    "resolving",
    "waiting",
}
NEUTRAL_STATUSES = {"not_applicable", "not_requested"}
EXECUTABLE_FILL_OPERATIONS = {
    "us.refresh_macro_series",
    "tw.refresh_index_intraday_bars",
    "market.index_summary_refresh",
    "tw.refresh_intraday_bars",
    "tw.refresh_daily_price",
    "tw.refresh_futures_daily",
    "tw.refresh_institutional",
    "tw.refresh_margin",
    "tw.refresh_broker_branch",
    "tw.refresh_shareholding",
    "tw.refresh_revenue",
    "tw.refresh_financials",
    "us.refresh_quote",
    "us.refresh_intraday_bars",
    "us.refresh_daily_price",
    "us.refresh_sec_facts",
    "us.refresh_insider_transactions",
    "jp.refresh_intraday_trend",
    "jp.refresh_daily_price",
    "kr.refresh_stock_intraday_trend",
    "kr.refresh_index_intraday_trend",
    "kr.refresh_daily_price",
    "kr.refresh_index_daily_price",
    "crypto.refresh_ticker",
    "crypto.refresh_ohlcv",
    "crypto.refresh_order_book",
    "crypto.refresh_derivatives",
}
FILL_OPERATION_PRODUCED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "tw.refresh_index_intraday_bars": ("intraday.bars",),
    "market.index_summary_refresh": ("market.volume_state",),
    "tw.refresh_intraday_bars": ("intraday.bars",),
    "tw.refresh_daily_price": ("daily.ohlcv",),
    "tw.refresh_futures_daily": ("daily.ohlcv",),
    "tw.refresh_institutional": ("chips.institutional",),
    "tw.refresh_margin": ("chips.margin",),
    "tw.refresh_broker_branch": ("broker_branch.summary",),
    "tw.refresh_shareholding": ("ownership.distribution",),
    "tw.refresh_revenue": ("fundamentals.revenue",),
    "tw.refresh_financials": ("fundamentals.financials",),
    "us.refresh_quote": ("quote.snapshot",),
    "us.refresh_intraday_bars": ("intraday.bars",),
    "us.refresh_daily_price": ("daily.ohlcv",),
    "us.refresh_sec_facts": ("fundamentals.financials",),
    "us.refresh_macro_series": ("macro.series", "macro.observations"),
    "us.refresh_insider_transactions": ("ownership.insider_transactions",),
    "jp.refresh_intraday_trend": ("quote.snapshot", "intraday.bars"),
    "jp.refresh_daily_price": ("daily.ohlcv",),
    "kr.refresh_stock_intraday_trend": ("intraday.bars",),
    "kr.refresh_index_intraday_trend": ("intraday.bars",),
    "kr.refresh_daily_price": ("daily.ohlcv",),
    "kr.refresh_index_daily_price": ("daily.ohlcv",),
    "crypto.refresh_ticker": ("quote.snapshot",),
    "crypto.refresh_ohlcv": ("intraday.bars", "daily.ohlcv"),
    "crypto.refresh_order_book": ("crypto.order_book",),
    "crypto.refresh_derivatives": ("crypto.derivatives",),
}
FILL_OPERATIONS_WRITING_CACHE = {
    "us.refresh_macro_series",
    "tw.refresh_index_intraday_bars",
    "market.index_summary_refresh",
    "tw.refresh_intraday_bars",
    "tw.refresh_daily_price",
    "tw.refresh_futures_daily",
    "tw.refresh_institutional",
    "tw.refresh_margin",
    "tw.refresh_broker_branch",
    "tw.refresh_shareholding",
    "tw.refresh_revenue",
    "tw.refresh_financials",
    "us.refresh_daily_price",
    "us.refresh_quote",
    "us.refresh_intraday_bars",
    "us.refresh_sec_facts",
    "us.refresh_insider_transactions",
    "jp.refresh_daily_price",
    "kr.refresh_stock_intraday_trend",
    "kr.refresh_index_intraday_trend",
    "kr.refresh_daily_price",
    "kr.refresh_index_daily_price",
    "crypto.refresh_ticker",
    "crypto.refresh_ohlcv",
    "crypto.refresh_order_book",
    "crypto.refresh_derivatives",
}


@dataclass(frozen=True)
class CapabilitySpec:
    capability_id: str
    domain: str | None
    slot: str | None
    scopes: tuple[str, ...]
    paths: tuple[str, ...]
    fields: tuple[str, ...]
    default_fields: tuple[str, ...]
    default_limit: int
    schema_version: str = "omi.capability.v1"
    market_schema_versions: tuple[tuple[str, str], ...] = ()
    market_scopes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    market_contracts: tuple[tuple[str, dict[str, Any]], ...] = ()
    compatibility_schema_versions: tuple[str, ...] = ()
    fill_operations: tuple[tuple[str, str], ...] = ()
    writes_cache: bool = False
    title: str = ""
    description: str = ""
    markets: tuple[str, ...] = ()
    parameter_schema: dict[str, Any] = field(default_factory=dict)
    frequency: str = "request"
    unit_semantics: str = "field_defined"
    event_time_basis: str = "capability_defined"
    deprecated: bool = False
    replacement_capabilities: tuple[str, ...] = ()
    side_effect_policy: str = "read_only"
    refresh_strategies: tuple[tuple[str, str], ...] = ()
    refresh_requires_market_open_scopes: tuple[str, ...] = ()

    def schema_version_for_market(self, market: str | None) -> str:
        return dict(self.market_schema_versions).get(str(market or "").upper(), self.schema_version)

    def as_public_dict(self, *, target_market: str | None = None) -> dict[str, Any]:
        payload = asdict(self)
        payload["title"] = self.title or self.capability_id
        payload["description"] = (
            self.description
            or f"Canonical OMI capability {self.capability_id}."
        )
        payload["parameter_schema"] = (
            dict(self.parameter_schema)
            if self.parameter_schema
            else {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }
        )
        payload["fill_operations"] = {
            scope: operation for scope, operation in self.fill_operations
        }
        payload["refresh_strategies"] = {
            scope: strategy for scope, strategy in self.refresh_strategies
        }
        if self.market_contracts:
            payload["market_contracts"] = dict(self.market_contracts)
            payload.update(payload["market_contracts"].get(str(target_market or "").upper(), {}))
        else:
            payload.pop("market_contracts")
        payload["schema_version"] = self.schema_version_for_market(target_market)
        return payload

    def fill_operation_for_scope(self, scope_type: str) -> str | None:
        return dict(self.fill_operations).get(scope_type)

    def refresh_strategy_for_scope(self, scope_type: str) -> str:
        explicit = dict(self.refresh_strategies).get(scope_type)
        if explicit:
            return explicit
        if self.fill_operation_for_scope(scope_type):
            return "granular_tool"
        if "scheduler_owned" in self.side_effect_policy:
            return "scheduler_owned"
        if "cache" in self.side_effect_policy:
            return "cache_only"
        return "derived"

    def refresh_requires_market_open_for_scope(self, scope_type: str) -> bool:
        return scope_type in self.refresh_requires_market_open_scopes


ALL_STOCK_SCOPES = ("stock", "us_stock", "jp_stock", "kr_stock")
ALL_MARKET_SCOPES = (
    "market",
    "tw_index",
    "tw_futures",
    "us_stock",
    "jp_index",
    "kr_index",
    "crypto_market",
)
ALL_INSTRUMENT_SCOPES = (
    *ALL_STOCK_SCOPES,
    "tw_index",
    "tw_futures",
    "jp_index",
    "kr_index",
    "crypto_asset",
    "resource_asset",
)


CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    *(CapabilitySpec(
        capability_id=capability, schema_version="omi.atlas.intelligence.v1", domain=None, slot=slot,
        scopes=atlas_read_contract.COMPANY_SCOPES.get(capability, atlas_read_contract.SCOPES),
        paths=("compact." + slot, "data." + slot),
        fields=atlas_read_contract.FIELDS, default_fields=atlas_read_contract.FIELDS, default_limit=10,
        title={"macro.official_releases": "Official releases and calendar", "news.changes": "Atlas change feed",
               "events.window": "Time-aligned Atlas events", "company.disclosures": "Official company disclosures",
               "company.filings": "SEC issuer filings", "company.disclosure_changes": "New and amended disclosure documents by first observation",
               "company.intelligence": "Company reports, meetings, guidance, relationships and news evidence"}[capability],
        frequency="atlas_scheduler_owned", side_effect_policy="read_only_local_service",
        parameter_schema={"type": "object", "properties": {
            key: atlas_read_contract.PARAMS[key] for key in atlas_read_contract.PARAM_KEYS[capability]
        }, "additionalProperties": False},
    ) for capability, (slot, _, _) in atlas_read_contract.READS.items()),
    CapabilitySpec(
        capability_id="target.identity",
        domain=None,
        slot="identity",
        scopes=("*",),
        paths=("target", "compact.target", "data.target"),
        fields=("type", "id", "label", "market", "exchange", "instrument_type"),
        default_fields=("type", "id", "label", "market", "exchange", "instrument_type"),
        default_limit=1,
    ),
    CapabilitySpec(
        capability_id="quote.snapshot",
        schema_version="omi.market.quote.snapshot.v1",
        compatibility_schema_versions=("tw.quote.snapshot.v2",),
        domain="quote",
        slot="quote",
        scopes=(*ALL_INSTRUMENT_SCOPES, "crypto_market"),
        paths=(
            "data.resolved_market_data.quote_snapshot",
            "compact.quote",
            "data.quote",
        ),
        fields=(
            "current_price",
            "kind",
            "status",
            "schema_version",
            "compatibility_schema_versions",
            "selected_source",
            "selected_event_at",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "limitations",
            "candidates",
            "quote",
            "price",
            "latest_price",
            "last_price",
            "price_available",
            "mid_price_estimate",
            "mid_price_estimate_source",
            "mid_price_estimate_usable",
            "last_trade_available",
            "last_trade_price",
            "last_trade_time",
            "last_trade_is_current_session",
            "last_trade_before_auction",
            "facts_usable_for_current_session",
            "fallback_quote",
            "fallback_used",
            "previous_close",
            "previous_close_trade_date",
            "market_phase",
            "capability_expectation",
            "source_status",
            "session_date_relation",
            "price_basis",
            "current_session_expected",
            "current_session_satisfied",
            "expected_trade_date",
            "event_trade_date",
            "provider_snapshot_freshness",
            "trade_recency",
            "trade_state",
            "change_reference_price",
            "change_reference_type",
            "change_reference_trade_date",
            "change_reference_source",
            "change_reference",
            "change_reference_provider",
            "change_reference_status",
            "change_reference_reason_code",
            "change_reference_applies_to_trade_date",
            "change_reference_authority",
            "change_reference_source_field",
            "change_reference_lineage",
            "change_reference_prior_close_lineage",
            "change_reference_calculation_eligible",
            "change_reference_display_usable",
            "change_reference_research_usable",
            "open_price",
            "high_price",
            "low_price",
            "change",
            "change_pct",
            "currency",
            "price_unit",
            "volume",
            "volume_unit",
            "volume_semantics",
            "volume_status",
            "canonical_volume_unit",
            "provider_volume_unit",
            "trade_value",
            "trade_value_unit",
            "trade_value_status",
            "trade_value_source",
            "total_volume_lots",
            "total_volume_contracts",
            "cumulative_volume_lots",
            "cumulative_volume_shares",
            "last_trade_volume_lots",
            "last_trade_volume_shares",
            "lot_size",
            "volume_scope",
            "cumulative_trade_value",
            "cumulative_trade_value_evidence",
            "volume_source",
            "volume_source_field",
            "provider_volume_available",
            "last_trade_volume_semantics",
            "last_trade_volume_source_field",
            "last_trade_volume_status",
            "official_daily_volume_shares",
            "official_daily_volume_trade_date",
            "official_daily_volume_source",
            "official_daily_volume_scope",
            "volume_reconciliation",
            "volume_decision_usable",
            "price_decision_usable",
            "volume_includes_odd_lot",
            "volume_includes_after_hours",
            "volume_includes_closing_auction",
            "bid",
            "ask",
            "best_bid_price",
            "best_bid_size_lots",
            "best_ask_price",
            "best_ask_size_lots",
            "spread",
            "spread_pct",
            "bid_levels",
            "ask_levels",
            "bid_depth",
            "ask_depth",
            "top5_bid_volume_lots",
            "top5_ask_volume_lots",
            "top5_imbalance",
            "depth_volume_unit",
            "depth_order_count_status",
            "trade_date",
            "quote_time",
            "quote_time_basis",
            "snapshot_time",
            "snapshot_time_basis",
            "provider_event_time",
            "event_time",
            "release_at",
            "fetched_at",
            "computed_at",
            "refresh_outcome",
            "received_at",
            "served_at",
            "event_age_seconds",
            "provider_delay_ms",
            "network_latency_ms",
            "source",
            "provider",
            "primary_provider",
            "selected_provider",
            "fallback_provider",
            "fallback_reason",
            "provider_attempts",
            "provider_attempts_by_capability",
            "source_grade",
            "cache_hit",
            "cache_written",
            "score_unit",
            "market_status",
            "session_phase",
            "presentation_trade_date",
            "presentation_session_state",
            "presentation_session_transition_at",
            "market_calendar_phase",
            "instrument_phase",
            "observation_reason_code",
            "observation_semantics",
            "actual_trade_occurred",
            "actual_trade_price_cached",
            "actual_trade_price_source",
            "actual_trade_price_as_of",
            "quote_semantics",
            "is_historical",
            "requested_trade_date",
            "regular_session_close",
            "regular_session_close_time",
            "regular_session_close_trade_date",
            "delivery_status",
            "is_live",
            "is_realtime",
            "is_current_session_quote",
            "is_latest_session_quote",
            "age_seconds",
            "quote_age_seconds",
            "latency_ms",
            "latency_ms_semantics",
            "depth_available",
            "depth_status",
            "auction_book_available",
            "auction_book_status",
            "auction_book_time",
            "auction_best_bid",
            "auction_best_ask",
            "auction_indicative_available",
            "indicative_match_available",
            "indicative_match_price",
            "indicative_match_volume_lots",
            "indicative_unmatched_buy_volume_lots",
            "indicative_unmatched_sell_volume_lots",
            "indicative_unmatched_status",
            "indicative_price_available",
            "indicative_price",
            "indicative_bid",
            "indicative_ask",
            "official_close_available",
            "official_close_status",
            "official_close_price",
            "official_close_trade_date",
            "official_close_source",
            "official_close_raw",
            "official_close_display",
            "official_close_precision",
            "official_vwap",
            "approx_vwap",
            "vwap_method",
            "vwap_confidence",
            "selected_candidate",
            "selection_reason",
            "quote_candidates",
            "freshness",
            "timezone",
        ),
        default_fields=(
            "current_price",
            "kind",
            "status",
            "schema_version",
            "compatibility_schema_versions",
            "selected_source",
            "selected_event_at",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "limitations",
            "candidates",
            "quote",
            "price",
            "latest_price",
            "last_price",
            "price_available",
            "mid_price_estimate",
            "mid_price_estimate_source",
            "mid_price_estimate_usable",
            "last_trade_available",
            "last_trade_price",
            "last_trade_time",
            "last_trade_is_current_session",
            "last_trade_before_auction",
            "facts_usable_for_current_session",
            "fallback_quote",
            "fallback_used",
            "previous_close",
            "market_phase",
            "capability_expectation",
            "source_status",
            "session_date_relation",
            "price_basis",
            "current_session_expected",
            "current_session_satisfied",
            "expected_trade_date",
            "event_trade_date",
            "provider_snapshot_freshness",
            "trade_recency",
            "trade_state",
            "change_reference_price",
            "change_reference_type",
            "change_reference_trade_date",
            "change_reference_source",
            "change_reference",
            "change_reference_provider",
            "change_reference_status",
            "change_reference_reason_code",
            "change_reference_applies_to_trade_date",
            "change_reference_authority",
            "change_reference_source_field",
            "change_reference_lineage",
            "change_reference_prior_close_lineage",
            "change_reference_calculation_eligible",
            "change_reference_display_usable",
            "change_reference_research_usable",
            "open_price",
            "high_price",
            "low_price",
            "change",
            "change_pct",
            "currency",
            "price_unit",
            "volume",
            "volume_unit",
            "volume_semantics",
            "volume_status",
            "canonical_volume_unit",
            "provider_volume_unit",
            "trade_value",
            "trade_value_unit",
            "trade_value_status",
            "trade_value_source",
            "total_volume_lots",
            "total_volume_contracts",
            "cumulative_volume_lots",
            "cumulative_volume_shares",
            "last_trade_volume_lots",
            "last_trade_volume_shares",
            "lot_size",
            "volume_scope",
            "cumulative_trade_value",
            "cumulative_trade_value_evidence",
            "volume_source",
            "volume_source_field",
            "provider_volume_available",
            "last_trade_volume_semantics",
            "last_trade_volume_source_field",
            "last_trade_volume_status",
            "official_daily_volume_shares",
            "official_daily_volume_trade_date",
            "official_daily_volume_source",
            "official_daily_volume_scope",
            "volume_reconciliation",
            "volume_decision_usable",
            "price_decision_usable",
            "bid",
            "ask",
            "best_bid_price",
            "best_ask_price",
            "spread",
            "bid_levels",
            "ask_levels",
            "bid_depth",
            "ask_depth",
            "top5_bid_volume_lots",
            "top5_ask_volume_lots",
            "top5_imbalance",
            "depth_volume_unit",
            "depth_order_count_status",
            "trade_date",
            "quote_time",
            "quote_time_basis",
            "snapshot_time",
            "snapshot_time_basis",
            "provider_event_time",
            "event_time",
            "release_at",
            "fetched_at",
            "computed_at",
            "received_at",
            "served_at",
            "event_age_seconds",
            "provider_delay_ms",
            "network_latency_ms",
            "source",
            "provider",
            "primary_provider",
            "selected_provider",
            "fallback_provider",
            "fallback_reason",
            "provider_attempts",
            "provider_attempts_by_capability",
            "source_grade",
            "cache_hit",
            "cache_written",
            "score_unit",
            "market_status",
            "session_phase",
            "presentation_trade_date",
            "presentation_session_state",
            "presentation_session_transition_at",
            "market_calendar_phase",
            "instrument_phase",
            "observation_reason_code",
            "observation_semantics",
            "actual_trade_occurred",
            "actual_trade_price_cached",
            "actual_trade_price_source",
            "actual_trade_price_as_of",
            "quote_semantics",
            "is_historical",
            "requested_trade_date",
            "regular_session_close",
            "regular_session_close_time",
            "regular_session_close_trade_date",
            "delivery_status",
            "is_live",
            "is_realtime",
            "is_current_session_quote",
            "is_latest_session_quote",
            "quote_age_seconds",
            "latency_ms",
            "latency_ms_semantics",
            "depth_available",
            "depth_status",
            "auction_book_available",
            "auction_book_status",
            "auction_book_time",
            "auction_best_bid",
            "auction_best_ask",
            "auction_indicative_available",
            "indicative_match_available",
            "indicative_match_price",
            "indicative_match_volume_lots",
            "indicative_unmatched_buy_volume_lots",
            "indicative_unmatched_sell_volume_lots",
            "indicative_unmatched_status",
            "indicative_price_available",
            "indicative_price",
            "indicative_bid",
            "indicative_ask",
            "official_close_available",
            "official_close_status",
            "official_close_price",
            "official_close_trade_date",
            "official_close_source",
            "official_close_raw",
            "official_close_display",
            "official_close_precision",
            "official_vwap",
            "approx_vwap",
            "vwap_method",
            "vwap_confidence",
            "selected_candidate",
            "selection_reason",
            "quote_candidates",
            "freshness",
            "timezone",
        ),
        default_limit=5,
        fill_operations=(
            ("us_stock", "us.refresh_quote"),
            ("jp_stock", "jp.refresh_intraday_trend"),
            ("jp_index", "jp.refresh_intraday_trend"),
            ("crypto_asset", "crypto.refresh_ticker"),
        ),
        refresh_strategies=(("stock", "reader_fetch"),),
        refresh_requires_market_open_scopes=("stock",),
    ),
    CapabilitySpec(
        capability_id="quote.order_book",
        domain="quote",
        slot="quote_order_book",
        scopes=("stock",),
        paths=(
            "compact.quote.components.order_book",
            "data.quote.components.order_book",
        ),
        fields=(
            "change_reference",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "kind",
            "status",
            "available",
            "live_available",
            "snapshot_available",
            "snapshot_status",
            "snapshot_semantics",
            "snapshot_trade_date",
            "snapshot_session",
            "snapshot_decision_usable",
            "best_bid_price",
            "best_bid_size_lots",
            "best_ask_price",
            "best_ask_size_lots",
            "spread",
            "spread_pct",
            "bid_levels",
            "ask_levels",
            "top5_bid_volume_lots",
            "top5_ask_volume_lots",
            "top5_imbalance",
            "volume_unit",
            "order_count_status",
            "snapshot_time",
            "snapshot_time_basis",
            "provider_event_time",
            "fetched_at",
            "latency_ms",
            "provider",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_fields=(
            "change_reference",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "status",
            "available",
            "live_available",
            "snapshot_available",
            "snapshot_status",
            "snapshot_semantics",
            "snapshot_trade_date",
            "snapshot_session",
            "snapshot_decision_usable",
            "best_bid_price",
            "best_bid_size_lots",
            "best_ask_price",
            "best_ask_size_lots",
            "spread",
            "spread_pct",
            "bid_levels",
            "ask_levels",
            "top5_bid_volume_lots",
            "top5_ask_volume_lots",
            "top5_imbalance",
            "volume_unit",
            "order_count_status",
            "snapshot_time",
            "provider_event_time",
            "latency_ms",
            "provider",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_limit=5,
        refresh_strategies=(("stock", "reader_fetch"),),
        refresh_requires_market_open_scopes=("stock",),
        title="Taiwan quote order book",
        description=(
            "Taiwan five-level order book with provider event time, latency, "
            "spread, and top-five imbalance. Last-trade availability is not "
            "required for this component to be current."
        ),
        markets=("TW",),
        frequency="intraday",
        unit_semantics="prices_and_lots",
        event_time_basis="provider_event_time",
    ),
    CapabilitySpec(
        capability_id="quote.auction",
        domain="quote",
        slot="quote_auction",
        scopes=("stock", "tw_index"),
        paths=(
            "compact.quote.components.auction",
            "data.quote.components.auction",
        ),
        fields=(
            "historical_capture",
            "change_reference",
            "kind",
            "status",
            "available",
            "applicability_status",
            "availability_status",
            "unavailable_reason_code",
            "market_session_status",
            "refresh_possible_now",
            "refresh_recommended",
            "session_phase",
            "market_calendar_phase",
            "instrument_phase",
            "observation_reason_code",
            "auction_time",
            "best_bid",
            "best_ask",
            "indicative_available",
            "indicative_match_available",
            "indicative_match_price",
            "indicative_match_volume_lots",
            "unmatched_buy_volume_lots",
            "unmatched_sell_volume_lots",
            "unmatched_status",
            "trading_mode",
            "analysis_basis",
            "batch_interval_minutes",
            "next_batch_time",
            "provider_event_time",
            "latency_ms",
            "provider",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_fields=(
            "historical_capture",
            "change_reference",
            "status",
            "available",
            "applicability_status",
            "availability_status",
            "unavailable_reason_code",
            "market_session_status",
            "refresh_possible_now",
            "refresh_recommended",
            "session_phase",
            "market_calendar_phase",
            "instrument_phase",
            "observation_reason_code",
            "auction_time",
            "best_bid",
            "best_ask",
            "indicative_available",
            "indicative_match_available",
            "indicative_match_price",
            "indicative_match_volume_lots",
            "unmatched_buy_volume_lots",
            "unmatched_sell_volume_lots",
            "unmatched_status",
            "trading_mode",
            "analysis_basis",
            "batch_interval_minutes",
            "next_batch_time",
            "provider_event_time",
            "latency_ms",
            "provider",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_limit=5,
        refresh_strategies=(("stock", "reader_fetch"),),
        refresh_requires_market_open_scopes=("stock",),
        title="Taiwan quote auction state",
        description=(
            "Taiwan pre-open, closing, or disposition batch-auction state. "
            "An auction book can be current while the last trade is unavailable."
        ),
        markets=("TW",),
        frequency="intraday",
        unit_semantics="prices_lots_and_minutes",
        event_time_basis="provider_event_time",
    ),
    CapabilitySpec(
        capability_id="quote.session_close",
        schema_version="omi.market.tw_session_close.v1",
        domain="quote",
        slot="quote_session_close",
        scopes=("stock",),
        paths=(
            "compact.quote.components.session_close",
            "data.quote.components.session_close",
        ),
        fields=(
            "change_reference",
            "kind",
            "status",
            "available",
            "price",
            "candidate_price",
            "closing_match_volume_shares",
            "closing_match_volume_lots",
            "closing_match_volume_semantics",
            "closing_match_volume_source_field",
            "session_cumulative_volume_shares",
            "session_cumulative_volume_lots",
            "session_cumulative_volume_trade_date",
            "session_cumulative_volume_event_time",
            "session_cumulative_volume_semantics",
            "session_cumulative_volume_source_field",
            "volume_available",
            "volume_status",
            "volume_provider",
            "volume_source",
            "volume_event_time",
            "volume_scope",
            "volume_decision_usable",
            "trade_date",
            "event_time",
            "event_time_basis",
            "confirmed_at",
            "confirmation_time_basis",
            "provider",
            "source",
            "authority",
            "authority_class",
            "finalization",
            "official_daily",
            "session",
            "freshness",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "reconciliation_status",
            "official_close_price",
            "official_close_trade_date",
            "lineage",
            "resolved_health",
            "dataset_health",
            "limitations",
        ),
        default_fields=(
            "change_reference",
            "status",
            "available",
            "price",
            "closing_match_volume_shares",
            "closing_match_volume_lots",
            "session_cumulative_volume_shares",
            "session_cumulative_volume_lots",
            "session_cumulative_volume_trade_date",
            "session_cumulative_volume_event_time",
            "volume_available",
            "volume_status",
            "volume_provider",
            "volume_source",
            "volume_event_time",
            "volume_scope",
            "volume_decision_usable",
            "trade_date",
            "event_time",
            "confirmed_at",
            "provider",
            "source",
            "authority",
            "finalization",
            "official_daily",
            "freshness",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "reconciliation_status",
            "limitations",
        ),
        default_limit=1,
        refresh_strategies=(("stock", "reader_fetch"),),
        title="Taiwan completed session close",
        description=(
            "Completed Taiwan cash-equity session close confirmed from "
            "current-session exchange evidence before official daily EOD "
            "publication. It never implies official-daily finalization."
        ),
        markets=("TW",),
        frequency="session_boundary",
        unit_semantics="security_price",
        event_time_basis="provider_event_time",
    ),
    CapabilitySpec(
        capability_id="quote.official_close",
        domain="quote",
        slot="quote_official_close",
        scopes=("stock", "tw_index"),
        paths=(
            "compact.quote.components.official_close",
            "data.quote.components.official_close",
        ),
        fields=(
            "change_reference",
            "kind",
            "status",
            "available",
            "price",
            "trade_date",
            "source",
            "raw",
            "display",
            "precision",
            "quote_semantics",
            "delivery_status",
            "freshness",
        ),
        default_fields=(
            "change_reference",
            "status",
            "available",
            "price",
            "trade_date",
            "source",
            "raw",
            "display",
            "precision",
            "quote_semantics",
            "delivery_status",
            "freshness",
        ),
        default_limit=1,
        refresh_strategies=(("stock", "reader_fetch"),),
        title="Taiwan official close",
        description=(
            "Confirmed Taiwan stock or index close with explicit availability, "
            "source, display precision, and completed-session date semantics."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="index_or_security_price",
        event_time_basis="taiwan_completed_trade_date",
    ),
    CapabilitySpec(
        capability_id="intraday.bars",
        schema_version="omi.market.bars.v1",
        compatibility_schema_versions=("tw.intraday.bars.v2",),
        domain="intraday",
        slot="intraday",
        scopes=(*ALL_INSTRUMENT_SCOPES, "market", "crypto_market"),
        paths=(
            "data.resolved_market_data.intraday_bars",
            "compact.intraday_bars",
            "compact.index_intraday",
            "compact.intraday_chart",
            "data.intraday_bars",
            "data.index_intraday",
            "compact.intraday",
            "data.intraday",
            "data.ohlcv",
        ),
        fields=(
            "as_of",
            "enabled",
            "kind",
            "schema_version",
            "compatibility_schema_versions",
            "selected_provider",
            "selected_source",
            "selected_event_at",
            "selection_reason",
            "facts_usable",
            "research_usable",
            "limitations",
            "candidates",
            "available_bar_count",
            "payload_level",
            "date",
            "interval",
            "requested_interval",
            "source_interval",
            "effective_interval",
            "interval_status",
            "sampling_mode",
            "original_point_count",
            "session",
            "session_scope",
            "requested_trade_date",
            "session_coverage",
            "series_coverage",
            "coverage_status",
            "is_partial",
            "trade_date",
            "expected_trade_date",
            "materialization_state",
            "is_historical",
            "session_phase",
            "market_phase",
            "capability_expectation",
            "current_source_status",
            "bar_source_status",
            "source_status",
            "change_reference_price",
            "change_reference_type",
            "change_reference_trade_date",
            "change_reference_source",
            "change_reference",
            "change_reference_provider",
            "change_reference_status",
            "change_reference_reason_code",
            "change_reference_applies_to_trade_date",
            "change_reference_authority",
            "change_reference_source_field",
            "change_reference_lineage",
            "change_reference_prior_close_lineage",
            "change_reference_calculation_eligible",
            "change_reference_display_usable",
            "change_reference_research_usable",
            "market_status",
            "official_close_status",
            "delivery_status",
            "is_current_session",
            "point_count",
            "returned_point_count",
            "truncated",
            "bar_limit",
            "index_ids",
            "indices",
            "points",
            "bars",
            "latest_point",
            "series",
            "bar_time",
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "base_volume",
            "base_volume_unit",
            "volume_unit",
            "volume_contracts",
            "volume_event_time",
            "cumulative_volume",
            "cumulative_volume_unit",
            "cumulative_volume_contracts",
            "lot_size",
            "trade_value_unit",
            "quote_volume",
            "quote_volume_unit",
            "currency",
            "price_unit",
            "event_time",
            "fetched_at",
            "received_at",
            "source",
            "provider",
            "freshness",
            "warnings",
            "continuity",
            "volume_semantics",
            "volume_status",
            "volume_shares",
            "volume_lots",
            "canonical_volume_unit",
            "provider_volume_unit",
            "volume_conversion",
            "volume_scope",
            "bar_volume_sum_shares",
            "bar_volume_sum_lots",
            "bar_volume_trade_date",
            "bar_volume_latest_time",
            "bar_volume_scope",
            "bar_volume_provider",
            "window_volume_sum_shares",
            "window_volume_sum_lots",
            "window_volume_scope",
            "window_trade_date_count",
            "closing_match_volume_shares",
            "closing_match_volume_lots",
            "closing_match_volume_source",
            "closing_match_volume_source_field",
            "closing_match_volume_event_time",
            "session_cumulative_volume_shares",
            "session_cumulative_volume_lots",
            "session_cumulative_volume_trade_date",
            "session_cumulative_volume_source",
            "session_cumulative_volume_source_field",
            "session_cumulative_volume_event_time",
            "session_cumulative_volume_status",
            "cumulative_volume_shares",
            "cumulative_volume_lots",
            "cumulative_volume_trade_date",
            "cumulative_volume_source",
            "cumulative_volume_source_field",
            "cumulative_volume_event_time",
            "cumulative_volume_status",
            "unallocated_volume_shares",
            "unallocated_volume_lots",
            "volume_reconciliation",
            "cumulative_trade_value",
            "window_trade_value",
            "trade_value_coverage",
            "available_cumulative_trade_value",
            "estimated_cumulative_trade_value",
            "trade_value_status",
            "official_vwap",
            "approx_vwap",
            "vwap_method",
            "vwap_confidence",
            "vwap_volume_scope",
            "bar_close_time",
            "elapsed_seconds",
            "finalized",
            "bar_type",
            "synthetic",
            "indicator_eligible",
            "market_event",
            "source_event_type",
            "gap_reason",
            "partial_bar_count",
            "indicator_eligible_point_count",
            "bar_classification_policy",
            "indicator_policy",
            "partial_bar_policy",
            "aggregation_method",
            "source_point_count",
            "aggregated_point_count",
            "expected_point_count",
            "cache_status",
            "presentation_events",
            "display_event_count",
            "read_diagnostics",
            "cache_hit",
            "cache_trade_date",
            "cache_latest_time",
            "cached_count",
            "refreshed_count",
            "fallback_used",
            "market_events",
            "sessions",
            "sort_order",
        ),
        default_fields=(
            "as_of",
            "enabled",
            "kind",
            "schema_version",
            "compatibility_schema_versions",
            "selected_provider",
            "selected_source",
            "selected_event_at",
            "selection_reason",
            "facts_usable",
            "research_usable",
            "limitations",
            "candidates",
            "available_bar_count",
            "payload_level",
            "interval",
            "requested_interval",
            "source_interval",
            "effective_interval",
            "interval_status",
            "sampling_mode",
            "original_point_count",
            "session",
            "session_scope",
            "requested_trade_date",
            "session_coverage",
            "series_coverage",
            "coverage_status",
            "is_partial",
            "trade_date",
            "expected_trade_date",
            "materialization_state",
            "is_historical",
            "session_phase",
            "market_phase",
            "capability_expectation",
            "current_source_status",
            "bar_source_status",
            "source_status",
            "change_reference_price",
            "change_reference_type",
            "change_reference_trade_date",
            "change_reference_source",
            "change_reference",
            "change_reference_provider",
            "change_reference_status",
            "change_reference_reason_code",
            "change_reference_applies_to_trade_date",
            "change_reference_authority",
            "change_reference_source_field",
            "change_reference_lineage",
            "change_reference_prior_close_lineage",
            "change_reference_calculation_eligible",
            "change_reference_display_usable",
            "change_reference_research_usable",
            "market_status",
            "official_close_status",
            "delivery_status",
            "is_current_session",
            "point_count",
            "returned_point_count",
            "truncated",
            "bar_limit",
            "index_ids",
            "indices",
            "points",
            "bars",
            "latest_point",
            "bar_time",
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "base_volume",
            "base_volume_unit",
            "volume_unit",
            "volume_contracts",
            "volume_event_time",
            "cumulative_volume",
            "cumulative_volume_unit",
            "cumulative_volume_contracts",
            "lot_size",
            "trade_value_unit",
            "quote_volume",
            "quote_volume_unit",
            "currency",
            "price_unit",
            "event_time",
            "fetched_at",
            "received_at",
            "source",
            "provider",
            "freshness",
            "warnings",
            "continuity",
            "volume_semantics",
            "volume_status",
            "canonical_volume_unit",
            "provider_volume_unit",
            "volume_conversion",
            "volume_scope",
            "bar_volume_sum_shares",
            "bar_volume_sum_lots",
            "bar_volume_trade_date",
            "bar_volume_latest_time",
            "bar_volume_scope",
            "bar_volume_provider",
            "window_volume_sum_shares",
            "window_volume_sum_lots",
            "window_volume_scope",
            "window_trade_date_count",
            "closing_match_volume_shares",
            "closing_match_volume_lots",
            "closing_match_volume_source",
            "closing_match_volume_source_field",
            "closing_match_volume_event_time",
            "session_cumulative_volume_shares",
            "session_cumulative_volume_lots",
            "session_cumulative_volume_trade_date",
            "session_cumulative_volume_source",
            "session_cumulative_volume_source_field",
            "session_cumulative_volume_event_time",
            "session_cumulative_volume_status",
            "cumulative_volume_shares",
            "cumulative_volume_lots",
            "cumulative_volume_trade_date",
            "cumulative_volume_source",
            "cumulative_volume_source_field",
            "cumulative_volume_event_time",
            "cumulative_volume_status",
            "unallocated_volume_shares",
            "unallocated_volume_lots",
            "volume_reconciliation",
            "cumulative_trade_value",
            "window_trade_value",
            "trade_value_coverage",
            "available_cumulative_trade_value",
            "estimated_cumulative_trade_value",
            "trade_value_status",
            "official_vwap",
            "approx_vwap",
            "vwap_method",
            "vwap_confidence",
            "vwap_volume_scope",
            "bar_type",
            "synthetic",
            "indicator_eligible",
            "market_event",
            "source_event_type",
            "gap_reason",
            "partial_bar_count",
            "indicator_eligible_point_count",
            "bar_classification_policy",
            "indicator_policy",
            "partial_bar_policy",
            "aggregation_method",
            "source_point_count",
            "aggregated_point_count",
            "cache_status",
            "presentation_events",
            "display_event_count",
            "read_diagnostics",
            "cache_hit",
            "cache_trade_date",
            "cache_latest_time",
            "fallback_used",
            "market_events",
            "sessions",
            "sort_order",
        ),
        default_limit=20,
        fill_operations=(
            ("stock", "tw.refresh_intraday_bars"),
            ("tw_index", "tw.refresh_index_intraday_bars"),
            ("us_stock", "us.refresh_intraday_bars"),
            ("jp_stock", "jp.refresh_intraday_trend"),
            ("jp_index", "jp.refresh_intraday_trend"),
            ("kr_stock", "kr.refresh_stock_intraday_trend"),
            ("kr_index", "kr.refresh_index_intraday_trend"),
            ("crypto_asset", "crypto.refresh_ohlcv"),
        ),
        refresh_requires_market_open_scopes=("stock",),
    ),
    CapabilitySpec(
        capability_id="daily.ohlcv",
        domain="chart",
        slot="daily_chart",
        scopes=ALL_INSTRUMENT_SCOPES,
        paths=(
            "data.resolved_market_data.daily_ohlcv",
            "compact.chart",
            "data.chart",
            "compact.daily_chart",
            "data.daily",
            "data.daily_prices",
            "data.ohlcv",
        ),
        fields=(
            "as_of",
            "kind",
            "schema_version",
            "compatibility_schema_versions",
            "status",
            "expected_trade_date",
            "latest_trade_date",
            "freshness_status",
            "coverage_status",
            "missing_dates",
            "price_basis",
            "venue_scope_verified",
            "listing_venue",
            "listing_board",
            "is_current",
            "selected_provider",
            "selected_source",
            "selected_session",
            "selected_event_at",
            "fallback_used",
            "selection_reason",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "usability_status",
            "refresh_recommended",
            "limitations",
            "candidates",
            "available_bar_count",
            "requested_bar_count",
            "interval",
            "latest_data_date",
            "latest_finalized_data_date",
            "release_status",
            "trading_scope",
            "official_final",
            "expected_data_date",
            "point_count",
            "returned_bar_count",
            "returned_point_count",
            "truncated",
            "points",
            "bars",
            "bars_legacy_count",
            "deprecated_fields",
            "bar_time",
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "base_volume",
            "base_volume_unit",
            "volume_unit",
            "lot_size",
            "trade_value_unit",
            "quote_volume",
            "quote_volume_unit",
            "volume_semantics",
            "volume_status",
            "volume_applicability",
            "identity_source",
            "currency",
            "price_unit",
            "event_time",
            "fetched_at",
            "received_at",
            "source",
            "provider",
            "freshness",
        ),
        default_fields=(
            "as_of",
            "kind",
            "schema_version",
            "compatibility_schema_versions",
            "status",
            "expected_trade_date",
            "latest_trade_date",
            "freshness_status",
            "coverage_status",
            "missing_dates",
            "price_basis",
            "venue_scope_verified",
            "listing_venue",
            "listing_board",
            "is_current",
            "selected_provider",
            "selected_source",
            "selected_session",
            "selected_event_at",
            "fallback_used",
            "selection_reason",
            "facts_usable",
            "research_usable",
            "decision_usable",
            "usability_status",
            "refresh_recommended",
            "limitations",
            "candidates",
            "available_bar_count",
            "requested_bar_count",
            "interval",
            "latest_data_date",
            "latest_finalized_data_date",
            "release_status",
            "trading_scope",
            "official_final",
            "expected_data_date",
            "point_count",
            "returned_bar_count",
            "returned_point_count",
            "truncated",
            "points",
            "bars",
            "bars_legacy_count",
            "deprecated_fields",
            "bar_time",
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "base_volume",
            "base_volume_unit",
            "volume_unit",
            "lot_size",
            "trade_value_unit",
            "quote_volume",
            "quote_volume_unit",
            "volume_semantics",
            "volume_status",
            "volume_applicability",
            "identity_source",
            "event_time",
            "fetched_at",
            "received_at",
            "source",
            "provider",
            "freshness",
        ),
        default_limit=30,
        fill_operations=(
            ("stock", "tw.refresh_daily_price"),
            ("tw_futures", "tw.refresh_futures_daily"),
            ("us_stock", "us.refresh_daily_price"),
            ("jp_stock", "jp.refresh_daily_price"),
            ("jp_index", "jp.refresh_daily_price"),
            ("kr_stock", "kr.refresh_daily_price"),
            ("kr_index", "kr.refresh_index_daily_price"),
            ("crypto_asset", "crypto.refresh_ohlcv"),
        ),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="technical.structure",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock", "tw_index", "tw_futures"),
        markets=("TW", "US"),
        paths=(
            "data.resolved_research.technical_structure",
            "compact.technical_advanced.structure_v2",
            "data.technical_advanced.structure_v2",
            "data.technical_evidence.structure_v2",
            "compact.technical",
            "compact.analysis",
            "data.technical",
            "data.analysis",
            "data.technical_report",
        ),
        fields=(
            "analysis",
            "as_of",
            "requested_trade_date",
            "temporal_semantics",
            "request_status",
            "trade_date",
            "latest_price",
            "current_price",
            "price_context",
            "daily_indicator_time",
            "intraday_overlay",
            "reports",
            "selected_horizon",
            "effective_horizon",
            "selected_score",
            "selected_title",
            "composite_score_title",
            "selected_summary",
            "selected_confidence",
            "today_state",
            "historical_structure",
            "composite_state",
            "fallback_reason",
            "technical_price_basis",
            "price_basis",
            "bid_ask_price_used",
            "scores",
            "levels",
            "support",
            "resistance",
            "trend",
            "momentum",
            "volume",
            "freshness",
            "source",
            "provider",
            "currency",
            "price_unit",
            "score_unit",
            "score_contracts",
            "contract_version",
            "advanced_shadow",
            "kind",
            "schema_version",
            "algorithm_version",
            "market",
            "symbol",
            "timeframe",
            "status",
            "trend_state",
            "breakout_state",
            "current_state",
            "metrics",
            "invalidation",
            "counter_evidence",
            "limitations",
            "quality",
            "input_quality",
            "lineage",
            "decision_usable",
            "quality_projection",
            "decision_snapshot",
            "current_period",
            "momentum_confirmation",
            "volatility_context",
            "breakout_context",
            "swing_context",
            "fibonacci_context",
            "cost_context",
            "relative_strength",
            "scenarios",
            "corporate_action",
            "warnings",
        ),
        default_fields=(
            "analysis",
            "as_of",
            "requested_trade_date",
            "temporal_semantics",
            "request_status",
            "trade_date",
            "latest_price",
            "current_price",
            "price_context",
            "daily_indicator_time",
            "intraday_overlay",
            "selected_horizon",
            "effective_horizon",
            "selected_score",
            "selected_title",
            "composite_score_title",
            "selected_summary",
            "selected_confidence",
            "today_state",
            "historical_structure",
            "composite_state",
            "fallback_reason",
            "technical_price_basis",
            "price_basis",
            "bid_ask_price_used",
            "levels",
            "reports",
            "freshness",
            "source",
            "provider",
            "currency",
            "price_unit",
            "score_unit",
            "score_contracts",
            "contract_version",
            "advanced_shadow",
            "kind",
            "schema_version",
            "algorithm_version",
            "market",
            "symbol",
            "timeframe",
            "status",
            "trend_state",
            "breakout_state",
            "current_state",
            "metrics",
            "invalidation",
            "counter_evidence",
            "limitations",
            "quality",
            "input_quality",
            "lineage",
            "decision_usable",
            "quality_projection",
            "decision_snapshot",
            "current_period",
            "momentum_confirmation",
            "volatility_context",
            "breakout_context",
            "swing_context",
            "fibonacci_context",
            "cost_context",
            "relative_strength",
            "scenarios",
            "corporate_action",
            "warnings",
        ),
        default_limit=20,
        schema_version="omi.research.technical.structure.v1",
        frequency="daily",
        event_time_basis="latest_resolved_completed_market_period",
        unit_semantics="market_currency_price_shares_volume_percent_oscillators",
        title="Technical structure snapshot",
        description="Provider-neutral technical structure with explicit data usability, price basis, lineage, and market-specific profile.",
        parameter_schema=technical_read_parameter_schema(),
    ),
    CapabilitySpec(
        capability_id="technical.indicators",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock", "tw_index"),
        markets=("TW", "US"),
        paths=(
            "data.resolved_research.technical_indicators",
            "compact.technical_indicators",
            "data.technical_indicators",
            "data.technical_evidence.indicators",
        ),
        fields=(
            "projection_version", "read_scope", "read_page", "shared_evidence", "detail_read", "parameter_contract",
            "kind",
            "schema_version",
            "status",
            "stock_id",
            "decision_usable",
            "quality_projection",
            "bar_series_fingerprint",
            "bar_series_revision",
            "technical_revision",
            "as_of",
            "requested_trade_date",
            "temporal_semantics",
            "request_status",
            "price_basis",
            "currency",
            "price_unit",
            "methods",
            "timeframes",
            "corporate_action",
            "corporate_action_coverage_by_timeframe",
            "freshness",
            "missing",
            "warnings",
            "source_refs",
            "algorithm_version",
            "market",
            "symbol",
            "timeframe",
            "bar_count",
            "profile",
            "warmup",
            "period_completeness",
            "current",
            "quality",
            "input_quality",
            "lineage",
        ),
        default_fields=(
            "projection_version", "read_scope", "read_page", "shared_evidence", "detail_read", "parameter_contract",
            "schema_version",
            "status",
            "stock_id",
            "decision_usable",
            "quality_projection",
            "bar_series_fingerprint",
            "bar_series_revision",
            "technical_revision",
            "as_of",
            "requested_trade_date",
            "temporal_semantics",
            "request_status",
            "price_basis",
            "currency",
            "price_unit",
            "methods",
            "timeframes",
            "corporate_action",
            "corporate_action_coverage_by_timeframe",
            "freshness",
            "missing",
            "warnings",
            "source_refs",
            "algorithm_version",
            "market",
            "symbol",
            "timeframe",
            "bar_count",
            "profile",
            "warmup",
            "period_completeness",
            "current",
            "quality",
            "input_quality",
            "lineage",
        ),
        default_limit=40,
        schema_version="omi.research.technical.indicators.v1",
        frequency="daily",
        event_time_basis="latest_resolved_completed_market_period",
        unit_semantics="market_currency_price_shares_volume_percent_oscillators",
        title="Technical indicator snapshot",
        description="Versioned provider-neutral indicators with methods, warm-up, price basis, lineage, and data-usability disclosure.",
        parameter_schema=technical_read_parameter_schema(),
    ),
    CapabilitySpec(
        capability_id="technical.swings",
        domain="technical",
        slot="technical",
        scopes=("stock",),
        markets=("TW",),
        paths=(
            "compact.technical_advanced.swings",
            "data.technical_advanced.swings",
            "data.technical_evidence.swings",
        ),
        fields=(
            "kind", "algorithm_version", "method", "parameters", "status",
            "price_basis", "pivots", "provisional", "confirmed_count", "limitations",
            "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "method", "parameters", "status", "price_basis",
            "pivots", "provisional", "limitations", "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.swings.v1",
        frequency="daily",
        event_time_basis="confirmed_after_right_hand_bars",
        title="Taiwan confirmed swing evidence",
    ),
    CapabilitySpec(
        capability_id="technical.fibonacci",
        domain="technical",
        slot="technical",
        scopes=("stock",),
        markets=("TW",),
        paths=(
            "compact.technical_advanced.fibonacci",
            "data.technical_advanced.fibonacci",
            "data.technical_evidence.fibonacci",
        ),
        fields=(
            "kind", "algorithm_version", "method", "status", "direction",
            "anchor_ids", "anchor_start_id", "anchor_end_id", "anchor_start",
            "anchor_end", "price_basis", "levels", "confluence_method", "missing",
            "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "method", "status", "direction", "anchor_ids",
            "anchor_start", "anchor_end", "price_basis", "levels", "missing",
            "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.fibonacci.v1",
        frequency="daily",
        event_time_basis="confirmed_swing_anchors",
        title="Taiwan Fibonacci swing levels",
    ),
    CapabilitySpec(
        capability_id="technical.divergence",
        domain="technical",
        slot="technical",
        scopes=("stock",),
        markets=("TW",),
        paths=(
            "compact.technical_advanced.divergence",
            "data.technical_advanced.divergence",
            "data.technical_evidence.divergence",
        ),
        fields=(
            "kind", "algorithm_version", "method", "status", "divergences",
            "hidden_divergence_enabled", "limitations", "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "method", "status", "divergences", "limitations",
            "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.divergence.v1",
        frequency="daily",
        event_time_basis="confirmed_price_pivots",
        title="Taiwan technical divergence evidence",
    ),
    CapabilitySpec(
        capability_id="technical.breakout",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock"),
        markets=("TW", "US"),
        paths=(
            "compact.technical_advanced.breakout",
            "data.technical_advanced.breakout",
            "data.technical_evidence.breakout",
        ),
        fields=(
            "kind", "algorithm_version", "method", "status", "state", "quality",
            "level", "level_evidence", "bar_time", "high", "low", "close",
            "breakout_event_id", "breakout_level", "breakout_confirmed_at",
            "last_evaluated_at", "confirmation_state", "parameters",
            "close_distance_pct", "wick_rejected", "volume_ratio", "pvo",
            "previously_confirmed", "bar_status", "price_basis", "decision_usable",
            "corporate_action_coverage_status", "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "method", "status", "state", "quality", "level",
            "breakout_event_id", "breakout_level", "breakout_confirmed_at",
            "last_evaluated_at", "confirmation_state", "parameters",
            "bar_time", "high", "low", "close", "wick_rejected", "volume_ratio",
            "pvo", "bar_status", "price_basis", "decision_usable",
            "corporate_action_coverage_status", "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.breakout.v2",
        market_schema_versions=(("US", "us.technical.breakout.v1"),),
        market_contracts=(("US", {"title": "US completed-bar breakout quality",
            "description": "Completed daily breakout state machine with resistance, volume and PVO confirmation.",
            "event_time_basis": "us_completed_trade_date"}),),
        frequency="daily",
        event_time_basis="completed_daily_bar",
        title="Taiwan breakout quality state",
    ),
    CapabilitySpec(
        capability_id="technical.volume_profile",
        domain="technical",
        slot="technical",
        scopes=("stock",),
        markets=("TW",),
        paths=(
            "compact.technical_advanced.volume_profile",
            "data.technical_advanced.volume_profile",
            "data.technical_evidence.volume_profile",
        ),
        fields=(
            "kind", "algorithm_version", "status", "method", "source_granularity",
            "confidence", "price_basis", "volume_unit", "lookback_bars", "source_row_count", "poc",
            "val", "vah", "value_area_pct", "bins", "high_volume_nodes", "limitations",
            "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "status", "method", "source_granularity", "confidence",
            "price_basis", "volume_unit", "lookback_bars", "poc", "val", "vah", "value_area_pct",
            "high_volume_nodes", "limitations", "corporate_action", "warnings", "source_refs",
        ),
        default_limit=24,
        schema_version="tw.technical.volume_profile.v1",
        frequency="daily",
        event_time_basis="completed_daily_bars",
        title="Taiwan daily-bar volume profile approximation",
    ),
    CapabilitySpec(
        capability_id="technical.anchored_vwap",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock"),
        markets=("TW", "US"),
        paths=(
            "compact.technical_advanced.anchored_vwap",
            "data.technical_advanced.anchored_vwap",
            "data.technical_evidence.anchored_vwap",
        ),
        fields=(
            "kind", "algorithm_version", "status", "method", "source_granularity",
            "confidence", "anchor_evidence_id", "anchor_time", "anchor_price", "value",
            "cumulative_volume", "used_bars", "price_basis", "limitations", "missing",
            "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "status", "method", "source_granularity", "confidence",
            "anchor_evidence_id", "anchor_time", "anchor_price", "value", "used_bars",
            "price_basis", "limitations", "missing", "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.anchored_vwap.v1",
        market_schema_versions=(("US", "us.technical.anchored_vwap.v1"),),
        market_contracts=(("US", {"title": "US daily anchored VWAP approximation",
            "description": "Daily typical prices weighted by share volume from a confirmed swing on adjusted US bars.",
            "event_time_basis": "us_confirmed_swing_anchor"}),),
        frequency="daily",
        event_time_basis="confirmed_swing_anchor",
        title="Taiwan anchored VWAP approximation",
    ),
    CapabilitySpec(
        capability_id="technical.relative_strength",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock"),
        markets=("TW", "US"),
        paths=(
            "compact.technical_advanced.relative_strength",
            "data.technical_advanced.relative_strength",
            "data.technical_evidence.relative_strength",
        ),
        fields=(
            "kind", "algorithm_version", "status", "method", "benchmark",
            "aligned_trade_date_count", "as_of", "stock_latest_date", "benchmark_latest_date",
            "horizons", "sector", "price_basis", "freshness", "limitations",
            "corporate_action", "warnings", "source_refs",
        ),
        default_fields=(
            "algorithm_version", "status", "method", "benchmark", "aligned_trade_date_count",
            "as_of", "stock_latest_date", "benchmark_latest_date", "horizons", "sector",
            "price_basis", "freshness", "limitations", "corporate_action", "warnings", "source_refs",
        ),
        default_limit=20,
        schema_version="tw.technical.relative_strength.v1",
        market_schema_versions=(("US", "us.technical.relative_strength.v1"),),
        market_contracts=(("US", {"title": "US matched-benchmark relative strength",
            "description": "Twenty-session excess price return against the configured US equity benchmark.",
            "unit_semantics": "percentage_points", "event_time_basis": "aligned_us_completed_trade_dates"}),),
        frequency="daily",
        event_time_basis="aligned_completed_trade_dates",
        title="Equity relative strength versus the market-specific benchmark",
    ),
    CapabilitySpec(
        capability_id="technical.price_map",
        domain="technical",
        slot="technical",
        scopes=("stock", "us_stock"),
        markets=("TW", "US"),
        paths=("compact.price_map", "data.price_map"),
        fields=(
            "kind",
            "version",
            "market",
            "stock_id",
            "stock_name",
            "status",
            "decision_usable",
            "generated_at",
            "basis_revision",
            "requested_timeframe", "structure_timeframe", "observation_semantics", "method_applicability",
            "structure_input_usable", "observation",
            "evidence_timeframes", "horizon_comparison",
            "reference",
            "axis",
            "markers",
            "technical",
            "methodology",
            "parameter_contract",
            "levels",
            "zones",
            "nearest_upside",
            "nearest_downside",
            "decision_changes",
            "candidate",
            "corporate_action",
            "missing",
            "warnings",
            "limitations",
            "source_refs",
        ),
        default_fields=(
            "version",
            "market",
            "stock_id",
            "stock_name",
            "status",
            "decision_usable",
            "generated_at",
            "basis_revision",
            "requested_timeframe", "structure_timeframe", "observation_semantics", "method_applicability",
            "structure_input_usable", "observation",
            "evidence_timeframes", "horizon_comparison",
            "reference",
            "axis",
            "markers",
            "technical",
            "methodology",
            "zones",
            "nearest_upside",
            "nearest_downside",
            "decision_changes",
            "candidate",
            "corporate_action",
            "missing",
            "warnings",
            "limitations",
            "source_refs",
        ),
        default_limit=12,
        parameter_schema={
            "type": "object",
            "properties": {
                "candidate_close": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                },
                "timeframe": {"type": "string", "enum": ["today", "daily", "weekly", "monthly"], "default": "daily"},
            },
            "additionalProperties": False,
        },
        schema_version="tw.stock.price_map.v4",
        market_schema_versions=(("US", "us.structure.price_map.v1"),),
        market_contracts=(("US", {"title": "US completed-period structural map",
            "unit_semantics": "USD_per_share_and_percent_distance",
            "parameter_schema": {"type": "object", "properties": {}, "additionalProperties": False}}),),
        frequency="daily",
        event_time_basis="latest_resolved_completed_market_period",
        unit_semantics="TWD_per_share_and_percent_distance",
        title="Taiwan stock canonical price map",
        description=(
            "Backend-owned completed-daily price zones, reference, methodology, "
            "decision changes, and corporate-action limitations."
        ),
    ),
    CapabilitySpec(
        capability_id="chips.institutional",
        domain="chips",
        slot="chips_flows",
        scopes=("stock",),
        paths=(
            "compact.chips.institutional",
            "data.institutional",
            "data.institutional_trade",
        ),
        fields=(
            "trade_date",
            "foreign_investor_net",
            "foreign_net",
            "investment_trust_net",
            "dealer_net",
            "total_institutional_net",
            "total_net",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_fields=(
            "trade_date",
            "foreign_investor_net",
            "investment_trust_net",
            "dealer_net",
            "total_institutional_net",
            "source",
            "freshness",
            "quantity_unit",
            "lot_size",
        ),
        default_limit=5,
        fill_operations=(("stock", "tw.refresh_institutional"),),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="chips.margin",
        domain="chips",
        slot="chips_flows",
        scopes=("stock",),
        paths=("compact.chips.margin", "data.margin", "data.margin_trade"),
        fields=(
            "trade_date",
            "margin_buy",
            "margin_sell",
            "margin_today_balance",
            "margin_balance",
            "margin_change",
            "short_sale",
            "short_covering",
            "short_today_balance",
            "short_balance",
            "short_change",
            "source",
            "freshness",
            "quantity_unit",
            "raw_unit",
            "normalized_unit",
            "normalized_quantities",
            "lot_size",
        ),
        default_fields=(
            "trade_date",
            "margin_buy",
            "margin_sell",
            "margin_today_balance",
            "short_sale",
            "short_covering",
            "short_today_balance",
            "source",
            "freshness",
            "quantity_unit",
            "raw_unit",
            "normalized_unit",
            "normalized_quantities",
            "lot_size",
        ),
        default_limit=5,
        fill_operations=(("stock", "tw.refresh_margin"),),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="broker_branch.summary",
        domain="broker_branch",
        slot="broker_branch",
        scopes=("stock",),
        paths=("compact.chips.broker_branch", "data.broker_branch"),
        fields=(
            "trade_date",
            "trade_dates",
            "available_days",
            "requested_days",
            "is_partial",
            "aggregation_window",
            "mode",
            "anchor_trade_date",
            "requested_trading_days",
            "available_trading_days",
            "included_trade_dates",
            "date_semantics",
            "created_at",
            "buy_top",
            "sell_top",
            "source",
            "freshness",
            "currency",
            "price_unit",
            "quantity_unit",
            "lot_size",
        ),
        default_fields=(
            "trade_date",
            "available_days",
            "requested_days",
            "is_partial",
            "aggregation_window",
            "date_semantics",
            "buy_top",
            "sell_top",
            "freshness",
            "currency",
            "price_unit",
            "quantity_unit",
            "lot_size",
        ),
        default_limit=15,
        fill_operations=(("stock", "tw.refresh_broker_branch"),),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="ownership.distribution",
        domain="chips",
        slot="chips_flows",
        scopes=("stock", "us_stock"),
        paths=("compact.ownership.institutional_holdings", "data.institutional_holdings", "compact.chips.shareholding", "data.shareholding_distribution"),
        fields=("trade_date", "distribution", "history", "source", "freshness", "contract_version", "symbol",
                "cik", "status", "as_of", "summary", "quarters", "managers", "quality", "coverage", "source_refs"),
        default_fields=("trade_date", "distribution", "source", "freshness", "contract_version", "symbol", "cik",
                        "status", "as_of", "summary", "quarters", "quality", "coverage", "source_refs"),
        default_limit=10,
        fill_operations=(("stock", "tw.refresh_shareholding"),),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="ownership.insider_transactions",
        domain="ownership",
        slot="ownership",
        scopes=("us_stock",),
        paths=(
            "compact.ownership.insider_transactions",
            "data.insider_transactions",
        ),
        fields=(
            "contract_version",
            "symbol",
            "issuer_cik",
            "status",
            "as_of",
            "summary",
            "transactions",
            "quality",
            "source_refs",
            "pagination",
        ),
        default_fields=(
            "symbol",
            "status",
            "as_of",
            "summary",
            "transactions",
            "quality",
            "source_refs",
        ),
        default_limit=20,
        fill_operations=(
            ("us_stock", "us.refresh_insider_transactions"),
        ),
        writes_cache=True,
        title="SEC insider transactions",
        description=(
            "Bounded SEC Form 4 transaction-ledger evidence with transaction-code, "
            "amendment, derivative, source, and freshness semantics."
        ),
        markets=("US",),
        frequency="event",
        unit_semantics="shares_and_usd_per_share",
        event_time_basis="transaction_date_and_filing_date",
    ),
    CapabilitySpec(
        capability_id="fundamentals.revenue",
        domain="fundamentals",
        slot="fundamentals",
        scopes=("stock", "us_stock", "jp_stock", "kr_stock"),
        paths=("compact.fundamentals", "data"),
        fields=(
            "status",
            "applicability_status",
            "availability_status",
            "reason_codes",
            "latest_revenue",
            "revenue_history",
            "period",
            "monthly_revenue",
            "revenue",
            "month_over_month_pct",
            "year_over_year_pct",
            "cumulative_year_over_year_pct",
            "history",
            "source",
            "freshness",
            "currency",
            "source_amount_unit",
            "normalized_amount_unit",
            "amount_scale",
            "ratio_unit",
        ),
        default_fields=(
            "status",
            "applicability_status",
            "availability_status",
            "reason_codes",
            "latest_revenue",
            "revenue_history",
            "currency",
            "source_amount_unit",
            "normalized_amount_unit",
            "amount_scale",
            "ratio_unit",
        ),
        default_limit=12,
        fill_operations=(("stock", "tw.refresh_revenue"),),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="fundamentals.financials",
        domain="fundamentals",
        slot="fundamentals",
        scopes=("stock", "us_stock", "jp_stock", "kr_stock"),
        paths=(
            "compact.fundamentals",
            "data.financial_metric",
            "data.financials",
            "data.fundamentals",
            "data.sec_fundamentals",
            "data",
        ),
        fields=(
            "status",
            "applicability_status",
            "availability_status",
            "reason_codes",
            "latest_financial",
            "financial_history",
            "financial_contract",
            "sec_fundamentals",
            "period",
            "fiscal_year",
            "quarter",
            "eps",
            "roe",
            "roa",
            "gross_margin",
            "operating_margin",
            "history",
            "source",
            "freshness",
            "currency",
            "source_amount_unit",
            "normalized_amount_unit",
            "amount_scale",
            "ratio_unit",
            "per_share_unit",
        ),
        default_fields=(
            "status",
            "applicability_status",
            "availability_status",
            "reason_codes",
            "latest_financial",
            "financial_history",
            "financial_contract",
            "sec_fundamentals",
            "currency",
            "source_amount_unit",
            "normalized_amount_unit",
            "amount_scale",
            "ratio_unit",
            "per_share_unit",
        ),
        default_limit=8,
        fill_operations=(
            ("stock", "tw.refresh_financials"),
            ("us_stock", "us.refresh_sec_facts"),
        ),
        writes_cache=True,
    ),
    CapabilitySpec(
        capability_id="cross_market.overnight",
        domain="cross_market",
        slot="cross_market",
        scopes=("stock",),
        paths=("compact.cross_market", "data.cross_market", "data.us_overnight_impact"),
        fields=(
            "kind",
            "stock_id",
            "stock_name",
            "as_of",
            "generated_at",
            "stance",
            "context_status",
            "decision_usable",
            "summary",
            "signals",
            "bucket_scores",
            "coverage",
            "methodology_version",
            "relation_snapshot_version",
            "snapshot_id",
            "projection_source",
            "source_cutoff_at",
            "materialized_at",
            "materialized_by",
            "payload_hash",
            "limitations",
            "adr_parity",
            "factors",
            "baskets",
            "source",
            "source_refs",
            "freshness",
            "missing",
            "warnings",
        ),
        default_fields=(
            "as_of",
            "stance",
            "context_status",
            "decision_usable",
            "summary",
            "signals",
            "bucket_scores",
            "coverage",
            "methodology_version",
            "relation_snapshot_version",
            "snapshot_id",
            "projection_source",
            "source_cutoff_at",
            "materialized_at",
            "materialized_by",
            "payload_hash",
            "limitations",
            "source",
            "freshness",
            "warnings",
        ),
        default_limit=10,
    ),
    CapabilitySpec(
        capability_id="cross_market.relations",
        domain="cross_market",
        slot="cross_market",
        scopes=("stock",),
        paths=(
            "compact.cross_market.cross_market_context",
            "data.cross_market.cross_market_context",
            "data.us_overnight_impact.cross_market_context",
        ),
        fields=(
            "schema_version",
            "target",
            "status",
            "decision_usable",
            "as_of",
            "decision_at",
            "methodology_version",
            "relation_snapshot_version",
            "snapshot_id",
            "projection_source",
            "source_cutoff_at",
            "materialized_at",
            "materialized_by",
            "payload_hash",
            "summary",
            "signals",
            "coverage",
            "freshness",
            "missing",
            "warnings",
            "limitations",
            "source_refs",
            "evidence_passport",
        ),
        default_fields=(
            "status",
            "decision_usable",
            "as_of",
            "decision_at",
            "methodology_version",
            "relation_snapshot_version",
            "snapshot_id",
            "projection_source",
            "source_cutoff_at",
            "materialized_at",
            "materialized_by",
            "payload_hash",
            "summary",
            "signals",
            "coverage",
            "warnings",
            "limitations",
        ),
        default_limit=10,
        title="Cross-market target relations",
        description=(
            "Reviewed relation-backed signals and lineage for a Taiwan stock. "
            "This is evidence context and does not imply causality."
        ),
        markets=("TW",),
        frequency="decision_snapshot",
        unit_semantics="field_defined_percent_and_weight",
        event_time_basis="cross_market_decision_at",
    ),
    CapabilitySpec(
        capability_id="cross_market.parity",
        domain="cross_market",
        slot="cross_market",
        scopes=("stock",),
        paths=(
            "compact.cross_market.adr_parity",
            "data.cross_market.adr_parity",
            "data.us_overnight_impact.adr_parity",
        ),
        fields=(
            "kind",
            "status",
            "is_current",
            "stock_id",
            "stock_name",
            "mapping",
            "mapping_resolution",
            "formula",
            "adr_close_usd",
            "adr_trade_date",
            "expected_adr_trade_date",
            "usd_twd",
            "fx_as_of",
            "fx_age_seconds",
            "tw_reference_price_twd",
            "tw_reference_trade_date",
            "implied_tw_price_twd",
            "implied_gap_pct",
            "comparison_mode",
            "remaining_gap_pct",
            "missing",
            "warnings",
            "source_refs",
            "freshness",
        ),
        default_fields=(
            "status",
            "is_current",
            "stock_id",
            "mapping",
            "mapping_resolution",
            "adr_trade_date",
            "expected_adr_trade_date",
            "usd_twd",
            "tw_reference_trade_date",
            "implied_tw_price_twd",
            "implied_gap_pct",
            "comparison_mode",
            "remaining_gap_pct",
            "missing",
            "warnings",
            "freshness",
        ),
        default_limit=10,
        title="ADR parity",
        description=(
            "Ratio- and FX-adjusted direct ADR parity for an eligible Taiwan stock."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="USD_TWD_and_percent",
        event_time_basis="aligned_us_and_taiwan_trade_dates",
    ),
    CapabilitySpec(
        capability_id="company.profile",
        schema_version="tw.company.profile.v1",
        market_schema_versions=(("US", "us.company.profile.v1"),),
        domain=None,
        slot="profile",
        scopes=("stock", "us_stock", "jp_stock", "kr_stock"),
        paths=(
            "compact.company_profile",
            "data.company_profile",
            "data.profile",
            "data.stock",
        ),
        fields=(
            "symbol",
            "stock_id",
            "stock_name",
            "security_name",
            "company_name",
            "exchange",
            "market",
            "asset_type",
            "instrument_type",
            "sector",
            "industry",
            "category",
            "listed_date",
            "listing_source",
            "established_date",
            "paid_in_capital",
            "issued_shares",
            "is_active",
            "currency",
            "source",
            "status",
            "missing_fields",
            "as_of",
            "cik",
            "sec_company_name",
            "provider",
            "fetched_at",
            "updated_at",
        ),
        default_fields=(
            "symbol",
            "stock_id",
            "stock_name",
            "security_name",
            "company_name",
            "exchange",
            "market",
            "asset_type",
            "instrument_type",
            "sector",
            "industry",
            "category",
            "listed_date",
            "listing_source",
            "paid_in_capital",
            "issued_shares",
            "is_active",
            "currency",
            "source",
            "status",
            "missing_fields",
            "as_of",
            "provider",
            "fetched_at",
        ),
        default_limit=1,
    ),
    CapabilitySpec(
        capability_id="corporate.actions",
        schema_version="tw.corporate.actions.v1",
        market_schema_versions=(("US", "us.corporate.actions.v1"),),
        domain=None,
        slot="news_events",
        scopes=("stock", "us_stock"),
        paths=("data.corporate_action_interval", "compact.corporate_actions", "data.corporate_actions"),
        fields=(
            "provider",
            "symbol",
            "stock_id",
            "action_id",
            "action_type",
            "event_date",
            "announce_date",
            "ex_date",
            "record_date",
            "payment_date",
            "effective_date",
            "amount",
            "cash_amount",
            "stock_ratio",
            "split_ratio",
            "currency",
            "source",
            "status",
            "as_of",
            "actions",
            "result_count",
            "total_count",
            "cache_status",
            "cache_fetched_at",
            "empty_result_is_valid",
            "facts_usable",
            "decision_usable",
            "coverage_status",
            "coverage_start",
            "coverage_end",
            "checked_through_date",
            "relevant_analysis_start",
            "relevant_analysis_end",
            "source_scope",
            "absence_semantics",
            "warnings",
            "fetched_at",
        ),
        default_fields=(
            "provider",
            "symbol",
            "stock_id",
            "action_id",
            "action_type",
            "event_date",
            "announce_date",
            "ex_date",
            "effective_date",
            "amount",
            "cash_amount",
            "stock_ratio",
            "split_ratio",
            "currency",
            "source",
            "status",
            "as_of",
            "actions",
            "result_count",
            "total_count",
            "cache_status",
            "cache_fetched_at",
            "empty_result_is_valid",
            "facts_usable",
            "decision_usable",
            "coverage_status",
            "coverage_start",
            "coverage_end",
            "checked_through_date",
            "relevant_analysis_start",
            "relevant_analysis_end",
            "source_scope",
            "absence_semantics",
            "warnings",
        ),
        default_limit=20,
        parameter_schema={
            "type": "object",
            "properties": {
                "years": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 5,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                },
            },
            "additionalProperties": False,
        },
    ),
    CapabilitySpec(
        capability_id="news.company_documents",
        schema_version="omi.external.company_news.v1",
        domain=None,
        slot="company_news",
        scopes=("stock", "us_stock"),
        paths=("compact.company_news", "data.company_news"),
        fields=("schema_version", "status", "provider", "stock_id", "market", "stock", "items",
                "contract_version", "profile", "generated_at", "atlas_generated_at", "freshness",
                "coverage", "warnings", "pagination", "reason_code", "returned_count", "facts_usable",
                "decision_usable", "absence_interpretation", "source_refs", "missing", "limitations"),
        default_fields=("schema_version", "status", "provider", "stock_id", "market", "stock", "items",
                        "contract_version", "profile", "generated_at", "atlas_generated_at", "freshness",
                        "coverage", "warnings", "pagination", "reason_code", "returned_count", "facts_usable",
                        "decision_usable", "absence_interpretation", "source_refs", "missing", "limitations"),
        default_limit=20,
        title="Company news Documents",
        description="Exact stock-linked Atlas Documents; preserve original titles, rights and attribution. Supplemental evidence only; no decision score changes.",
        frequency="atlas_scheduler_owned",
        unit_semantics="source_attributed_company_news_documents",
        event_time_basis="atlas_document_published_and_observed_timestamps",
        side_effect_policy="read_only_local_service",
        parameter_schema={"type": "object", "properties": {"cursor": {"type": "string", "maxLength": 2000}}, "additionalProperties": False},
    ),
    CapabilitySpec(
        capability_id="news.events",
        schema_version="omi.external.news_events.v1",
        domain=None,
        slot="news_events",
        scopes=("stock", "us_stock", "market"),
        paths=("compact.atlas_context", "data.atlas_context"),
        fields=(
            "kind",
            "schema_version",
            "status",
            "mode",
            "provider",
            "contract_version",
            "profile",
            "generated_at",
            "atlas_generated_at",
            "target",
            "query",
            "event_count",
            "returned_count",
            "events",
            "freshness",
            "coverage",
            "warnings",
            "missing",
            "source_refs",
            "facts_usable",
            "decision_usable",
            "absence_interpretation",
            "limitations",
            "reason_code",
        ),
        default_fields=(
            "kind",
            "schema_version",
            "status",
            "mode",
            "provider",
            "contract_version",
            "profile",
            "generated_at",
            "atlas_generated_at",
            "target",
            "query",
            "event_count",
            "returned_count",
            "events",
            "freshness",
            "coverage",
            "warnings",
            "missing",
            "source_refs",
            "facts_usable",
            "decision_usable",
            "absence_interpretation",
            "limitations",
            "reason_code",
        ),
        default_limit=5,
        title="External news and event evidence",
        description=(
            "Bounded, source-attributed Open Intel Atlas context. It is supplemental "
            "shadow evidence and never changes OMI market facts or decision scores."
        ),
        frequency="atlas_scheduler_owned",
        unit_semantics="source_attributed_external_event_evidence",
        event_time_basis="atlas_event_and_evidence_timestamps",
        side_effect_policy="read_only_local_service",
    ),
    CapabilitySpec(
        capability_id="market.short_volume",
        domain=None,
        slot="flows_liquidity",
        scopes=("us_stock",),
        paths=("data.short_volume", "compact.short_volume"),
        fields=(
            "provider",
            "symbol",
            "trade_date",
            "market_center",
            "short_volume",
            "total_volume",
            "short_ratio",
            "fetched_at",
            "volume_unit", "freshness", "coverage", "source_url",
        ),
        default_fields=(
            "provider",
            "symbol",
            "trade_date",
            "market_center",
            "short_volume",
            "total_volume",
            "short_ratio",
            "volume_unit", "freshness", "coverage",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="market.breadth",
        schema_version="tw.market.breadth.v2",
        domain="breadth",
        slot="market_breadth",
        scopes=ALL_MARKET_SCOPES,
        paths=("compact.breadth", "data.breadth", "data.market_breadth"),
        fields=(
            "coverage_status",
            "release_status",
            "pending_markets",
            "facts_usable",
            "schema_version",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "freshness_status",
            "is_intraday",
            "data_mode",
            "industries",
            "execution_grade_usable",
            "as_of",
            "trade_date",
            "status",
            "version",
            "state_contract_version",
            "market_session",
            "session_semantics",
            "observation_market_session",
            "finalization",
            "price_semantics",
            "decision_usable",
            "is_provisional",
            "snapshot_as_of",
            "oldest_price_as_of",
            "newest_price_as_of",
            "auction_breadth",
            "latest_completed_auctions",
            "label",
            "advance",
            "advance_count",
            "decline",
            "decline_count",
            "unchanged",
            "unchanged_count",
            "limit_up",
            "limit_up_count",
            "limit_down",
            "limit_down_count",
            "total_count",
            "trade_value",
            "trade_value_unit",
            "currency",
            "scope",
            "coverage",
            "market",
            "market_segment",
            "index_id",
            "universe_count",
            "coverage_count",
            "coverage_ratio",
            "classified_count",
            "unknown_count",
            "received_unclassified_count",
            "not_received_count",
            "missing_count",
            "coverage_reason_counts",
            "classification_summary",
            "classification_reason_counts",
            "classification_diagnostics",
            "received_count",
            "received_coverage_ratio",
            "classified_coverage_ratio",
            "observation_coverage_count",
            "observation_coverage_ratio",
            "observation_coverage_status",
            "directional_coverage_count",
            "directional_coverage_ratio",
            "directional_coverage_status",
            "directional_unavailable_count",
            "valid_no_trade_count",
            "trade_state_resolution_status",
            "limits",
            "published_limits",
            "partition_total",
            "reconciliation_status",
            "reconciliation_formula",
            "universe_definition",
            "authority",
            "inclusion_rule",
            "instrument_type_policy",
            "missing_quote_policy",
            "official_full_market",
            "is_full_market",
            "universe_type",
            "coverage_limitation",
            "direct_market_breadth",
            "proxy_used",
            "coverage_note",
            "included_markets",
            "missing_markets",
            "markets",
            "trade_value_available",
            "trade_value_complete",
            "trade_value_coverage_status",
            "trade_value_authority_status",
            "trade_value_status",
            "trade_value_included_markets",
            "trade_value_missing_markets",
            "trade_value_estimate",
            "trade_value_estimate_method",
            "market_completion_ratio",
            "close_reconciliation",
            "source",
            "freshness",
        ),
        default_fields=(
            "coverage_status",
            "release_status",
            "pending_markets",
            "facts_usable",
            "schema_version",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "freshness_status",
            "is_intraday",
            "data_mode",
            "industries",
            "execution_grade_usable",
            "as_of",
            "trade_date",
            "status",
            "version",
            "state_contract_version",
            "market_session",
            "session_semantics",
            "observation_market_session",
            "finalization",
            "price_semantics",
            "decision_usable",
            "is_provisional",
            "snapshot_as_of",
            "oldest_price_as_of",
            "newest_price_as_of",
            "auction_breadth",
            "latest_completed_auctions",
            "label",
            "advance",
            "advance_count",
            "decline",
            "decline_count",
            "unchanged",
            "unchanged_count",
            "limit_up",
            "limit_up_count",
            "limit_down",
            "limit_down_count",
            "total_count",
            "trade_value",
            "trade_value_unit",
            "currency",
            "scope",
            "coverage",
            "market",
            "market_segment",
            "index_id",
            "universe_count",
            "coverage_count",
            "coverage_ratio",
            "classified_count",
            "unknown_count",
            "received_unclassified_count",
            "not_received_count",
            "missing_count",
            "coverage_reason_counts",
            "classification_summary",
            "classification_reason_counts",
            "classification_diagnostics",
            "received_count",
            "received_coverage_ratio",
            "classified_coverage_ratio",
            "observation_coverage_count",
            "observation_coverage_ratio",
            "observation_coverage_status",
            "directional_coverage_count",
            "directional_coverage_ratio",
            "directional_coverage_status",
            "directional_unavailable_count",
            "valid_no_trade_count",
            "trade_state_resolution_status",
            "limits",
            "published_limits",
            "partition_total",
            "reconciliation_status",
            "is_full_market",
            "universe_type",
            "coverage_limitation",
            "direct_market_breadth",
            "proxy_used",
            "coverage_note",
            "included_markets",
            "missing_markets",
            "markets",
            "trade_value_complete",
            "trade_value_status",
            "market_completion_ratio",
            "close_reconciliation",
            "source",
            "freshness",
        ),
        default_limit=10,
        markets=("TW", "US"),
        market_schema_versions=(("US", "us.market.breadth.v2"),),
        market_contracts=(("US", {"title": "US completed-session market breadth",
            "description": "Advancing, declining and unchanged listings with comparable daily closes, against the dated US equity universe.",
            "frequency": "daily", "unit_semantics": "counts_and_ratio",
            "event_time_basis": "us_completed_trade_date",
            "side_effect_policy": "scheduler_owned_cache_read_only"}),),
        market_scopes=(("US", ("market",)),),
    ),
    CapabilitySpec(
        capability_id="market.indices",
        domain="indices",
        slot="market_indices",
        scopes=("market",),
        paths=("compact.market.indices", "data.market.indices"),
        fields=(
            "kind",
            "market",
            "status",
            "evaluated_at",
            "as_of",
            "oldest_as_of",
            "newest_as_of",
            "mixed_as_of",
            "mixed_trade_dates",
            "trade_date",
            "market_session",
            "current_for_requested_session",
            "is_current",
            "is_complete",
            "coverage_status",
            "expected_count",
            "facts_usable",
            "decision_usable",
            "observation_mix",
            "count",
            "items",
            "source",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "market",
            "evaluated_at",
            "as_of",
            "oldest_as_of",
            "newest_as_of",
            "mixed_as_of",
            "mixed_trade_dates",
            "trade_date",
            "market_session",
            "current_for_requested_session",
            "is_current",
            "is_complete",
            "coverage_status",
            "expected_count",
            "facts_usable",
            "decision_usable",
            "observation_mix",
            "count",
            "items",
            "source",
            "missing",
            "warnings",
        ),
        default_limit=20,
        title="Market indices",
        description=(
            "Canonical market-index snapshots from the market-owned aggregate "
            "reader, including Taiwan indices and the six US cash indices."
        ),
        markets=("TW", "US"),
        frequency="intraday",
        unit_semantics="index_points",
        event_time_basis="index_quote_or_completed_trade_date",
    ),
    CapabilitySpec(
        capability_id="events.upcoming",
        domain="events",
        slot="events_upcoming",
        scopes=("stock", "us_stock"),
        paths=("compact.events.upcoming", "data.events.upcoming"),
        fields=(
            "kind",
            "status",
            "stock_id",
            "as_of",
            "days",
            "limit",
            "result_count",
            "total_count",
            "events",
            "source",
            "sources",
            "cache_policy",
            "cache_status",
            "cache_fetched_at",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "stock_id",
            "as_of",
            "days",
            "result_count",
            "events",
            "source",
            "sources",
            "cache_policy",
            "cache_status",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_limit=50,
        title="Upcoming stock events",
        description=(
            "Upcoming stock events from the applicable market's local "
            "corporate-event cache. A current empty result is distinct from a "
            "missing event cache."
        ),
        markets=("TW", "US"),
        parameter_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 365,
                    "default": 30,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                },
            },
            "additionalProperties": False,
        },
        frequency="daily",
        unit_semantics="event_records",
        event_time_basis="official_event_date",
        side_effect_policy="cache_only",
    ),
    CapabilitySpec(
        capability_id="events.calendar",
        schema_version="tw.events.calendar.v1",
        domain="events",
        slot="events_calendar",
        scopes=("market",),
        paths=(
            "compact.events.calendar",
            "data.events.calendar",
            "data.market.events_calendar",
        ),
        fields=(
            "kind",
            "status",
            "as_of",
            "date_from",
            "date_to",
            "event_types",
            "markets",
            "stock_ids",
            "instrument_types",
            "exclude_instrument_types",
            "industries",
            "financial_report_related",
            "event_statuses",
            "timing_statuses",
            "pagination",
            "result_count",
            "events",
            "source",
            "sources",
            "cache_policy",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "as_of",
            "date_from",
            "date_to",
            "event_types",
            "markets",
            "stock_ids",
            "instrument_types",
            "exclude_instrument_types",
            "industries",
            "financial_report_related",
            "event_statuses",
            "timing_statuses",
            "pagination",
            "result_count",
            "events",
            "source",
            "cache_policy",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_limit=300,
        title="Taiwan corporate-event calendar",
        description=(
            "Bounded Taiwan market corporate-event calendar over the existing "
            "official cache. The market target replaces a redundant calendar "
            "target while retaining explicit date, market, event-type, stock, "
            "pagination, and freshness semantics."
        ),
        markets=("TW",),
        parameter_schema={
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "format": "date"},
                "date_to": {"type": "string", "format": "date"},
                "event_types": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "ex_dividend",
                            "financial_report",
                            "investor_conference",
                        ],
                    },
                    "maxItems": 3,
                },
                "markets": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["TWSE", "TPEX"],
                    },
                    "maxItems": 2,
                    "default": ["TWSE", "TPEX"],
                },
                "stock_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 2500,
                },
                "instrument_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 20,
                },
                "exclude_instrument_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 20,
                },
                "industries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 100,
                },
                "financial_report_related": {"type": "boolean"},
                "status": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["today", "ongoing", "upcoming", "past"],
                    },
                    "maxItems": 4,
                },
                "timing_status": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["actual", "scheduled"],
                    },
                    "maxItems": 2,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 300,
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 5000,
                    "default": 0,
                },
            },
            "additionalProperties": False,
        },
        frequency="daily",
        unit_semantics="event_records",
        event_time_basis="official_event_date",
        side_effect_policy="cache_only",
    ),
    CapabilitySpec(
        capability_id="events.history",
        domain="events",
        slot="events_history",
        scopes=("stock",),
        paths=("compact.events.history", "data.events.history"),
        fields=(
            "kind",
            "status",
            "stock_id",
            "as_of",
            "years",
            "limit",
            "result_count",
            "returned_count",
            "total_count",
            "offset",
            "sort_order",
            "events",
            "source",
            "cache_policy",
            "cache_status",
            "cache_fetched_at",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "stock_id",
            "as_of",
            "years",
            "result_count",
            "returned_count",
            "total_count",
            "offset",
            "sort_order",
            "events",
            "source",
            "cache_policy",
            "cache_status",
            "empty_result_is_valid",
            "missing",
            "warnings",
        ),
        default_limit=200,
        title="Taiwan stock event history",
        description=(
            "Official Taiwan stock event history from the bounded archive "
            "cache with explicit coverage and cache freshness."
        ),
        markets=("TW",),
        parameter_schema={
            "type": "object",
            "properties": {
                "years": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 5,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                },
            },
            "additionalProperties": False,
        },
        frequency="daily",
        unit_semantics="event_records",
        event_time_basis="official_event_date",
        side_effect_policy="cache_only",
    ),
    CapabilitySpec(
        capability_id="regulation.disposition",
        domain="regulation",
        slot="regulation_disposition",
        scopes=("stock",),
        paths=(
            "compact.regulation.disposition",
            "data.regulation.disposition",
        ),
        fields=(
            "kind",
            "status",
            "stock_id",
            "as_of",
            "is_disposition",
            "is_active",
            "disposition_status",
            "announced_date",
            "start_date",
            "end_date",
            "reason",
            "measure",
            "matching_interval_minutes",
            "requires_full_precollection",
            "margin_trading_suspended",
            "provider",
            "source",
            "source_url",
            "cache_policy",
            "cache_status",
            "cache_fetched_at",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "stock_id",
            "as_of",
            "is_disposition",
            "is_active",
            "disposition_status",
            "start_date",
            "end_date",
            "reason",
            "measure",
            "matching_interval_minutes",
            "requires_full_precollection",
            "margin_trading_suspended",
            "provider",
            "source",
            "cache_status",
            "missing",
            "warnings",
        ),
        default_limit=1,
        title="Taiwan stock disposition status",
        description=(
            "Official Taiwan disposition status with effective dates, measure "
            "details, cache provenance, and explicit missing semantics."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="regulatory_status",
        event_time_basis="official_disposition_effective_date",
        side_effect_policy="cache_only",
    ),
    CapabilitySpec(
        capability_id="regulation.trading_restrictions",
        domain="regulation",
        slot="regulation_trading_restrictions",
        scopes=("stock",),
        paths=(
            "compact.regulation.trading_restrictions",
            "data.regulation.trading_restrictions",
        ),
        fields=(
            "kind",
            "status",
            "stock_id",
            "as_of",
            "trading_mode",
            "analysis_basis",
            "matching_interval_minutes",
            "requires_full_precollection",
            "margin_trading_suspended",
            "effective_start_date",
            "effective_end_date",
            "upcoming_disposition",
            "source",
            "provider",
            "cache_policy",
            "cache_status",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "stock_id",
            "as_of",
            "trading_mode",
            "analysis_basis",
            "matching_interval_minutes",
            "requires_full_precollection",
            "margin_trading_suspended",
            "effective_start_date",
            "effective_end_date",
            "upcoming_disposition",
            "source",
            "provider",
            "cache_status",
            "missing",
            "warnings",
        ),
        default_limit=1,
        title="Taiwan stock trading restrictions",
        description=(
            "Backend-derived Taiwan trading mode and restrictions. Unknown "
            "disposition cache state never defaults to unrestricted trading."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="restriction_flags_and_minutes",
        event_time_basis="official_disposition_effective_date",
        side_effect_policy="cache_only",
    ),
    CapabilitySpec(
        capability_id="market.sectors",
        domain="sectors",
        slot="market_sectors",
        scopes=("market",),
        paths=("compact.market.sectors", "data.market.sectors"),
        fields=(
            "facts_usable",
            "schema_version",
            "market",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "freshness_status",
            "decision_usable",
            "industries",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "kind",
            "version",
            "status",
            "as_of",
            "observed_trade_date",
            "computed_at",
            "data_mode",
            "is_intraday",
            "snapshot_version",
            "snapshot_id",
            "ranking_basis",
            "aggregation_method",
            "currency",
            "trade_value_unit",
            "trade_value_is_estimate",
            "is_full_market",
            "coverage",
            "count",
            "items",
            "missing",
            "coverage_gaps",
            "warnings",
        ),
        default_fields=(
            "facts_usable",
            "schema_version",
            "market",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "freshness_status",
            "decision_usable",
            "industries",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "status",
            "as_of",
            "observed_trade_date",
            "computed_at",
            "data_mode",
            "is_intraday",
            "snapshot_version",
            "snapshot_id",
            "ranking_basis",
            "aggregation_method",
            "currency",
            "trade_value_unit",
            "trade_value_is_estimate",
            "is_full_market",
            "coverage",
            "count",
            "items",
            "missing",
            "coverage_gaps",
            "warnings",
        ),
        default_limit=100,
        title="Market sector performance",
        description=(
            "Taiwan sector performance with explicit ranking basis and coverage. "
            "The v1 fallback is labeled as an OMI local stock-sample aggregate, "
            "not an official full-market sector-index ranking."
        ),
        markets=("TW", "US"),
        market_schema_versions=(("US", "us.market.sectors.v2"),),
        market_contracts=(("US", {"title": "US completed-session sector and industry performance",
            "description": "Classified US listings with comparable closes, group returns, member counts and classification coverage.",
            "frequency": "daily", "unit_semantics": "percent_counts_and_ratios",
            "event_time_basis": "us_completed_trade_date",
            "side_effect_policy": "scheduler_owned_cache_read_only"}),),
        market_scopes=(("US", ("market",)),),
        frequency="intraday_or_daily",
        unit_semantics="percent_counts_and_twd",
        event_time_basis=(
            "taiwan_provider_event_time_or_completed_trade_date"
        ),
        side_effect_policy="scheduler_owned_cache_read_or_daily_fallback",
    ),
    CapabilitySpec(
        capability_id="market.index_contributions",
        domain="index_contributions",
        slot="market_index_contributions",
        scopes=("market", "tw_index"),
        paths=(
            "compact.market.index_contributions",
            "data.market.index_contributions",
            "compact.contributions",
            "data.contributions",
        ),
        fields=(
            "kind",
            "status",
            "as_of",
            "index_ids",
            "indices",
            "method",
            "method_version",
            "is_official",
            "currency",
            "price_unit",
            "market_value_unit",
            "trade_value_unit",
            "contribution_unit",
            "component_universe_count",
            "covered_component_count",
            "coverage_ratio",
            "estimated_total_contribution_points",
            "actual_index_change_points",
            "residual_points",
            "residual_pct",
            "reconciliation_status",
            "confidence",
            "component_policy",
            "corporate_action_adjustment",
            "cache_policy",
            "external_fetch",
            "writes_cache",
            "tool_runs",
            "provider_attempts",
            "missing",
            "warnings",
            "index_id",
            "market",
            "source",
            "trade_date",
            "index_close",
            "index_change",
            "total_market_value",
            "positive",
            "negative",
        ),
        default_fields=(
            "status",
            "as_of",
            "index_ids",
            "indices",
            "method",
            "method_version",
            "is_official",
            "currency",
            "trade_value_unit",
            "contribution_unit",
            "reconciliation_status",
            "cache_policy",
            "external_fetch",
            "writes_cache",
            "tool_runs",
            "provider_attempts",
            "missing",
            "warnings",
            "index_id",
            "market",
            "source",
            "trade_date",
            "positive",
            "negative",
        ),
        default_limit=20,
        title="Taiwan index contribution leaders",
        description=(
            "Positive and negative stock contribution leaders for selected "
            "Taiwan indices. The estimated market-cap-weight method and source "
            "are always returned."
        ),
        markets=("TW",),
        parameter_schema={
            "type": "object",
            "properties": {
                "index_ids": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["TAIEX", "TPEX"],
                    },
                    "maxItems": 2,
                    "default": ["TAIEX", "TPEX"],
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 10,
                },
            },
            "additionalProperties": False,
        },
        frequency="intraday",
        unit_semantics="index_points_prices_and_twd",
        event_time_basis="taiwan_market_trade_date",
        side_effect_policy="bounded_external_read_when_authorized",
    ),
    CapabilitySpec(
        capability_id="market.institutional_flow",
        domain="chips",
        slot="market_institutional_flow",
        scopes=("market",),
        paths=(
            "compact.market.institutional_flow",
            "data.market.institutional_flow",
        ),
        fields=(
            "kind",
            "status",
            "trade_date",
            "trade_dates",
            "same_trade_date",
            "markets",
            "rows",
            "source_grade",
            "unit",
            "aggregate",
            "freshness",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "trade_date",
            "trade_dates",
            "same_trade_date",
            "markets",
            "rows",
            "source_grade",
            "unit",
            "aggregate",
            "freshness",
            "missing",
            "warnings",
        ),
        default_limit=20,
        title="Taiwan market institutional flow",
        description=(
            "Official TWSE/TPEx institutional net-flow values in TWD. Combined "
            "totals are withheld when component market dates do not match."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="TWD",
        event_time_basis="taiwan_completed_trade_date",
    ),
    CapabilitySpec(
        capability_id="market.margin_short",
        domain="chips",
        slot="market_margin_short",
        scopes=("market",),
        paths=(
            "compact.market.margin_short",
            "data.market.margin_short",
        ),
        fields=(
            "kind",
            "status",
            "trade_date",
            "trade_dates",
            "same_trade_date",
            "markets",
            "rows",
            "source_grade",
            "unit_semantics",
            "aggregate",
            "margin_status",
            "freshness",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "trade_date",
            "trade_dates",
            "same_trade_date",
            "markets",
            "rows",
            "source_grade",
            "unit_semantics",
            "aggregate",
            "margin_status",
            "freshness",
            "missing",
            "warnings",
        ),
        default_limit=20,
        title="Taiwan market margin and short flow",
        description=(
            "Official TWSE/TPEx margin-balance and short-balance changes with "
            "field-level TWD/share units and release status."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="field_defined_twd_or_shares",
        event_time_basis="taiwan_completed_trade_date",
    ),
    CapabilitySpec(
        capability_id="market.sample_ranking",
        domain="sample_ranking",
        slot="sample_distribution",
        scopes=("market",),
        paths=("compact.sample_ranking", "data.sample_ranking"),
        fields=(
            "kind",
            "status",
            "scope",
            "scope_label",
            "is_full_market",
            "coverage_status",
            "as_of",
            "latest_trade_date",
            "source",
            "currency",
            "price_unit",
            "volume_unit",
            "trade_value_unit",
            "unit_semantics",
            "sample_breadth",
            "sample_coverage",
            "distribution",
            "top_gainers",
            "top_losers",
            "value_leaders",
            "top_industries",
            "weak_industries",
            "industry_strength_label",
            "deprecated",
            "replacement_capabilities",
            "warnings",
        ),
        default_fields=(
            "status",
            "scope",
            "scope_label",
            "is_full_market",
            "coverage_status",
            "as_of",
            "latest_trade_date",
            "source",
            "currency",
            "price_unit",
            "volume_unit",
            "trade_value_unit",
            "unit_semantics",
            "sample_coverage",
            "distribution",
            "top_gainers",
            "top_losers",
            "value_leaders",
            "top_industries",
            "weak_industries",
            "industry_strength_label",
            "deprecated",
            "replacement_capabilities",
            "warnings",
        ),
        default_limit=20,
        title="Taiwan local sample ranking",
        description=(
            "Ranking over the bounded Taiwan daily sample available in the local "
            "OMI context. It is not a full-market screener."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="TWD_per_share_shares_and_TWD",
        event_time_basis="taiwan_completed_trade_date",
        deprecated=True,
        replacement_capabilities=(
            "screening.ranking",
            "screening.coverage",
        ),
    ),
    CapabilitySpec(
        capability_id="market.cross_market",
        domain="cross_market",
        slot="cross_market",
        scopes=("market",),
        paths=("compact.cross_market", "data.cross_market"),
        fields=(
            "kind",
            "status",
            "as_of",
            "markets",
            "summary",
            "missing",
            "warnings",
            "source_refs",
        ),
        default_fields=(
            "status",
            "as_of",
            "markets",
            "summary",
            "missing",
            "warnings",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="market.chips",
        domain="chips",
        slot="market_chips",
        scopes=("market",),
        paths=("compact.market_chips", "data.market_chips"),
        fields=(
            "kind",
            "status",
            "as_of",
            "institutional",
            "margin",
            "official_market",
            "official_market_aggregate",
            "institutional_per_stock",
            "margin_per_stock",
            "summary",
            "coverage",
            "missing",
            "warnings",
            "source_refs",
        ),
        default_fields=(
            "status",
            "as_of",
            "institutional",
            "margin",
            "official_market",
            "official_market_aggregate",
            "institutional_per_stock",
            "margin_per_stock",
            "summary",
            "coverage",
            "missing",
            "warnings",
        ),
        default_limit=20,
        title="Taiwan market chips",
        description=(
            "Taiwan market-level institutional and margin context from completed "
            "official datasets."
        ),
        markets=("TW",),
        frequency="daily",
        unit_semantics="field_defined_shares_or_twd",
        event_time_basis="taiwan_trade_date",
    ),
    CapabilitySpec(
        capability_id="screening.ranking",
        schema_version="tw.screening.ranking.v2",
        market_schema_versions=(("US", "us.screening.ranking.v2"),),
        market_contracts=(("US", {"title": "US completed-session equity ranking",
            "description": "Ranks comparable constituents by one-session price return from the dated US EOD universe.",
            "frequency": "daily", "event_time_basis": "us_completed_trade_date", "unit_semantics": "percent_price_return",
            "fill_operations": {}, "refresh_strategies": {"market": "cache_only"},
            "parameter_schema": {"type": "object", "additionalProperties": False, "properties": {
                "metric": {"type": "string", "enum": ["price_return_pct"]},
                "window": {"type": "integer", "minimum": 1, "maximum": 1}, "offset": {"type": "integer", "minimum": 0},
                "sort_order": {"type": "string", "enum": ["asc", "desc"]}}}}),),
        domain="screening",
        slot="screening_ranking",
        scopes=("market",),
        paths=("compact.screening.ranking", "data.screening.ranking"),
        fields=(
            "kind",
            "version",
            "snapshot_id",
            "status",
            "metric",
            "unit",
            "frequency",
            "sort_order",
            "tie_policy",
            "window",
            "universe",
            "pagination",
            "require_complete_window",
            "min_observed_periods",
            "incomplete_window_policy",
            "rows",
            "incomplete_rows",
            "as_of",
            "generated_at",
            "cache_policy",
            "missing",
            "warnings",
        ),
        default_fields=(
            "snapshot_id",
            "status",
            "metric",
            "unit",
            "sort_order",
            "tie_policy",
            "window",
            "universe",
            "pagination",
            "require_complete_window",
            "min_observed_periods",
            "incomplete_window_policy",
            "rows",
            "as_of",
            "cache_policy",
            "missing",
            "warnings",
        ),
        default_limit=200,
        title="Completed-session stock screening ranking",
        description=(
            "Deterministic ranking over the cached active TWSE/TPEx ordinary-stock "
            "universe. Reads only local normalized data and never triggers an "
            "implicit full-market refresh."
        ),
        markets=("TW", "US"),
        parameter_schema={
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": [
                        "foreign_investor_net_shares",
                        "investment_trust_net_shares",
                        "margin_balance_change_pct",
                    ],
                    "default": "foreign_investor_net_shares",
                },
                "window": {
                    "type": "integer",
                    "enum": [1, 5, 10, 20],
                    "default": 1,
                },
                "sort_order": {
                    "type": "string",
                    "enum": ["asc", "desc"],
                    "default": "desc",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 5000,
                    "default": 0,
                },
                "require_complete_window": {
                    "type": "boolean",
                    "default": True,
                },
                "min_observed_periods": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                },
                "incomplete_window_policy": {
                    "type": "string",
                    "enum": [
                        "exclude",
                        "include_and_flag",
                        "separate_section",
                    ],
                    "default": "exclude",
                },
                "universe": {
                    "type": "object",
                    "properties": {
                        "markets": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": ["TWSE", "TPEX"],
                            },
                            "maxItems": 2,
                            "default": ["TWSE", "TPEX"],
                        },
                        "stock_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 2500,
                        },
                        "exclude_stock_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 2500,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        frequency="daily",
        unit_semantics="metric_defined_shares_or_percent",
        event_time_basis="taiwan_completed_trade_date",
        side_effect_policy="cache_read_only_no_refresh",
    ),
    CapabilitySpec(
        capability_id="screening.coverage",
        market_schema_versions=(("US", "us.screening.coverage.v2"),),
        market_contracts=(("US", {"title": "US completed-session screening coverage",
            "description": "Eligible same-source price returns and the full dated US listed-equity denominator.",
            "frequency": "daily", "event_time_basis": "us_completed_trade_date", "unit_semantics": "counts_and_ratio",
            "fill_operations": {}, "refresh_strategies": {"market": "cache_only"}}),),
        domain="screening",
        slot="screening_coverage",
        scopes=("market",),
        paths=("compact.screening.coverage", "data.screening.coverage"),
        fields=(
            "kind",
            "version",
            "snapshot_id",
            "status",
            "metric",
            "dataset",
            "unit",
            "frequency",
            "requested_window_trade_days",
            "available_window_trade_days",
            "window_start",
            "window_end",
            "expected_window_start",
            "expected_window_end",
            "missing_trade_dates",
            "universe_count",
            "eligible_count",
            "covered_count",
            "complete_window_count",
            "partial_window_count",
            "missing_count",
            "reconciliation",
            "coverage_ratio",
            "is_full_market_request",
            "is_full_requested_universe",
            "markets",
            "instrument_types",
            "dedupe_policy",
            "cache_policy",
            "as_of",
            "missing",
            "warnings",
        ),
        default_fields=(
            "snapshot_id",
            "status",
            "metric",
            "dataset",
            "unit",
            "requested_window_trade_days",
            "available_window_trade_days",
            "window_start",
            "window_end",
            "expected_window_start",
            "expected_window_end",
            "missing_trade_dates",
            "universe_count",
            "covered_count",
            "complete_window_count",
            "partial_window_count",
            "missing_count",
            "reconciliation",
            "coverage_ratio",
            "is_full_market_request",
            "is_full_requested_universe",
            "markets",
            "instrument_types",
            "dedupe_policy",
            "cache_policy",
            "as_of",
            "missing",
            "warnings",
        ),
        default_limit=20,
        title="Completed-session stock screening coverage",
        description=(
            "Coverage and provenance for the screening snapshot returned by "
            "screening.ranking, including universe, window, and cache policy."
        ),
        markets=("TW", "US"),
        frequency="daily",
        unit_semantics="counts_and_ratio",
        event_time_basis="taiwan_completed_trade_date",
        side_effect_policy="cache_read_only_no_refresh",
    ),
    CapabilitySpec(
        capability_id="research.trade_setup", schema_version="tw.trade_setup.math.v1",
        domain="research", slot="research_trade_setup", scopes=("market",), markets=("TW",),
        paths=("compact.research.trade_setup", "data.research.trade_setup"),
        fields=taiwan_swing_research.SETUP_FIELDS, default_fields=taiwan_swing_research.SETUP_FIELDS,
        default_limit=2, title="Taiwan proposed trade setup calculator",
        description="Pure F03 evaluator. Supply setup.symbol/date/direction/entry/stop/targets/quantity, 10/15-session horizon and explicit cost assumptions. Missing costs remain unknown; proposed only, never an order or trigger.",
        parameter_schema=taiwan_swing_research.parameter_schema(taiwan_swing_research.TradeSetupParameters),
        unit_semantics="TWD_shares_and_gross_net_RR", event_time_basis="caller_scenario_date",
        side_effect_policy="pure_read_only",
    ),
    CapabilitySpec(
        capability_id="research.trade_eligibility", schema_version="tw.trade_eligibility.v1",
        domain="research", slot="research_trade_eligibility", scopes=("market",), markets=("TW",),
        paths=("compact.research.trade_eligibility", "data.research.trade_eligibility"),
        fields=taiwan_swing_research.ELIGIBILITY_FIELDS, default_fields=taiwan_swing_research.ELIGIBILITY_FIELDS,
        default_limit=100, title="Taiwan swing event and regulation eligibility",
        description="F04 bounded existing event/regulation cache reader for an explicit stock_id, market, cutoff and 10/15-session entry window. Broker borrow, funding and current quote remain unknown without backend evidence.",
        parameter_schema=taiwan_swing_research.parameter_schema(taiwan_swing_research.EligibilityRequest),
        event_time_basis="holding_sessions_and_receipt_cutoff", side_effect_policy="cache_read_only_no_refresh",
    ),
    CapabilitySpec(
        capability_id="screening.price_map", schema_version="tw.screening.price_map.v1",
        domain="screening", slot="screening_price_map", scopes=("market",), markets=("TW",),
        paths=("compact.screening.price_map", "data.screening.price_map"),
        fields=("kind", "version", "status", "freshness_status", "computed_at", "as_of", "empty_result_is_valid", "decision_usable", "zone_side",
                "structure_timeframe", "relation", "lane", "expected_basis_date", "rows", "coverage", "pagination",
                "facts_usable", "facts_usable_for_ranking", "intraday_research_usable", "execution_grade_usable",
                "cache_policy", "missing", "warnings", "source_refs"),
        default_fields=("status", "freshness_status", "computed_at", "structure_timeframe", "relation", "lane", "empty_result_is_valid", "decision_usable", "zone_side",
                        "expected_basis_date", "rows", "coverage", "pagination", "facts_usable_for_ranking",
                        "intraday_research_usable", "execution_grade_usable", "cache_policy", "missing", "warnings"),
        default_limit=200, title="Taiwan Price Map screening",
        description="Cache-only screening over revisioned zones and canonical actual, indicative or completed_daily observations. Completed daily uses finalized official close positions only; it cannot confirm intraday touching, reactions or retests.",
        parameter_schema={
            "type": "object", "properties": {
                "timeframe": {"type": "string", "enum": ["daily", "weekly", "monthly"], "default": "daily"},
                "zone_side": {"type": "string", "enum": ["any", "upside", "downside"], "default": "any"},
                "relation": {"type": "string", "enum": ["near_zone", "touching", "above_zone", "below_zone", "support_reaction", "resistance_reaction", "breakout_retest", "breakdown_retest", "within_zone"], "default": "near_zone"},
                "lane": {"type": "string", "enum": ["actual", "indicative", "completed_daily"], "default": "actual"},
                "near_pct": {"type": "number", "minimum": 0, "maximum": 5, "default": 0.5},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 0},
                "universe": {"type": "object", "properties": {
                    "markets": {"type": "array", "items": {"type": "string", "enum": ["TWSE", "TPEX"]}, "minItems": 1, "maxItems": 2},
                    "stock_ids": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 20}, "maxItems": 2500},
                }, "additionalProperties": False},
            }, "additionalProperties": False,
        },
        writes_cache=False,
        unit_semantics="TWD_per_share_and_percent_distance", event_time_basis="completed_structure_and_current_observation",
        side_effect_policy="scheduler_owned_cache_read_only",
    ),
    CapabilitySpec(
        capability_id="screening.intraday",
        schema_version="tw.screening.intraday.v2",
        domain="screening",
        slot="screening_intraday",
        scopes=("market",),
        paths=(
            "compact.screening.intraday",
            "data.screening.intraday",
        ),
        fields=(
            "lane",
            "provisional",
            "price_semantics",
            "decision_usable",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "expected_trade_date",
            "applicability_status",
            "reason_code",
            "kind",
            "version",
            "status",
            "freshness_status",
            "session_semantics",
            "metric",
            "unit",
            "frequency",
            "sort_order",
            "rows",
            "pagination",
            "coverage",
            "observed_trade_date",
            "event_time",
            "computed_at",
            "data_mode",
            "is_intraday",
            "cache_policy",
            "missing",
            "warnings",
        ),
        default_fields=(
            "lane",
            "provisional",
            "price_semantics",
            "decision_usable",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "expected_trade_date",
            "applicability_status",
            "reason_code",
            "status",
            "freshness_status",
            "session_semantics",
            "metric",
            "unit",
            "sort_order",
            "rows",
            "pagination",
            "coverage",
            "observed_trade_date",
            "event_time",
            "computed_at",
            "data_mode",
            "cache_policy",
            "missing",
            "warnings",
        ),
        default_limit=200,
        title="Taiwan intraday stock screening",
        description=(
            "Deterministic ranking over scheduler-owned Taiwan rolling "
            "intraday stock state, with current-trade eligibility applied before pagination. "
            "VWAP is unavailable without canonical session volume-weighted evidence; "
            "order_book_imbalance is unsupported by the full-market producer. "
            "The read path is cache-only and never fans out to per-stock providers."
        ),
        markets=("TW",),
        parameter_schema={
            "type": "object",
            "properties": {
                "lane": {"type": "string", "enum": ["actual", "indicative"],
                    "description": "Indicative auction observations are provisional and never decision or execution usable. Omitted group lane follows the backend market session; omitted screening lane is actual."},
                "metric": {
                    "type": "string",
                    "enum": [
                        "change_pct",
                        "estimated_trade_value",
                        "cumulative_volume_lots",
                        "distance_from_high_pct",
                        "rebound_from_low_pct",
                        "five_minute_return",
                        "fifteen_minute_return",
                        "intraday_range_pct",
                        "vwap_deviation_pct",
                        "order_book_imbalance",
                    ],
                    "description": (
                        "order_book_imbalance requests return unsupported (no full-market depth producer); "
                        "vwap_deviation_pct returns unavailable until canonical session VWAP is materialized."
                    ),
                    "default": "change_pct",
                },
                "sort_order": {
                    "type": "string",
                    "enum": ["asc", "desc"],
                    "default": "desc",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 5000,
                    "default": 0,
                },
                "universe": {
                    "type": "object",
                    "properties": {
                        "markets": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": ["TWSE", "TPEX"],
                            },
                            "maxItems": 2,
                        },
                        "stock_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 2500,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        frequency="rolling_minute_state",
        unit_semantics="metric_defined_twd_lots_percent_or_ratio",
        event_time_basis="taiwan_provider_event_time",
        side_effect_policy="scheduler_owned_cache_read_only",
    ),
    CapabilitySpec(
        capability_id="market.hot_groups",
        schema_version="tw.market.hot_groups.v1",
        domain="screening",
        slot="market_hot_groups",
        scopes=("market",),
        paths=(
            "compact.screening.hot_groups",
            "data.screening.hot_groups",
        ),
        fields=(
            "schema_version",
            "market",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "is_full_market",
            "industries",
            "lane",
            "provisional",
            "price_semantics",
            "decision_usable",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "kind",
            "version",
            "status",
            "groups",
            "group_count",
            "exchange_industry_group_count",
            "watchlist_group_count",
            "snapshot_version",
            "snapshot_id",
            "coverage",
            "currency",
            "trade_value_unit",
            "trade_value_is_estimate",
            "membership_provenance",
            "observed_trade_date",
            "expected_observation_date",
            "latest_completed_trade_date",
            "session_phase",
            "session_semantics",
            "freshness_status",
            "facts_usable",
            "current_for_requested_session",
            "is_complete",
            "ranking_scope",
            "event_time",
            "computed_at",
            "data_mode",
            "is_intraday",
            "missing",
            "warnings",
        ),
        default_fields=(
            "schema_version",
            "market",
            "sample_only",
            "expected_trade_date",
            "reference_trade_date",
            "evaluated_at",
            "classification_coverage",
            "counts",
            "provenance",
            "limitations",
            "intraday",
            "is_intraday",
            "is_full_market",
            "industries",
            "lane",
            "provisional",
            "price_semantics",
            "decision_usable",
            "facts_usable_for_ranking",
            "observation_received_freshness",
            "last_trade_recency",
            "intraday_research_usable",
            "execution_grade_usable",
            "status",
            "groups",
            "group_count",
            "exchange_industry_group_count",
            "watchlist_group_count",
            "snapshot_version",
            "snapshot_id",
            "coverage",
            "currency",
            "trade_value_unit",
            "trade_value_is_estimate",
            "membership_provenance",
            "observed_trade_date",
            "expected_observation_date",
            "latest_completed_trade_date",
            "session_phase",
            "session_semantics",
            "freshness_status",
            "facts_usable",
            "current_for_requested_session",
            "is_complete",
            "ranking_scope",
            "event_time",
            "computed_at",
            "data_mode",
            "missing",
            "warnings",
        ),
        default_limit=100,
        title="Market hot groups",
        description=(
            "Intraday industry and user-curated watchlist group metrics with "
            "explicit membership provenance; group membership is never "
            "inferred by the answer model."
        ),
        markets=("TW", "US"),
        market_schema_versions=(("US", "us.market.hot_groups.v2"),),
        market_contracts=(("US", {"title": "US completed-session leading industry groups",
            "description": "Ranked groups from the materialized US daily sector and industry distribution; member coverage and dispersion qualify each group.",
            "frequency": "daily", "unit_semantics": "percent_counts_and_ratios",
            "event_time_basis": "us_completed_trade_date",
            "parameter_schema": {"type": "object", "properties": {}, "additionalProperties": False}}),),
        market_scopes=(("US", ("market",)),),
        parameter_schema={
            "type": "object",
            "properties": {
                "lane": {"type": "string", "enum": ["actual", "indicative"],
                    "description": "Indicative auction observations are provisional and never decision or execution usable. Omitted group lane follows the backend market session; omitted screening lane is actual."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                }
            },
            "additionalProperties": False,
        },
        frequency="rolling_minute_state",
        unit_semantics="group_returns_counts_twd_and_ratios",
        event_time_basis="taiwan_provider_event_time",
        side_effect_policy="scheduler_owned_cache_read_only",
    ),
    CapabilitySpec(
        capability_id="market.volume_state",
        market_schema_versions=(("US", "us.market.volume_state.v2"),),
        market_contracts=(("US", {"title": "US completed-session stock volume",
            "description": "Sum of selected providers' reported share volumes for the dated US equity universe, with per-source totals and coverage.",
            "frequency": "daily", "event_time_basis": "us_completed_trade_date",
            "unit_semantics": "provider_reported_shares", "fill_operations": {},
            "refresh_strategies": {"market": "cache_only"}, "side_effect_policy": "read_only"}),),
        domain="volume",
        slot="market_volume",
        scopes=("market",),
        paths=("compact.volume_state", "data.volume_state"),
        fields=(
            "unit", "observed_volume_shares", "covered_count", "universe_count", "source_totals",
            "kind",
            "as_of",
            "trade_date",
            "status",
            "session_status",
            "comparison_minute",
            "calculation_basis",
            "currency",
            "trade_value_unit",
            "current_cumulative_trade_value",
            "available_cumulative_trade_value",
            "trade_value_available",
            "trade_value_complete",
            "trade_value_qualification",
            "trade_value_status",
            "included_markets",
            "missing_markets",
            "trade_value_estimate",
            "trade_value_estimate_method",
            "current_value_source",
            "trade_value_freshness",
            "latest_trade_value_attempt",
            "trade_value_coverage_status",
            "trade_value_authority_status",
            "previous_minute_cumulative_trade_value",
            "one_minute_trade_value_change",
            "field_status",
            "same_time_baseline_5d",
            "same_time_baseline_20d",
            "comparison_identity",
            "baseline_readiness_status",
            "available_sample_days",
            "baseline_diagnostics",
            "expected_5d_ready_after_sessions",
            "expected_20d_ready_after_sessions",
            "next_fill",
            "history_trade_dates",
            "markets",
            "warnings",
            "limitations",
            "source_refs",
        ),
        default_fields=(
            "unit", "observed_volume_shares", "covered_count", "universe_count", "source_totals",
            "as_of",
            "trade_date",
            "status",
            "session_status",
            "comparison_minute",
            "calculation_basis",
            "currency",
            "trade_value_unit",
            "current_cumulative_trade_value",
            "available_cumulative_trade_value",
            "trade_value_available",
            "trade_value_complete",
            "trade_value_qualification",
            "trade_value_coverage_status",
            "trade_value_authority_status",
            "trade_value_status",
            "included_markets",
            "missing_markets",
            "current_value_source",
            "trade_value_freshness",
            "latest_trade_value_attempt",
            "previous_minute_cumulative_trade_value",
            "one_minute_trade_value_change",
            "field_status",
            "same_time_baseline_5d",
            "same_time_baseline_20d",
            "comparison_identity",
            "baseline_readiness_status",
            "available_sample_days",
            "baseline_diagnostics",
            "expected_5d_ready_after_sessions",
            "expected_20d_ready_after_sessions",
            "next_fill",
            "markets",
            "warnings",
            "limitations",
        ),
        default_limit=20,
        title="Market volume state by market and measurement basis",
        fill_operations=(("market", "market.index_summary_refresh"),),
        description=(
            "Taiwan same-time cumulative market trade-value state and historical "
            "pace baselines."
        ),
        markets=("TW", "US"),
        frequency="intraday",
        unit_semantics="TWD",
        event_time_basis="taiwan_market_event_time",
    ),
    CapabilitySpec(
        capability_id="derivatives.positioning",
        domain=None,
        slot="institutional_position",
        scopes=("tw_futures",),
        paths=("compact",),
        fields=(
            "institutional_position",
            "options_sentiment",
            "market_chip_trend",
        ),
        default_fields=(
            "institutional_position",
            "options_sentiment",
            "market_chip_trend",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="derivatives.structure",
        domain=None,
        slot="derivatives",
        scopes=("tw_futures",),
        paths=("compact.derivatives", "data.derivatives"),
        fields=(
            "status",
            "as_of",
            "expected_trade_date",
            "is_stale",
            "stale",
            "release_status",
            "retry",
            "options_chain",
            "large_traders",
            "term_structure",
            "contract_months",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "as_of",
            "expected_trade_date",
            "is_stale",
            "stale",
            "release_status",
            "retry",
            "options_chain",
            "large_traders",
            "term_structure",
            "contract_months",
            "missing",
            "warnings",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="watchlist.groups", domain="watchlist", slot="watchlist_groups",
        scopes=("us_watchlist",), markets=("US",),
        paths=("compact.watchlist_groups", "data.watchlist_groups"),
        fields=("status", "groups", "total_groups", "matched_count", "pagination", "as_of", "source"),
        default_fields=("status", "groups", "total_groups", "matched_count", "pagination", "as_of", "source"),
        default_limit=20, title="US watchlist directory",
        description="Discover configured US watchlist group IDs and names to select a group for ranking, coverage or Radar.",
        parameter_schema={"type": "object", "properties": {"search": {"type": "string"},
                          "offset": {"type": "integer", "minimum": 0}},
                          "additionalProperties": False},
        side_effect_policy="read_only",
    ),
    CapabilitySpec(
        capability_id="watchlist.ranking",
        domain=None,
        slot="ranking",
        scopes=("watchlist", "us_watchlist", "jp_watchlist", "kr_watchlist"),
        paths=("compact.ranking", "data.ranking"),
        fields=(
            "rank_by",
            "sort_order",
            "requested_stock_count",
            "requested_symbol_count",
            "ranked_count",
            "no_data_count",
            "error_count",
            "trade_date",
            "target_trade_date",
            "underlying_trade_date",
            "is_current",
            "is_live",
            "is_full",
            "coverage_ratio",
            "ranking_semantics",
            "current_stock_count",
            "stale_stock_count",
            "result_count",
            "returned_count",
            "results",
        ),
        default_fields=(
            "rank_by",
            "sort_order",
            "requested_stock_count",
            "requested_symbol_count",
            "ranked_count",
            "no_data_count",
            "error_count",
            "trade_date",
            "target_trade_date",
            "underlying_trade_date",
            "is_current",
            "is_live",
            "is_full",
            "coverage_ratio",
            "ranking_semantics",
            "stale_stock_count",
            "returned_count",
            "results",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="watchlist.radar",
        schema_version="omi.watchlist.radar.v2",
        domain=None,
        slot="radar",
        scopes=("watchlist", "us_watchlist", "jp_watchlist", "kr_watchlist"),
        paths=("compact.radar", "data.radar"),
        fields=(
            "mode",
            "requested_stock_count",
            "ranked_count",
            "matched_count",
            "radar_count",
            "returned_count",
            "no_data_count",
            "error_count",
            "trade_date",
            "target_trade_date",
            "is_current",
            "current_stock_count",
            "stale_stock_count",
            "cache_status",
            "snapshot_id",
            "snapshot_date",
            "calculated_at",
            "data_limitations",
            "radar_engine",
            "radar_v2_summary",
            "buckets",
            "results",
        ),
        default_fields=(
            "mode",
            "ranked_count",
            "matched_count",
            "radar_count",
            "returned_count",
            "no_data_count",
            "error_count",
            "trade_date",
            "is_current",
            "stale_stock_count",
            "cache_status",
            "snapshot_id",
            "snapshot_date",
            "calculated_at",
            "data_limitations",
            "radar_engine",
            "radar_v2_summary",
            "buckets",
            "results",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="watchlist.coverage",
        domain=None,
        slot="data_quality",
        scopes=("watchlist", "us_watchlist", "jp_watchlist", "kr_watchlist"),
        paths=("compact.evidence_coverage", "compact.resources"),
        fields=(
            "institutional",
            "margin",
            "revenue",
            "financial",
            "broker_branch",
            "requested_symbol_count",
            "ranked_count",
            "no_data_count",
            "radar_result_count",
            "include_intraday",
            "intraday_result_count",
        ),
        default_fields=(
            "institutional",
            "margin",
            "revenue",
            "financial",
            "broker_branch",
            "requested_symbol_count",
            "ranked_count",
            "no_data_count",
            "radar_result_count",
            "include_intraday",
            "intraday_result_count",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="portfolio.summary",
        domain=None,
        slot="data_quality",
        scopes=("portfolio",),
        paths=("data.summary", "compact.resources"),
        fields=(
            "holding_count",
            "revision", "latest_observation", "unconfirmed_positions", "missing_cost_count", "valued_scope_count", "truncated",
            "priced_holding_count",
            "missing_price_count",
            "stale_price_count",
            "market_counts",
            "currencies",
        ),
        default_fields=(
            "holding_count",
            "revision", "latest_observation", "unconfirmed_positions", "missing_cost_count", "valued_scope_count", "truncated",
            "priced_holding_count",
            "missing_price_count",
            "stale_price_count",
            "market_counts",
            "currencies",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="portfolio.holdings",
        domain=None,
        slot="holdings",
        scopes=("portfolio",),
        paths=("data.holdings",),
        fields=(
            "id",
            "position_id", "account_ref", "position_type", "side", "quantity_unit", "revision", "source",
            "observed_at", "reconciliation_status", "confirmed", "gross_exposure", "signed_exposure",
            "scope_revision", "has_position_context", "has_entry_price", "source_as_of", "confirmed_at",
            "source_updated_at", "cost_basis", "broker_observation", "price_facts_usable", "price_research_usable", "price_limitations",
            "market",
            "symbol",
            "display_name",
            "quantity",
            "currency",
            "cost_amount",
            "average_cost",
            "latest_price",
            "price_as_of",
            "price_age_days",
            "price_provider",
            "price_source",
            "market_value",
            "unrealized_pnl",
            "unrealized_pnl_pct",
            "weight_within_currency",
        ),
        default_fields=(
            "id", "position_id", "account_ref", "position_type", "side", "quantity_unit", "revision", "source",
            "observed_at", "reconciliation_status", "confirmed", "gross_exposure", "signed_exposure",
            "scope_revision", "has_position_context", "has_entry_price", "source_as_of", "confirmed_at",
            "source_updated_at", "cost_basis", "broker_observation", "price_facts_usable", "price_research_usable", "price_limitations",
            "market",
            "symbol",
            "display_name",
            "quantity",
            "currency",
            "cost_amount",
            "average_cost",
            "latest_price",
            "price_as_of",
            "price_age_days",
            "market_value",
            "unrealized_pnl",
            "unrealized_pnl_pct",
            "weight_within_currency",
        ),
        default_limit=50,
    ),
    CapabilitySpec(
        capability_id="portfolio.valuation",
        domain=None,
        slot="valuation",
        scopes=("portfolio",),
        paths=("data.valuation", "compact.resources.valuation"),
        fields=(
            "revision", "unconfirmed_positions", "truncated", "gross_exposure_by_currency", "signed_exposure_by_currency",
            "cost_by_currency",
            "market_value_by_currency",
            "unrealized_pnl_by_currency",
            "cross_currency_total",
        ),
        default_fields=(
            "revision", "unconfirmed_positions", "truncated", "gross_exposure_by_currency", "signed_exposure_by_currency",
            "cost_by_currency",
            "market_value_by_currency",
            "unrealized_pnl_by_currency",
            "cross_currency_total",
        ),
        default_limit=20,
    ),
    CapabilitySpec(
        capability_id="macro.series",
        fill_operations=(("us_macro", "us.refresh_macro_series"),),
        writes_cache=True,
        domain=None,
        slot="series_metadata",
        scopes=("us_macro",),
        paths=("data.series",),
        fields=(
            "by_series",
            "series_id",
            "series_name",
            "metadata_status",
            "missing_fields",
            "latest_observation_date", "series_updated_at", "provider_checked_at",
            "unit",
            "frequency",
            "provider",
        ),
        default_fields=(
            "by_series",
            "series_id",
            "series_name",
            "metadata_status",
            "missing_fields",
            "latest_observation_date", "series_updated_at", "provider_checked_at",
            "unit",
            "frequency",
            "provider",
        ),
        default_limit=1,
    ),
    CapabilitySpec(
        capability_id="macro.observations",
        fill_operations=(("us_macro", "us.refresh_macro_series"),),
        writes_cache=True,
        domain=None,
        slot="observations",
        scopes=("us_macro",),
        paths=("data.observations",),
        fields=(
            "series_id",
            "observation_date",
            "value",
            "unit",
            "frequency",
            "provider",
            "fetched_at",
        ),
        default_fields=(
            "series_id",
            "observation_date",
            "value",
            "unit",
            "frequency",
            "provider",
        ),
        default_limit=24,
    ),
    CapabilitySpec(
        capability_id="resource.metadata",
        domain=None,
        slot="identity",
        scopes=("resource_asset",),
        paths=("data.instrument", "compact.resources.instrument"),
        fields=(
            "symbol",
            "display_name",
            "name",
            "asset_class",
            "provider",
            "provider_status",
            "currency",
            "quote_asset",
            "timezone",
            "watch_only",
        ),
        default_fields=(
            "symbol",
            "display_name",
            "asset_class",
            "provider",
            "provider_status",
            "currency",
            "quote_asset",
            "watch_only",
        ),
        default_limit=1,
    ),
    CapabilitySpec(
        capability_id="crypto.order_book",
        domain="order_book",
        slot="flows_liquidity",
        scopes=("crypto_asset", "crypto_market"),
        paths=("compact.order_book", "data.order_book", "data.order_books"),
        fields=(
            "as_of",
            "provider",
            "exchange",
            "symbol",
            "instrument_type",
            "depth_limit",
            "bid",
            "ask",
            "best_bid_price",
            "best_bid_size",
            "best_ask_price",
            "best_ask_size",
            "spread",
            "spread_pct",
            "bids",
            "asks",
            "event_time",
            "fetched_at",
            "source",
            "freshness",
        ),
        default_fields=(
            "provider",
            "symbol",
            "instrument_type",
            "depth_limit",
            "best_bid_price",
            "best_bid_size",
            "best_ask_price",
            "best_ask_size",
            "spread",
            "spread_pct",
            "event_time",
            "fetched_at",
            "freshness",
        ),
        default_limit=10,
        fill_operations=(("crypto_asset", "crypto.refresh_order_book"),),
    ),
    CapabilitySpec(
        capability_id="crypto.derivatives",
        domain="derivatives",
        slot="derivatives",
        scopes=("crypto_asset", "crypto_market"),
        paths=("compact.derivatives", "data.derivatives"),
        fields=(
            "as_of",
            "provider",
            "exchange",
            "symbol",
            "instrument_type",
            "mark_price",
            "index_price",
            "funding_rate",
            "next_funding_time",
            "open_interest",
            "open_interest_value",
            "long_short_ratio",
            "liquidations",
            "event_time",
            "fetched_at",
            "source",
            "freshness",
        ),
        default_fields=(
            "provider",
            "symbol",
            "instrument_type",
            "mark_price",
            "index_price",
            "funding_rate",
            "next_funding_time",
            "open_interest",
            "open_interest_value",
            "event_time",
            "fetched_at",
            "long_short_ratio",
            "liquidations",
            "freshness",
        ),
        default_limit=10,
        fill_operations=(("crypto_asset", "crypto.refresh_derivatives"),),
    ),
    CapabilitySpec(
        capability_id="diagnostics.capabilities",
        domain="capability_status",
        slot="data_quality",
        scopes=("capability_status",),
        paths=("compact",),
        fields=(
            "kind",
            "version",
            "target",
            "summary",
            "capabilities",
            "provider_contracts",
            "capability_registry",
            "resolutions",
            "slots",
            "missing",
            "warnings",
        ),
        default_fields=(
            "kind",
            "version",
            "target",
            "summary",
            "capabilities",
            "provider_contracts",
            "capability_registry",
            "missing",
            "warnings",
        ),
        default_limit=100,
    ),
    CapabilitySpec(
        capability_id="diagnostics.data_freshness",
        domain="freshness",
        slot="data_quality",
        scopes=("data_freshness",),
        paths=("compact",),
        fields=(
            "kind",
            "version",
            "target",
            "status",
            "tables",
            "resources",
            "freshness_by_domain",
            "health_dimensions",
            "as_of_by_domain",
            "slots",
        ),
        default_fields=(
            "kind",
            "version",
            "target",
            "status",
            "resources",
            "freshness_by_domain",
            "health_dimensions",
            "as_of_by_domain",
        ),
        default_limit=50,
    ),
    CapabilitySpec(
        capability_id="diagnostics.source_health",
        schema_version="omi.diagnostics.source_health.v1",
        domain="source_health",
        slot="data_quality",
        scopes=("*",),
        paths=(
            "compact.source_health",
            "data.source_health",
            "freshness.source_health",
            "data",
        ),
        fields=(
            "status",
            "as_of",
            "filters",
            "summary",
            "resolved_datasets",
            "entries",
            "problems_preview",
            "provider_events",
            "warnings",
            "freshness",
            "slots",
            "compact",
            "returned_count",
            "truncated",
            "is_partial",
        ),
        default_fields=(
            "status",
            "as_of",
            "filters",
            "summary",
            "resolved_datasets",
            "entries",
            "problems_preview",
            "provider_events",
            "warnings",
            "freshness",
            "returned_count",
            "truncated",
            "is_partial",
        ),
        default_limit=200,
        parameter_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                "dataset": {"type": "string", "minLength": 1},
                "stock_id": {"type": "string", "minLength": 1},
                "index_id": {"type": "string", "enum": ["TAIEX", "TPEX"]},
            },
        },
    ),
    CapabilitySpec(
        capability_id="source.health",
        domain="source_health",
        slot="data_quality",
        scopes=("*",),
        paths=("compact.source_health", "data.source_health", "freshness.source_health"),
        fields=(
            "status",
            "as_of",
            "entries",
            "summary",
            "provider_events",
            "warnings",
        ),
        default_fields=("status", "as_of", "summary", "warnings"),
        default_limit=20,
        deprecated=True,
        replacement_capabilities=("diagnostics.source_health",),
    ),
    CapabilitySpec(
        capability_id="data.freshness",
        domain=None,
        slot="data_quality",
        scopes=("*",),
        paths=("freshness",),
        fields=(
            "status",
            "as_of",
            "is_current",
            "expected_date",
            "expected_dates",
            "datasets",
            "missing",
            "warnings",
        ),
        default_fields=(
            "status",
            "as_of",
            "is_current",
            "expected_date",
            "expected_dates",
            "datasets",
            "missing",
            "warnings",
        ),
        default_limit=20,
    ),
)

CAPABILITY_RESOLUTION_REGISTRY = (
    capability_resolution_registry.build_capability_resolution_registry(
        CAPABILITY_SPECS,
        operation_produced_capabilities=FILL_OPERATION_PRODUCED_CAPABILITIES,
        operations_writing_cache=FILL_OPERATIONS_WRITING_CACHE,
    )
)


def canonical_fill_operation_produced_capabilities() -> dict[str, tuple[str, ...]]:
    """Return the current public operation ownership map.

    This remains a function instead of a frozen import-time constant so parity
    and failure-path tests can safely patch the legacy mapping without creating
    a second, silently stale source of truth.
    """

    return capability_resolution_registry.canonical_operation_produces(
        FILL_OPERATION_PRODUCED_CAPABILITIES
    )


def canonical_executable_fill_operations() -> frozenset[str]:
    return frozenset(canonical_fill_operation_produced_capabilities())


def canonical_fill_operations_writing_cache() -> frozenset[str]:
    return frozenset(FILL_OPERATIONS_WRITING_CACHE) | (
        capability_resolution_registry.COMPOSITE_OPERATIONS_WRITING_CACHE
    )


def public_refresh_strategy_for_resolution_mode(
    resolution_mode: str,
) -> str:
    return {
        "reader_fetch": "reader_fetch",
        "granular_fill": "granular_tool",
        "composite_fill": "composite_tool",
        "scheduler_cache": "scheduler_owned",
        "derived": "derived",
    }.get(resolution_mode, "cache_only")
CAPABILITIES = {spec.capability_id: spec for spec in CAPABILITY_SPECS}
CAPABILITY_ALIASES = {
    "source.health": "diagnostics.source_health",
}

DOMAIN_CAPABILITIES = {
    "quote": ("quote.snapshot",),
    "intraday": ("intraday.bars",),
    "chart": ("daily.ohlcv",),
    "technical": ("technical.structure",),
    "chips": (
        "chips.institutional",
        "chips.margin",
        "ownership.distribution",
        "market.chips",
    ),
    "ownership": (
        "ownership.distribution",
        "ownership.insider_transactions",
    ),
    "fundamentals": (
        "fundamentals.revenue",
        "fundamentals.financials",
    ),
    "broker_branch": ("broker_branch.summary",),
    "cross_market": (
        "cross_market.overnight",
        "cross_market.relations",
        "cross_market.parity",
        "market.cross_market",
    ),
    "derivatives": (
        "crypto.derivatives",
        "derivatives.positioning",
        "derivatives.structure",
    ),
    "breadth": ("market.breadth",),
    "indices": ("market.indices",),
    "sectors": ("market.sectors",),
    "index_contributions": ("market.index_contributions",),
    "volume": ("market.volume_state",),
    "sample_ranking": ("market.sample_ranking",),
    "screening": (
        "screening.ranking",
        "screening.coverage",
        "screening.intraday",
        "screening.price_map",
        "market.hot_groups",
    ),
    "hot_groups": ("market.hot_groups",),
    "events": (
        "events.upcoming",
        "events.history",
        "events.calendar",
    ),
    "regulation": (
        "regulation.disposition",
        "regulation.trading_restrictions",
    ),
    "source_health": ("source.health",),
    "freshness": ("data.freshness",),
}
SCOPE_DOMAIN_CAPABILITIES = {
    "market": {
        "events": ("events.calendar",),
        "cross_market": ("market.cross_market",),
        "chips": (
            "market.institutional_flow",
            "market.margin_short",
        ),
    },
    "stock": {
        "quote": ("quote.snapshot",),
        "events": ("events.upcoming", "events.history"),
        "regulation": (
            "regulation.disposition",
            "regulation.trading_restrictions",
        ),
        "cross_market": (
            "cross_market.overnight",
            "cross_market.relations",
            "cross_market.parity",
        ),
    },
    "us_stock": {
        "chips": ("ownership.insider_transactions",),
        "ownership": ("ownership.insider_transactions",),
    },
    "tw_futures": {
        # Futures volume is contract-count data. The cumulative session value
        # remains on quote.snapshot, while intraday.bars exposes interval
        # contract volume. It must not fall through to the cash-market
        # market.volume_state capability.
        "volume": ("intraday.bars",),
    },
}


def _string_list(value: Any, *, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple, set)):
        raise ValueError(f"{name} must be an array of strings.")
    output: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        if text not in output:
            output.append(text)
    return tuple(output)


SCOPE_MARKETS = {
    "market": "TW",
    "stock": "TW",
    "watchlist": "TW",
    "tw_index": "TW",
    "tw_futures": "TW",
    "us_stock": "US",
    "us_watchlist": "US",
    "us_macro": "US",
    "jp_stock": "JP",
    "jp_index": "JP",
    "jp_watchlist": "JP",
    "kr_stock": "KR",
    "kr_index": "KR",
    "kr_watchlist": "KR",
    "crypto_market": "CRYPTO",
    "crypto_asset": "CRYPTO",
    "resource_asset": "RESOURCE",
}


def _target_market(scope_type: str, target_market: str | None) -> str | None:
    normalized = str(target_market or "").strip().upper()
    if normalized in {"TWSE", "TPEX", "TAIWAN"}:
        return "TW"
    if normalized:
        return normalized
    return SCOPE_MARKETS.get(scope_type)


def _compatible(
    spec: CapabilitySpec,
    scope_type: str,
    target_market: str | None = None,
) -> bool:
    if "*" not in spec.scopes and scope_type not in spec.scopes:
        return False
    if not spec.markets:
        return True
    normalized_market = _target_market(scope_type, target_market)
    market_scopes = dict(spec.market_scopes).get(normalized_market)
    if market_scopes is not None and scope_type not in market_scopes:
        return False
    return normalized_market in spec.markets


def capability_supported_for_target(
    capability_id: str,
    *,
    scope_type: str,
    target_market: str | None = None,
) -> bool:
    """Return registry-owned scope/market eligibility for an outward capability."""

    spec = CAPABILITIES.get(capability_id)
    return bool(
        spec
        and _compatible(
            spec,
            scope_type,
            target_market,
        )
    )


def _default_capabilities(scope_type: str, question_intent: str, target_market: str | None = None) -> tuple[str, ...]:
    if scope_type == "capability_status":
        return ("target.identity", "diagnostics.capabilities")
    if scope_type == "source_health":
        return ("target.identity", "diagnostics.source_health")
    if scope_type == "data_freshness":
        return ("target.identity", "diagnostics.data_freshness")
    if question_intent == "quote":
        if scope_type == "stock":
            return (
                "target.identity",
                "quote.snapshot",
                "data.freshness",
            )
        return ("target.identity", "quote.snapshot", "data.freshness")
    if question_intent == "regulation":
        return (
            "target.identity",
            "regulation.disposition",
            "regulation.trading_restrictions",
            "data.freshness",
        )
    if question_intent == "broker_branch":
        return (
            "target.identity",
            "quote.snapshot",
            "broker_branch.summary",
            "data.freshness",
        )
    if question_intent == "cross_market" and scope_type == "stock":
        return (
            "target.identity",
            "cross_market.overnight",
            "cross_market.relations",
            "cross_market.parity",
            "data.freshness",
        )
    if scope_type in {"crypto_asset", "crypto_market"}:
        return (
            "target.identity",
            "quote.snapshot",
            "intraday.bars",
            "crypto.order_book",
            "data.freshness",
        )
    if scope_type == "market":
        if str(target_market or "").upper() == "US":
            return ("target.identity", "market.indices", "market.breadth", "market.sectors", "data.freshness")
        return (
            "target.identity",
            "market.breadth",
            "screening.ranking",
            "screening.coverage",
            "market.cross_market",
            "market.volume_state",
            "data.freshness",
        )
    if scope_type == "tw_futures":
        return (
            "target.identity",
            "quote.snapshot",
            "daily.ohlcv",
            "technical.structure",
            "derivatives.positioning",
            "derivatives.structure",
            "data.freshness",
        )
    if scope_type in {"watchlist", "us_watchlist", "jp_watchlist", "kr_watchlist"}:
        return (
            "target.identity",
            "watchlist.ranking",
            "watchlist.radar",
            "watchlist.coverage",
            "data.freshness",
        )
    if scope_type == "portfolio":
        return (
            "target.identity",
            "portfolio.summary",
            "portfolio.holdings",
            "portfolio.valuation",
            "data.freshness",
        )
    if scope_type == "us_macro":
        return (
            "target.identity",
            "macro.series",
            "macro.observations",
            "data.freshness",
        )
    if scope_type == "resource_asset":
        return (
            "target.identity",
            "resource.metadata",
            "quote.snapshot",
            "daily.ohlcv",
            "technical.structure",
            "data.freshness",
        )
    if scope_type in {"tw_index", "jp_index", "kr_index"}:
        return (
            "target.identity",
            "quote.snapshot",
            "market.breadth",
            "data.freshness",
        )
    if scope_type == "us_stock":
        return (
            "target.identity",
            "company.profile",
            "quote.snapshot",
            "daily.ohlcv",
            "technical.indicators",
            "technical.structure",
            "fundamentals.financials",
            "corporate.actions",
            "market.short_volume",
            "data.freshness",
        )
    if scope_type in ALL_STOCK_SCOPES:
        return (
            "target.identity",
            "quote.snapshot",
            "daily.ohlcv",
            "technical.structure",
            "data.freshness",
        )
    return ("target.identity", "data.freshness")


def _capabilities_from_domains(
    domains: tuple[str, ...],
    *,
    scope_type: str | None = None,
) -> tuple[str, ...]:
    output: list[str] = []
    for domain in domains:
        scoped_capabilities = SCOPE_DOMAIN_CAPABILITIES.get(
            str(scope_type or ""),
            {},
        )
        for capability_id in scoped_capabilities.get(
            domain,
            DOMAIN_CAPABILITIES.get(domain, ()),
        ):
            if capability_id not in output:
                output.append(capability_id)
    return tuple(output)


def _canonical_capability_id(capability_id: Any) -> str:
    normalized = str(capability_id or "").strip()
    return CAPABILITY_ALIASES.get(normalized, normalized)


def _canonicalize_capability_mapping(
    raw_mapping: Any,
    *,
    name: str,
) -> Any:
    if raw_mapping is None or not isinstance(raw_mapping, dict):
        return raw_mapping
    output: dict[str, Any] = {}
    for raw_key, value in raw_mapping.items():
        key = _canonical_capability_id(raw_key)
        if key in output and output[key] != value:
            raise ValueError(
                f"{name} provides conflicting values for capability alias {raw_key} "
                f"and canonical capability {key}."
            )
        output[key] = value
    return output


CAPABILITY_FIELD_COMPANIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "daily.ohlcv": {
        "points": ("volume_unit", "trade_value_unit", "currency"),
    },
}


def _normalized_fields(
    raw_fields: Any,
    *,
    selected: tuple[str, ...],
    ignored_capabilities: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    if raw_fields is None:
        return {}
    if not isinstance(raw_fields, dict):
        raise ValueError("selection.fields must be an object keyed by capability id.")
    output: dict[str, list[str]] = {}
    for capability_id, raw_values in raw_fields.items():
        normalized_id = str(capability_id or "").strip()
        spec = CAPABILITIES.get(normalized_id)
        if spec is None:
            raise ValueError(f"Unknown capability in selection.fields: {normalized_id}")
        if normalized_id in ignored_capabilities:
            continue
        if normalized_id not in selected:
            raise ValueError(
                f"selection.fields references unselected capability: {normalized_id}"
            )
        fields = _string_list(
            raw_values,
            name=f"selection.fields.{normalized_id}",
        )
        unknown_fields = [field for field in fields if field not in spec.fields]
        if unknown_fields:
            raise ValueError(
                f"Unsupported field(s) for {normalized_id}: {', '.join(unknown_fields)}"
            )
        effective_fields = list(fields)
        for trigger_field, companion_fields in CAPABILITY_FIELD_COMPANIONS.get(
            normalized_id,
            {},
        ).items():
            if trigger_field not in effective_fields:
                continue
            for companion_field in companion_fields:
                if companion_field not in effective_fields:
                    effective_fields.append(companion_field)
        output[normalized_id] = effective_fields
    return output


def _normalized_limits(
    raw_limits: Any,
    *,
    ignored_capabilities: frozenset[str] = frozenset(),
    clamp: bool = True,
) -> dict[str, int]:
    if raw_limits is None:
        return {}
    if not isinstance(raw_limits, dict):
        raise ValueError("selection.limits must be an object.")
    output: dict[str, int] = {}
    allowed_aliases = {"intraday.points", "daily.points", "history.points"}
    for raw_key, raw_value in raw_limits.items():
        key = str(raw_key or "").strip()
        if key not in CAPABILITIES and key not in allowed_aliases:
            raise ValueError(f"Unknown selection limit key: {key}")
        if key in ignored_capabilities:
            continue
        if isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise ValueError(f"selection.limits.{key} must be an integer.")
        output[key] = (
            max(1, min(raw_value, MAX_CAPABILITY_LIMIT))
            if clamp
            else raw_value
        )
    return output


def _validate_parameter_value(
    value: Any,
    *,
    schema: dict[str, Any],
    path: str,
) -> Any:
    expected_type = str(schema.get("type") or "").strip()
    if expected_type == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object.")
        properties = schema.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        required = {
            str(item)
            for item in schema.get("required", [])
            if str(item).strip()
        }
        missing = sorted(required - set(value))
        if missing:
            raise ValueError(
                f"{path} is missing required parameter(s): {', '.join(missing)}"
            )
        if schema.get("additionalProperties") is False:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                raise ValueError(
                    f"{path} contains unsupported parameter(s): "
                    + ", ".join(unknown)
                )
        return {
            key: _validate_parameter_value(
                item,
                schema=(
                    properties.get(key)
                    if isinstance(properties.get(key), dict)
                    else {}
                ),
                path=f"{path}.{key}",
            )
            for key, item in value.items()
        }
    if expected_type == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path} must be an array.")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            raise ValueError(f"{path} must contain at most {max_items} items.")
        item_schema = schema.get("items")
        item_schema = item_schema if isinstance(item_schema, dict) else {}
        return [
            _validate_parameter_value(
                item,
                schema=item_schema,
                path=f"{path}[{index}]",
            )
            for index, item in enumerate(value)
        ]
    if expected_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path} must be a string.")
        normalized = value.strip()
        if schema.get("format") == "date":
            try:
                date.fromisoformat(normalized)
            except ValueError as exc:
                raise ValueError(
                    f"{path} must use YYYY-MM-DD."
                ) from exc
        if "enum" in schema and normalized not in schema["enum"]:
            raise ValueError(
                f"{path} must be one of: "
                + ", ".join(str(item) for item in schema["enum"])
            )
        return normalized
    if expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{path} must be an integer.")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(
                f"{path} must be one of: "
                + ", ".join(str(item) for item in schema["enum"])
            )
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, int) and value < minimum:
            raise ValueError(f"{path} must be at least {minimum}.")
        if isinstance(maximum, int) and value > maximum:
            raise ValueError(f"{path} must be at most {maximum}.")
        return value
    if expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{path} must be a number.")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(
                f"{path} must be one of: "
                + ", ".join(str(item) for item in schema["enum"])
            )
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            raise ValueError(f"{path} must be at least {minimum}.")
        if isinstance(maximum, (int, float)) and value > maximum:
            raise ValueError(f"{path} must be at most {maximum}.")
        return value
    if expected_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean.")
        return value
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(
            f"{path} must be one of: "
            + ", ".join(str(item) for item in schema["enum"])
        )
    return value


def _normalized_parameters(
    raw_parameters: Any,
    *,
    selected: tuple[str, ...],
    target_market: str | None = None,
    ignored_capabilities: frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    if raw_parameters is None:
        raw_parameters = {}
    if not isinstance(raw_parameters, dict):
        raise ValueError(
            "selection.parameters must be an object keyed by capability id."
        )
    output: dict[str, dict[str, Any]] = {}
    for capability_id, raw_value in raw_parameters.items():
        normalized_id = str(capability_id or "").strip()
        spec = CAPABILITIES.get(normalized_id)
        if spec is None:
            raise ValueError(
                f"Unknown capability in selection.parameters: {normalized_id}"
            )
        if normalized_id in ignored_capabilities:
            continue
        if normalized_id not in selected:
            raise ValueError(
                "selection.parameters references unselected capability: "
                f"{normalized_id}"
            )
        if not isinstance(raw_value, dict):
            raise ValueError(
                f"selection.parameters.{normalized_id} must be an object."
            )
        schema = dict(spec.market_contracts).get(str(target_market or "").upper(), {}).get("parameter_schema", spec.parameter_schema)
        if not schema:
            if raw_value:
                raise ValueError(
                    f"{normalized_id} does not accept parameters."
                )
            output[normalized_id] = {}
            continue
        normalized_parameters = _validate_parameter_value(
            raw_value,
            schema=schema,
            path=f"selection.parameters.{normalized_id}",
        )
        if normalized_id in {"technical.indicators", "technical.structure"}:
            # Typed cross-field constraints belong to the original Market owner.
            validated = TechnicalReadScope.model_validate(normalized_parameters)
            if normalized_id == "technical.structure" and validated.view != "snapshot":
                raise ValueError("technical.structure supports snapshot; use technical.indicators for series/detail.")
            normalized_parameters = validated.model_dump(mode="json", exclude_unset=True, exclude_none=True)
        if normalized_id in {
            "events.calendar",
            "events.history",
            "events.upcoming",
        }:
            date_from = normalized_parameters.get("date_from")
            date_to = normalized_parameters.get("date_to")
            if (
                date_from
                and date_to
                and date.fromisoformat(date_to)
                < date.fromisoformat(date_from)
            ):
                raise ValueError(
                    f"selection.parameters.{normalized_id}.date_to "
                    "must not precede date_from."
                )
        if normalized_id == "screening.ranking":
            window = int(normalized_parameters.get("window") or 1)
            min_observed = normalized_parameters.get(
                "min_observed_periods"
            )
            if min_observed is not None and int(min_observed) > window:
                raise ValueError(
                    "selection.parameters.screening.ranking."
                    "min_observed_periods must not exceed window."
                )
        output[normalized_id] = normalized_parameters
    for capability_id in selected:
        if capability_id in {"research.trade_setup", "research.trade_eligibility"}:
            output[capability_id] = taiwan_swing_research.validate_parameters(
                capability_id, output.get(capability_id, {}),
            )
    return output


def normalize_selection(
    *,
    selection: dict[str, Any] | None,
    output: str | None,
    realtime_policy: str | None,
    payload_level: str,
    scope_type: str,
    question_intent: str,
    target_market: str | None = None,
    requested_domains: tuple[str, ...] = (),
    excluded_domains: tuple[str, ...] = (),
    requested_capabilities: tuple[str, ...] = (),
    excluded_capabilities: tuple[str, ...] = (),
) -> dict[str, Any]:
    original_raw = selection if isinstance(selection, dict) else {}
    deprecated_aliases: list[dict[str, str]] = []

    def canonicalize_list(values: Any, *, name: str) -> tuple[str, ...]:
        output: list[str] = []
        for capability_id in _string_list(values, name=name):
            canonical_id = _canonical_capability_id(capability_id)
            if canonical_id != capability_id:
                alias_record = {
                    "alias": capability_id,
                    "canonical_capability": canonical_id,
                    "status": "deprecated_alias",
                }
                if alias_record not in deprecated_aliases:
                    deprecated_aliases.append(alias_record)
            if canonical_id not in output:
                output.append(canonical_id)
        return tuple(output)

    raw = {
        **original_raw,
        "fields": _canonicalize_capability_mapping(
            original_raw.get("fields"),
            name="selection.fields",
        ),
        "limits": _canonicalize_capability_mapping(
            original_raw.get("limits"),
            name="selection.limits",
        ),
        "parameters": _canonicalize_capability_mapping(
            original_raw.get("parameters"),
            name="selection.parameters",
        ),
    }
    explicit_include = canonicalize_list(
        original_raw.get("required") or original_raw.get("include"),
        name="selection.include",
    )
    explicit_optional = canonicalize_list(
        original_raw.get("optional"),
        name="selection.optional",
    )
    explicit_exclude = canonicalize_list(
        original_raw.get("exclude"),
        name="selection.exclude",
    )
    requested_capabilities = canonicalize_list(
        requested_capabilities,
        name="requested_capabilities",
    )
    excluded_capabilities = canonicalize_list(
        excluded_capabilities,
        name="excluded_capabilities",
    )
    if scope_type in DIAGNOSTIC_SCOPES:
        # Diagnostic targets describe OMI itself.  Natural-language mentions of
        # market domains (for example, "法人、融資、技術面") are inventory labels,
        # not a request to attach stock capabilities to the diagnostic target.
        requested_domains = ()
        excluded_domains = ()
        requested_capabilities = ()
        excluded_capabilities = ()
    requested_specific_domains = {
        CAPABILITIES[capability_id].domain
        for capability_id in requested_capabilities
        if capability_id in CAPABILITIES
    }
    legacy_include = (
        ()
        if scope_type in DIAGNOSTIC_SCOPES
        else tuple(
            capability_id
            for capability_id in _capabilities_from_domains(
                tuple(
                    domain
                    for domain in requested_domains
                    if domain not in requested_specific_domains
                ),
                scope_type=scope_type,
            )
            if _compatible(
                CAPABILITIES[capability_id],
                scope_type,
                target_market,
            )
        )
    )
    legacy_exclude = tuple(
        capability_id
        for capability_id in _capabilities_from_domains(
            tuple(
                domain
                for domain in excluded_domains
                if domain not in requested_specific_domains
            ),
            scope_type=scope_type,
        )
        if _compatible(
            CAPABILITIES[capability_id],
            scope_type,
            target_market,
        )
    )
    has_explicit_capability_selection = any(
        key in original_raw
        for key in ("required", "include", "optional")
    )
    auto_planning_requested = original_raw.get("auto_planning") is True
    explicit_selection_locked = (
        has_explicit_capability_selection
        and not auto_planning_requested
    )
    required = list(explicit_include)
    optional = list(explicit_optional)
    if not explicit_selection_locked:
        if not required:
            required.extend(
                capability_id
                for capability_id in _default_capabilities(
                    scope_type,
                    question_intent,
                    target_market,
                )
                if _compatible(
                    CAPABILITIES[capability_id],
                    scope_type,
                    target_market,
                )
            )
        required.extend(legacy_include)
        required.extend(
            capability_id
            for capability_id in requested_capabilities
            if capability_id in CAPABILITIES
            and _compatible(
                CAPABILITIES[capability_id],
                scope_type,
                target_market,
            )
        )
    inferred_excluded = (*legacy_exclude, *excluded_capabilities)
    if explicit_selection_locked:
        explicitly_selected = {*explicit_include, *explicit_optional}
        inferred_excluded = tuple(
            capability_id
            for capability_id in inferred_excluded
            if capability_id not in explicitly_selected
        )
    excluded = list(
        dict.fromkeys((*explicit_exclude, *inferred_excluded))
    )

    mandatory_capabilities = (
        ("target.identity",)
        if scope_type in DIAGNOSTIC_SCOPES
        else ("target.identity", "data.freshness")
    )
    for mandatory in mandatory_capabilities:
        if mandatory not in required:
            required.insert(0 if mandatory == "target.identity" else len(required), mandatory)
        if mandatory in excluded:
            excluded.remove(mandatory)

    unknown = [
        capability_id
        for capability_id in (*required, *optional, *excluded)
        if capability_id not in CAPABILITIES
    ]
    if unknown:
        raise ValueError(f"Unknown capability id(s): {', '.join(dict.fromkeys(unknown))}")

    unsupported_capabilities: list[dict[str, Any]] = []

    def record_unsupported(
        capability_id: str,
        *,
        requested_as: str,
        request_source: str,
    ) -> None:
        if capability_id not in CAPABILITIES:
            return
        spec = CAPABILITIES[capability_id]
        if _compatible(spec, scope_type, target_market):
            return
        if any(
            item.get("capability") == capability_id
            for item in unsupported_capabilities
        ):
            return
        scope_supported = (
            "*" in spec.scopes or scope_type in spec.scopes
        )
        normalized_market = _target_market(scope_type, target_market)
        reason_code = (
            "unsupported_market"
            if scope_supported and spec.markets
            else "unsupported_target_scope"
        )
        unsupported_capabilities.append(
            {
                "capability": capability_id,
                "status": "unsupported",
                "reason_code": reason_code,
                "requested_as": requested_as,
                "request_source": request_source,
                "target_scope": scope_type,
                "target_market": normalized_market,
                "supported_scopes": list(spec.scopes),
                "supported_markets": list(spec.markets),
                "message": (
                    f"{capability_id} is not supported for target "
                    f"scope={scope_type}, market={normalized_market or 'unspecified'}."
                ),
            }
        )

    for capability_id in required:
        record_unsupported(
            capability_id,
            requested_as="required",
            request_source=(
                "explicit_selection"
                if capability_id in explicit_include
                else "derived_selection"
            ),
        )
    for capability_id in optional:
        record_unsupported(
            capability_id,
            requested_as="optional",
            request_source=(
                "explicit_selection"
                if capability_id in explicit_optional
                else "nlp_inferred"
            ),
        )
    if not explicit_selection_locked:
        for capability_id in requested_capabilities:
            record_unsupported(
                capability_id,
                requested_as="required",
                request_source="nlp_inferred",
            )
        # A requested domain is a broad NLP inference, not an explicit request
        # for every capability registered under that domain.  ``legacy_include``
        # already adds only target-compatible members.  Recording the remaining
        # members as unsupported would create phantom required capabilities and
        # incorrectly block an otherwise valid answer.

    unsupported_ids = frozenset(
        str(item["capability"]) for item in unsupported_capabilities
    )
    unmet_required_capabilities = [
        dict(item)
        for item in unsupported_capabilities
        if item.get("requested_as") == "required"
    ]
    required = [
        capability_id
        for capability_id in required
        if capability_id not in unsupported_ids
    ]
    optional = [
        capability_id
        for capability_id in optional
        if capability_id not in unsupported_ids
    ]

    required = [
        capability_id
        for capability_id in dict.fromkeys(required)
        if capability_id not in excluded
    ]
    optional = [
        capability_id
        for capability_id in dict.fromkeys(optional)
        if capability_id not in excluded and capability_id not in required
    ]
    selected = tuple((*required, *optional))
    fields = _normalized_fields(
        raw.get("fields"),
        selected=selected,
        ignored_capabilities=unsupported_ids,
    )
    limits = _normalized_limits(
        raw.get("limits"),
        ignored_capabilities=unsupported_ids,
    )
    requested_limits = _normalized_limits(
        raw.get("limits"),
        ignored_capabilities=unsupported_ids,
        clamp=False,
    )
    # Validate explicit technical intent before unsupported capabilities are
    # filtered. Otherwise a non-TW caller can silently lose its basis/seed scope.
    raw_parameters = raw.get("parameters")
    if scope_type != "stock" and isinstance(raw_parameters, dict) and any(
        key in raw_parameters for key in ("technical.indicators", "technical.structure")
    ):
        raise ValueError("Technical read scopes are currently supported only for TW stock targets; other targets retain their existing contract.")
    parameters = _normalized_parameters(
        raw.get("parameters"),
        selected=selected,
        target_market=_target_market(scope_type, target_market),
        ignored_capabilities=unsupported_ids,
    )

    requested_output = str(
        output or raw.get("output") or ""
    ).strip().lower() or None
    if requested_output is not None and requested_output not in OUTPUT_MODES:
        raise ValueError(
            f"output must be one of: {', '.join(sorted(OUTPUT_MODES))}"
        )
    output_mode = requested_output
    output_override_reason = None
    if scope_type in DIAGNOSTIC_SCOPES:
        if requested_output not in {None, "evidence_only"}:
            output_override_reason = "diagnostic_scope_forces_evidence_only"
        output_mode = "evidence_only"
    elif not output_mode:
        output_mode = (
            "evidence_only"
            if question_intent in {"quote", "data_freshness", "regulation"}
            else "decision_with_evidence"
        )

    realtime = str(realtime_policy or raw.get("realtime_policy") or "prefer_live").strip().lower()
    if realtime not in REALTIME_POLICIES:
        raise ValueError(
            "realtime_policy must be one of: "
            + ", ".join(sorted(REALTIME_POLICIES))
        )

    raw_max_bytes = raw.get("max_response_bytes")
    default_max_response_bytes = DEFAULT_RESPONSE_BYTES.get(
        payload_level,
        DEFAULT_RESPONSE_BYTES["compact"],
    )
    adaptive_max_response_bytes = ADAPTIVE_RESPONSE_BYTE_CEILINGS.get(
        payload_level,
        ADAPTIVE_RESPONSE_BYTE_CEILINGS["compact"],
    )
    requested_max_response_bytes = None
    max_response_bytes = default_max_response_bytes
    response_budget_source = "payload_default_adaptive"
    if raw_max_bytes is not None:
        if isinstance(raw_max_bytes, bool) or not isinstance(raw_max_bytes, int):
            raise ValueError("selection.max_response_bytes must be an integer.")
        requested_max_response_bytes = raw_max_bytes
        max_response_bytes = max(
            MIN_RESPONSE_BYTES,
            min(raw_max_bytes, MAX_RESPONSE_BYTES),
        )
        adaptive_max_response_bytes = max_response_bytes
        response_budget_source = "caller_explicit"

    capability_origins: dict[str, dict[str, str]] = {}
    for capability_id in (*required, *optional):
        if capability_id in explicit_include:
            origin = "explicit_required"
            requested_as = "required"
        elif capability_id in explicit_optional:
            origin = "explicit_optional"
            requested_as = "optional"
        elif capability_id in mandatory_capabilities:
            origin = "target_required"
            requested_as = "required"
        elif capability_id in (*legacy_include, *requested_capabilities):
            origin = "nlp_inferred"
            requested_as = (
                "optional"
                if explicit_selection_locked
                else "required"
            )
        else:
            origin = "auto_planned"
            requested_as = (
                "required"
                if capability_id in required
                else "optional"
            )
        capability_origins[capability_id] = {
            "origin": origin,
            "requested_as": requested_as,
        }

    return {
        "version": public_contract.CAPABILITY_SELECTION_VERSION,
        "output": output_mode,
        "requested_output": requested_output,
        "effective_output": output_mode,
        "output_override_reason": output_override_reason,
        "realtime_policy": realtime,
        "target_market": _target_market(scope_type, target_market),
        "required": required,
        "optional": optional,
        "excluded": excluded,
        "fields": fields,
        "limits": limits,
        "requested_limits": requested_limits,
        "parameters": parameters,
        "capability_origins": capability_origins,
        "inference_policy": (
            "explicit_selection_locked"
            if explicit_selection_locked
            else "auto_planning_enabled"
            if auto_planning_requested
            else "automatic_selection"
        ),
        "unsupported_capabilities": unsupported_capabilities,
        "unmet_required_capabilities": unmet_required_capabilities,
        "deprecated_aliases": deprecated_aliases,
        "max_response_bytes": max_response_bytes,
        "requested_max_response_bytes": requested_max_response_bytes,
        "default_max_response_bytes": default_max_response_bytes,
        "effective_max_response_bytes": max_response_bytes,
        "max_response_ceiling_bytes": adaptive_max_response_bytes,
        "response_budget_source": response_budget_source,
    }


def capability_catalog(
    *,
    scope_type: str | None = None,
    target_market: str | None = None,
) -> list[dict[str, Any]]:
    market = _target_market(scope_type or "", target_market)
    return [
        spec.as_public_dict(target_market=market)
        for spec in CAPABILITY_SPECS
        if (not market or not spec.markets or market in spec.markets)
        and (not scope_type or _compatible(spec, scope_type, market))
    ]


def capability_resolution_catalog(
    *,
    scope_type: str | None = None,
    capability_id: str | None = None,
) -> list[dict[str, Any]]:
    return capability_resolution_registry.resolution_catalog(
        CAPABILITY_RESOLUTION_REGISTRY,
        scope_type=scope_type,
        capability_id=capability_id,
    )


def capability_resolution_for(
    *,
    scope_type: str,
    capability_id: str,
    target_market: str | None = None,
) -> capability_resolution_registry.CapabilityResolutionSpec | None:
    base = CAPABILITY_RESOLUTION_REGISTRY.get((scope_type, capability_id))
    return capability_resolution_registry.market_resolution(base, target_market=target_market)


def domains_for_selection(selection: dict[str, Any]) -> tuple[str, ...]:
    output: list[str] = []
    for capability_id in list(selection.get("required") or []) + list(
        selection.get("optional") or []
    ):
        spec = CAPABILITIES.get(str(capability_id))
        if spec is None or spec.domain is None or spec.domain in output:
            continue
        output.append(spec.domain)
    return tuple(output)


def _path_value(source: dict[str, Any], path: str) -> Any:
    value: Any = source
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _project_fields(
    value: Any,
    *,
    fields: tuple[str, ...],
    limit: int,
) -> Any:
    if isinstance(value, dict):
        selected = (
            {field: value[field] for field in fields if field in value}
            if fields
            else dict(value)
        )
        return {
            key: _bounded_value(item, limit=limit)
            for key, item in selected.items()
        }
    if isinstance(value, list) and fields:
        return [
            {
                field: _bounded_value(item[field], limit=limit)
                for field in fields
                if isinstance(item, dict) and field in item
            }
            if isinstance(item, dict)
            else _bounded_value(item, limit=limit)
            for item in value[-limit:]
        ]
    return _bounded_value(value, limit=limit)


def _bounded_value(value: Any, *, limit: int, depth: int = 0) -> Any:
    if depth >= 64:
        return {
            "projection_status": "truncated",
            "reason": "maximum_nesting_depth_exceeded",
            "maximum_depth": 64,
        }
    if isinstance(value, list):
        bounded = value[-limit:] if len(value) > limit else value
        return [
            _bounded_value(item, limit=limit, depth=depth + 1)
            for item in bounded
        ]
    if isinstance(value, dict):
        return {
            str(key): _bounded_value(item, limit=limit, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, str) and len(value) > 4_000:
        return value[:4_000]
    return value


def _normalize_intraday_order(value: dict[str, Any]) -> dict[str, Any]:
    output = dict(value)
    for key in ("points", "bars"):
        rows = output.get(key)
        if not isinstance(rows, list):
            continue
        output[key] = sorted(rows, key=series_point_sort_key)
        output["sort_order"] = "asc"
    rows = (
        output.get("points")
        if isinstance(output.get("points"), list)
        else output.get("bars")
        if isinstance(output.get("bars"), list)
        else []
    )
    if rows and isinstance(rows[-1], dict):
        output["latest_point"] = rows[-1]
        output["event_time"] = (
            series_point_time(rows[-1])
            or output.get("event_time")
            or output.get("selected_event_at")
        )
    return output


def _canonical_intraday_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    series = value.get("series")
    if not isinstance(series, dict):
        return _normalize_intraday_order(value)

    selected_key: str | None = None
    selected: dict[str, Any] = {}
    for key in ("1m", "5m"):
        candidate = series.get(key)
        if isinstance(candidate, dict) and (
            candidate.get("points")
            or candidate.get("bars")
            or candidate.get("latest")
            or candidate.get("returned_point_count")
        ):
            selected_key = key
            selected = candidate
            break
    if not selected:
        for key, candidate in series.items():
            if isinstance(candidate, dict):
                selected_key = str(key)
                selected = candidate
                break
    if not selected:
        return value

    output = {
        key: item
        for key, item in value.items()
        if key != "series"
    }
    output.setdefault("interval", selected.get("interval") or selected_key)
    for key in (
        "session",
        "session_scope",
        "materialization_state",
        "requested_trade_date",
        "session_coverage",
        "series_coverage",
        "coverage_status",
        "truncated",
        "is_partial",
        "is_historical",
        "session_phase",
        "market_phase",
        "capability_expectation",
        "current_source_status",
        "bar_source_status",
        "source_status",
        "current_session_expected",
        "current_session_satisfied",
        "expected_trade_date",
        "event_trade_date",
        "provider_snapshot_freshness",
        "trade_recency",
        "trade_state",
        "market_status",
        "official_close_status",
        "delivery_status",
        "is_current_session",
        "requested_interval",
        "source_interval",
        "effective_interval",
        "interval_status",
        "sampling_mode",
        "original_point_count",
        "point_count",
        "returned_point_count",
        "points",
        "bars",
        "latest",
        "bar_time",
        "open_price",
        "high_price",
        "low_price",
        "close_price",
        "base_volume",
        "base_volume_unit",
        "volume_unit",
        "canonical_volume_unit",
        "provider_volume_unit",
        "volume_conversion",
        "volume_scope",
        "bar_volume_sum_shares",
        "bar_volume_sum_lots",
        "bar_volume_trade_date",
        "bar_volume_latest_time",
        "bar_volume_scope",
        "bar_volume_provider",
        "window_volume_sum_shares",
        "window_volume_sum_lots",
        "window_volume_scope",
        "window_trade_date_count",
        "session_cumulative_volume_shares",
        "session_cumulative_volume_lots",
        "session_cumulative_volume_trade_date",
        "session_cumulative_volume_source",
        "session_cumulative_volume_source_field",
        "session_cumulative_volume_event_time",
        "session_cumulative_volume_status",
        "volume_shares",
        "volume_lots",
        "volume_contracts",
        "volume_event_time",
        "cumulative_volume",
        "cumulative_volume_unit",
        "cumulative_volume_contracts",
        "cumulative_volume_shares",
        "cumulative_volume_lots",
        "cumulative_volume_trade_date",
        "cumulative_volume_source",
        "cumulative_volume_source_field",
        "cumulative_volume_event_time",
        "cumulative_volume_status",
        "unallocated_volume_shares",
        "unallocated_volume_lots",
        "volume_reconciliation",
        "cumulative_trade_value",
        "window_trade_value",
        "trade_value_coverage",
        "available_cumulative_trade_value",
        "estimated_cumulative_trade_value",
        "lot_size",
        "quote_volume",
        "quote_volume_unit",
        "currency",
        "price_unit",
        "event_time",
        "fetched_at",
        "received_at",
        "source",
        "provider",
        "freshness",
        "continuity",
        "volume_semantics",
        "volume_status",
        "trade_value_unit",
        "trade_value_status",
        "official_vwap",
        "approx_vwap",
        "vwap_method",
        "vwap_confidence",
        "vwap_volume_scope",
        "aggregation_method",
        "source_point_count",
        "aggregated_point_count",
        "partial_bar_count",
        "cache_status",
        "cache_hit",
        "cache_trade_date",
        "cache_latest_time",
        "cached_count",
        "refreshed_count",
        "fallback_used",
        "market_events",
        "sessions",
        "sort_order",
    ):
        if key not in output and key in selected:
            output[key] = selected[key]
    output = _normalize_intraday_order(output)
    points = output.get("points") if isinstance(output.get("points"), list) else []
    latest_point = (
        selected.get("latest_point")
        if isinstance(selected.get("latest_point"), dict)
        else selected.get("latest")
        if isinstance(selected.get("latest"), dict)
        else points[-1]
        if points
        else None
    )
    if latest_point is not None:
        output["latest_point"] = latest_point
        output["event_time"] = (
            series_point_time(latest_point)
            or output.get("event_time")
        )
    return output


def _canonical_capability_value(
    capability_id: str,
    value: Any,
) -> Any:
    if capability_id == "intraday.bars":
        return _canonical_intraday_value(value)
    if capability_id == "daily.ohlcv" and isinstance(value, dict):
        # Bound history only after chronological ordering, independent of input order.
        return {
            key: sorted(rows, key=series_point_sort_key)
            if key in {"points", "bars"} and isinstance(rows, list) else rows
            for key, rows in value.items()
        }
    if capability_id == "market.sample_ranking" and isinstance(value, dict):
        output = dict(value)
        output["deprecated"] = True
        output["replacement_capabilities"] = [
            "screening.ranking",
            "screening.coverage",
        ]
        output["warnings"] = list(
            dict.fromkeys(
                [
                    *(str(item) for item in output.get("warnings") or []),
                    "market.sample_ranking is deprecated; use screening.ranking and screening.coverage.",
                ]
            )
        )
        return output
    return value


def _reconcile_projected_series_counts(
    capability_id: str,
    value: Any,
    *,
    original_value: Any = None,
) -> Any:
    if not isinstance(value, dict):
        return value
    if capability_id == "diagnostics.source_health":
        entries = value.get("entries")
        projected_entries_present = isinstance(entries, list)
        if not projected_entries_present:
            entries = []
        original_entries = (
            original_value.get("entries")
            if isinstance(original_value, dict)
            and isinstance(original_value.get("entries"), list)
            else []
        )
        if not projected_entries_present and not original_entries:
            return value
        summary = (
            dict(value.get("summary"))
            if isinstance(value.get("summary"), dict)
            else {}
        )
        entry_count = summary.get("total_entry_count")
        if not isinstance(entry_count, int):
            entry_count = summary.get("entry_count")
        if not isinstance(entry_count, int):
            entry_count = (
                len(original_entries)
                if original_entries
                else len(entries)
            )
        total_problem_count = summary.get("total_problem_count")
        if not isinstance(total_problem_count, int):
            total_problem_count = summary.get("problem_count")
        if not isinstance(total_problem_count, int):
            total_problem_count = sum(
                1
                for entry in original_entries
                if isinstance(entry, dict)
                and str(entry.get("status") or "") in SOURCE_HEALTH_PROBLEM_STATUSES
            )
        returned_problem_count = sum(
            1
            for entry in entries
            if isinstance(entry, dict)
            and str(entry.get("status") or "") in SOURCE_HEALTH_PROBLEM_STATUSES
        )
        summary.setdefault("entry_count", entry_count)
        summary["total_entry_count"] = entry_count
        summary.setdefault("matched_entry_count", entry_count)
        summary["returned_entry_count"] = len(entries)
        summary.setdefault("problem_count", total_problem_count)
        summary["total_problem_count"] = total_problem_count
        summary["returned_problem_count"] = returned_problem_count
        problem_entries = [
            entry
            for entry in original_entries
            if isinstance(entry, dict)
            and str(entry.get("status") or "") in SOURCE_HEALTH_PROBLEM_STATUSES
        ]
        value["problems_preview"] = problem_entries[:5]
        value["summary"] = summary
        value["returned_count"] = len(entries)
        value["truncated"] = summary.get("returnable_entry_count", entry_count) > len(entries)
        value["is_partial"] = value["truncated"]
        return value
    if capability_id not in {"intraday.bars", "daily.ohlcv"}:
        return value
    rows = (
        value.get("points")
        if isinstance(value.get("points"), list)
        else value.get("bars")
        if isinstance(value.get("bars"), list)
        else None
    )
    if rows is None:
        return value
    value["returned_point_count"] = len(rows)
    point_count = value.get("point_count")
    if not isinstance(point_count, int):
        point_count = value.get("available_bar_count")
    if isinstance(point_count, int):
        value.setdefault("point_count", point_count)
    value["truncated"] = bool(
        value.get("truncated") is True
        or isinstance(point_count, int)
        and point_count > len(rows)
    )
    if capability_id == "intraday.bars" and rows:
        value["latest_point"] = rows[-1]
        value["event_time"] = (
            series_point_time(rows[-1])
            if isinstance(rows[-1], dict)
            else value.get("selected_event_at")
        )
    return value


def _project_technical_evidence(value: dict[str, Any], *, fields: tuple[str, ...]) -> dict[str, Any]:
    """Preserve quality axes; row limits cannot truncate technical evidence reasons.

    TW's dated provenance uses the same exact semantic grouping as workspace
    research. Numerical snapshots and the full canonical series remain intact.
    No generic recursive list/string truncation applies to this capability.
    """
    bounded = isinstance(value.get("read_scope"), dict)
    if bounded:
        value = project_technical_snapshot(value)
    mandatory = (
        "schema_version", "algorithm_version", "status", "as_of", "price_basis",
        "decision_usable", "coverage_status", "quality", "input_quality", "lineage", "warnings",
        "missing", "limitations", "source_refs", "corporate_action", "method_quality",
        "corporate_action_coverage_by_timeframe", "freshness", "period_completeness",
        "bar_series_fingerprint", "bar_series_revision", "technical_revision",
        "projection_version", "read_scope", "read_page", "detail_read", "read_error", "parameter_contract", "shared_evidence", "shared_evidence_version",
    )
    output = {key: value[key] for key in dict.fromkeys((*fields, *mandatory)) if key in value}
    qualities: dict[int, dict[str, Any]] = {}

    def compact(quality: dict[str, Any]) -> dict[str, Any]:
        identity = id(quality)
        if identity not in qualities:
            qualities[identity] = project_technical_input_quality(
                quality, details_projection="canonical_technical_series",
            )
        return qualities[identity]

    def project_node(node: dict[str, Any]) -> dict[str, Any]:
        result = dict(node)
        quality = node.get("input_quality")
        if isinstance(quality, dict):
            result["input_quality"] = compact(quality)
        lineage = node.get("lineage")
        if isinstance(lineage, dict) and isinstance(lineage.get("limitations"), list):
            grouped = project_technical_input_quality(
                {"canonical_limitations": lineage["limitations"]},
                details_projection="canonical_technical_series",
            )
            if "canonical_limitations_summary" in grouped:
                result["lineage"] = {
                    **lineage, "limitations": grouped["canonical_limitations"],
                    "limitations_summary": {
                        **grouped["canonical_limitations_summary"],
                        "details_field": "input_quality.canonical_limitations",
                    },
                }
        return result

    # Only Taiwan's canonical day-state shape is summarized. US quality and
    # future unknown fields stay verbatim and remain subject to the byte budget.
    output = project_node(output)
    timeframes = output.get("timeframes")
    if isinstance(timeframes, dict):
        output["timeframes"] = {
            key: project_node(snapshot) if isinstance(snapshot, dict) else snapshot
            for key, snapshot in timeframes.items()
        }
    if any("day_state_summary" in quality or "canonical_limitations_summary" in quality
           for quality in qualities.values()) or "limitations_summary" in (output.get("lineage") or {}):
        output["quality_projection"] = {
            "version": "tw.technical.quality_summary.v1",
            "semantics_preserved": True,
            "date_bounds_are_continuous": False,
            "details_endpoint_template": "/api/market/technical/{instrument_id}/series",
            "details_field": "input_quality",
            "details_note": "Read the matching instrument, interval and history range; compare series revision before treating later detail as the same evidence. No automatic detail request is performed.",
        }
    if bounded:
        output["quality_projection"] = {
            **(output.get("quality_projection") or {}), "version": "tw.technical.quality_summary.v2",
            "semantics_preserved": True, "detail_read": value.get("detail_read"),
            "audit_lists": "Count and revision inline; original records available through technical.indicators view=detail.",
        }
    return output


def _tw_stock_structure_view(value: dict, report: dict, requested_fields: tuple[str, ...]) -> dict:
    """Consume the TW stock graph's authority and its separately qualified report fields."""
    independent = report.get("canonical_structure_independent")
    if not isinstance(independent, bool):
        return value
    selected_report_fields = [key for key in ("analysis", "reports") if key in requested_fields]
    if independent:
        if not selected_report_fields:
            return value
        result = {**value, **{key: report[key] for key in selected_report_fields if key in report}}
    else:
        result = dict(report)
        # The report carries its own qualification. Retain the rejected
        # primary's evidence limits without projecting its unqualified levels.
        for key in ("warnings", "limitations", "missing"):
            constraints = list(result.get(key) or [])
            for constraint in value.get(key) or []:
                if constraint not in constraints:
                    constraints.append(constraint)
            if constraints:
                result[key] = constraints
        quality = dict(result.get("quality") or {})
        quality["canonical_structure_independent"] = False
        result["quality"] = quality
    if report.get("report_read_status"):
        result["quality"] = {**(result.get("quality") or {}), "report_read_status": report["report_read_status"]}
    return result


def project_selected_data(
    *,
    response: dict[str, Any],
    selection: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    compact = data.get("compact") if isinstance(data.get("compact"), dict) else {}
    freshness = response.get("freshness")
    if not isinstance(freshness, dict) or not freshness:
        freshness = result.get("freshness")
    if not isinstance(freshness, dict) or not freshness:
        freshness = data.get("freshness")
    freshness = dict(freshness) if isinstance(freshness, dict) else {}
    if freshness:
        freshness.setdefault("as_of", result.get("as_of"))
        if not freshness.get("status"):
            if freshness.get("is_current") is True:
                freshness["status"] = "current"
            elif freshness.get("missing"):
                freshness["status"] = "missing"
            else:
                freshness["status"] = "stale"
    source = {
        "target": response.get("target") or {},
        "result": result,
        "data": data,
        "compact": compact,
        "freshness": freshness,
    }
    projected: dict[str, Any] = {}
    unavailable: list[str] = []
    selected = list(selection.get("required") or []) + list(selection.get("optional") or [])
    field_map = selection.get("fields") if isinstance(selection.get("fields"), dict) else {}
    limit_map = selection.get("limits") if isinstance(selection.get("limits"), dict) else {}
    aliases = {
        "intraday.bars": "intraday.points",
        "daily.ohlcv": "daily.points",
    }
    for capability_id in selected:
        spec = CAPABILITIES[capability_id]
        raw_value = None
        for path in spec.paths:
            raw_value = _path_value(source, path)
            if raw_value not in (None, {}, []):
                break
        if raw_value in (None, {}, []):
            unavailable.append(capability_id)
            continue
        raw_value = _canonical_capability_value(capability_id, raw_value)
        if (capability_id == "technical.structure" and (path.endswith(".structure_v2") or path == "compact.technical")
                and isinstance(raw_value, dict) and isinstance(compact.get("technical"), dict)):
            raw_value = _tw_stock_structure_view(raw_value, compact["technical"], tuple(field_map.get(capability_id) or ()))
        fields = tuple(field_map.get(capability_id) or spec.default_fields)
        if capability_id == "intraday.bars" and isinstance(raw_value, dict):
            # Coverage qualifies the canonical series, independently of the
            # caller's selected values or returned point count.
            fields = tuple(dict.fromkeys((*fields, "coverage_status", "series_coverage", "is_partial",
                "interval", "requested_interval", "source_interval", "effective_interval", "interval_status",
                "requested_trade_date", "expected_trade_date", "session_scope")))
        if capability_id == "market.breadth" and isinstance(raw_value, dict) and raw_value.get("pending_markets"):
            fields = tuple(dict.fromkeys((*fields, "status", "coverage_status", "release_status",
                "pending_markets", "facts_usable", "decision_usable", "limitations")))
        is_us_distribution = (capability_id in {"market.breadth", "market.sectors", "market.hot_groups"}
                              and isinstance(raw_value, dict) and raw_value.get("market") == "US"
                              and raw_value.get("schema_version") == dict(spec.market_schema_versions).get("US"))
        if is_us_distribution:
            fields = tuple(dict.fromkeys((*fields, "schema_version", "market", "sample_only",
                "data_mode", "decision_usable", "coverage", "classification_coverage",
                "expected_trade_date", "reference_trade_date", "as_of", "limitations",
                "counts", "avg_return_pct", "median_return_pct", "provenance", "freshness_status",
                "projection_policy", "group_count")))
        raw_limit = limit_map.get(
            capability_id,
            limit_map.get(aliases.get(capability_id, ""), spec.default_limit),
        )
        if capability_id in {"technical.indicators", "technical.structure"} and isinstance(raw_value, dict):
            projected[capability_id] = _project_technical_evidence(raw_value, fields=fields)
            continue
        if capability_id == "ownership.insider_transactions" and isinstance(raw_value, dict):
            value = {key: raw_value[key] for key in fields if key in raw_value}
            transactions = raw_value.get("transactions") or []
            page = transactions[:int(raw_limit)]
            if "transactions" in value:
                value["transactions"] = page
            if page and "source_refs" in value:
                accessions = {row["accession_number"] for row in page if row.get("accession_number")}
                value["source_refs"] = [ref for ref in value["source_refs"] if ref.get("accession_number") in accessions]
            value["truncated"] = len(transactions) > len(page) or bool((raw_value.get("pagination") or {}).get("next_cursor"))
            projected[capability_id] = value
            continue
        if capability_id == "market.short_volume" and isinstance(raw_value, list):
            # The FINRA owner supplies latest first. Chronological bars take their tail.
            fields = tuple(dict.fromkeys((*fields, "volume_unit", "freshness", "coverage")))
            projected[capability_id] = _project_fields(raw_value[:int(raw_limit)], fields=fields, limit=int(raw_limit))
            continue
        if capability_id == "ownership.distribution" and isinstance(raw_value, dict) and "quarters" in raw_value:
            fields = tuple(dict.fromkeys((*fields, "contract_version", "quarters", "quality", "coverage", "freshness")))
            value = {key: raw_value[key] for key in fields if key in raw_value}
            if "quarters" in value:
                value["quarters"] = value["quarters"][-int(raw_limit):]
            if "managers" in value:
                value["managers"] = value["managers"][:int(raw_limit)]
            projected[capability_id] = value
            continue
        if capability_id in {"research.trade_setup", "research.trade_eligibility"}:
            projected[capability_id] = taiwan_swing_research.project_research_payload(
                capability_id, raw_value, fields=fields, limit=int(raw_limit),
            )
            continue
        if capability_id == "corporate.actions" and isinstance(raw_value, dict) and raw_value.get("schema_version") == "us.corporate.actions.v1":
            value = dict(raw_value)
            value["actions"] = value["actions"][:int(raw_limit)]
            value["result_count"] = len(value["actions"])
            value["truncated"] = value["total_count"] is not None and value["total_count"] > value["result_count"]
            projected[capability_id] = value
            continue
        if is_us_distribution:
            # Group limits apply to leading groups, never recursively to the
            # reference lineage, warnings, or already-bounded member samples.
            value = {key: raw_value[key] for key in fields if key in raw_value}
            group_projection = dict(raw_value.get("group_projection") or {})
            for key in ("items", "industries", "groups"):
                if isinstance(value.get(key), list):
                    available = group_projection.get(key, {}).get("available_count", len(value[key]))
                    value[key] = value[key][:int(raw_limit)]
                    group_projection[key] = {"available_count": available, "returned_count": len(value[key]),
                                             "truncated": available > len(value[key])}
            value["group_projection"] = group_projection
            value["truncated"] = any(item["truncated"] for item in group_projection.values())
            projected[capability_id] = value
            continue
        if capability_id in {"events.history", "events.upcoming"} and isinstance(raw_value, dict):
            # Event owners already define page order (history desc/upcoming asc).
            # Keep that page's head; chronological OHLC series keep their tail.
            value = dict(raw_value)
            rows = raw_value.get("events") or []
            value["events"] = rows[:int(raw_limit)]
            value = _project_fields(value, fields=fields, limit=int(raw_limit))
            returned = len(value.get("events") or [])
            total = raw_value.get("total_count", len(rows))
            value.update(returned_count=returned, result_count=returned, total_count=total,
                         offset=raw_value.get("offset", 0), sort_order=raw_value.get("sort_order"),
                         truncated=raw_value.get("truncated") is True or total > returned)
            projected[capability_id] = value
            continue
        if capability_id == "news.company_documents" or capability_id in atlas_read_contract.READS:
            # The integration already bounds items/bytes. Generic recursive list
            # limits would drop co-mentioned companies or truncate original titles.
            projected[capability_id] = {key: raw_value[key] for key in fields if key in raw_value}
            continue
        if capability_id in {"watchlist.ranking", "watchlist.radar"} and isinstance(raw_value, dict):
            # Ranked results are already ordered by their market owner. Keep
            # leaders; chronological series retain the generic latest-tail rule.
            value = dict(raw_value)
            if isinstance(value.get("results"), list):
                value["results"] = value["results"][:int(raw_limit)]
                value["returned_count"] = len(value["results"])
            projected[capability_id] = _project_fields(value, fields=fields, limit=int(raw_limit))
            continue
        projected[capability_id] = _reconcile_projected_series_counts(
            capability_id,
            _project_fields(
                raw_value,
                fields=fields,
                limit=int(raw_limit),
            ),
            original_value=raw_value,
        )
    return projected, unavailable


def normalize_status(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("status")
    return str(value or "unknown").strip().lower().replace("-", "_").replace(" ", "_")


def status_class(value: Any) -> str:
    status = normalize_status(value)
    if status in READY_STATUSES:
        return "ready"
    if status in LIMITED_STATUSES:
        return "limited"
    if status in NEUTRAL_STATUSES:
        return "neutral"
    return "blocked"


def _projected_returned_count(value: Any, *, included: bool) -> int:
    if not included:
        return 0
    if isinstance(value, list):
        return len(value)
    if not isinstance(value, dict):
        return 1
    if value.get("version") == "tw.swing.screen.v1":
        return len(value.get("candidates") or [])
    for key in (
        "returned_count",
        "returned_point_count",
        "returned_entry_count",
    ):
        count = value.get(key)
        if isinstance(count, int) and not isinstance(count, bool):
            return max(0, count)
    for key in (
        "rows",
        "items",
        "events",
        "actions",
        "entries",
        "points",
        "bars",
        "results",
    ):
        rows = value.get(key)
        if isinstance(rows, list):
            return len(rows)
    return 1


def _canonical_available_count(value: Any, *, included: bool) -> int | None:
    """Return the pre-projection series size when the producer supplied it.

    ``returned_count`` belongs to the consumer projection.  It must never be
    reused as canonical dataset coverage because field/row limits intentionally
    make the outward payload smaller than the available canonical evidence.
    """

    if not included or not isinstance(value, dict):
        return None
    if value.get("version") == "tw.swing.screen.v1":
        return (value.get("coverage") or {}).get("candidate_count")
    for key in (
        "point_count",
        "snapshot_point_count",
        "available_bar_count",
        "available_count",
        "total_count",
    ):
        count = value.get(key)
        if isinstance(count, int) and not isinstance(count, bool):
            return max(0, count)
    return None


def _historical_intraday_fill_state(
    *, scope_type: str, capability_id: str, value: Any,
    realtime_policy: str = "prefer_live",
    current_state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if scope_type == "tw_index" and capability_id == "intraday.bars" and isinstance(value, dict):
        from app.market.trading_calendar import taiwan_presentation_session
        session_date = taiwan_presentation_session(now or datetime.now(timezone.utc))["trade_date"].isoformat()
        coverage = value.get("series_coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        target_date = str(value.get("requested_trade_date") or value.get("expected_trade_date")
            or coverage.get("trade_date") or session_date)
        # The owner evaluated the full window before caller field/point limits.
        # Returned point count cannot attest completeness or create a new gap.
        complete = value.get("is_partial") is False and (
            coverage.get("status") in {"complete_prefix", "complete_session"}
            or coverage.get("requested_coverage_satisfied") is True)
        return {
            "satisfied": complete, "refresh_required": not complete,
            "refresh_possible_now": not complete and target_date == session_date,
            "reason_code": "current_session_intraday" if target_date == session_date else "TW_INDEX_INTRADAY_HISTORY_REFRESH_UNAVAILABLE",
            "market_data_params": {"trade_date": target_date,
                "intraday_interval": value.get("requested_interval") or "1m",
                "session_scope": "regular"},
            "coverage_status": value.get("coverage_status", "missing"),
        }
    if scope_type in {"stock", "tw_stock"} and capability_id == "intraday.bars" and isinstance(value, dict):
        from app.market.tw_intraday_platform import completed_taiwan_intraday_repair_eligibility
        target_date = value.get("requested_trade_date") or value.get("expected_trade_date")
        if not target_date:
            return None
        try:
            eligibility = completed_taiwan_intraday_repair_eligibility(str(target_date), now=now or datetime.now(timezone.utc))
        except (TypeError, ValueError):
            return None
        if not eligibility["completed"]:
            if current_state is None:
                return None
            coverage = value.get("series_coverage") or {}
            needs_repair = (coverage.get("repair_recommended") is True
                or isinstance(coverage.get("missing_bucket_count"), int) and coverage["missing_bucket_count"] > 0
                or coverage.get("requested_coverage_satisfied") is False)
            satisfied = _fill_payload_is_satisfied(current_state) and not needs_repair
            return {"satisfied": satisfied, "refresh_required": not satisfied,
                "refresh_possible_now": current_state.get("refresh_possible_now") is True,
                "reason_code": "current_session_intraday",
                "market_data_params": {"trade_date": str(target_date),
                    "intraday_interval": value.get("requested_interval") or "1m",
                    "session_scope": value.get("session_scope") or "regular"},
                "coverage_status": value.get("coverage_status", "missing")}
        coverage = value.get("series_coverage") or {}
        freshness = value.get("freshness") or {}
        complete = value.get("is_partial") is False and (
            coverage.get("requested_coverage_satisfied") is True
            or freshness.get("snapshot_phase") == "ready"
        )
        return {"satisfied": complete, "refresh_required": not complete,
            "refresh_possible_now": not complete and eligibility["eligible"] and realtime_policy != "require_live",
            "reason_code": ("TW_COMPLETED_SESSION_NOT_LIVE" if realtime_policy == "require_live"
                else "TW_COMPLETED_SESSION_COVERAGE_READY" if complete else eligibility["reason_code"]),
            "market_data_params": {"trade_date": target_date, "intraday_interval": value.get("requested_interval") or "1m"},
            "coverage_status": "complete" if complete else value.get("coverage_status", "missing")}
    if scope_type != "us_stock" or capability_id != "intraday.bars" or not isinstance(value, dict):
        return None
    requested_date = value.get("requested_trade_date")
    if not requested_date:
        return None
    from app.us_market.historical_intraday import USIntradayRequestedScope, requested_us_intraday_scope

    coverage = value.get("session_coverage") or {}
    if not isinstance(coverage, dict):
        coverage = {}
    scope = value.get("session_scope") or coverage.get("requested_scope") or "regular"
    # Consume canonical coverage, not the returned (possibly aggregated/limited)
    # point count. Receipt-backed absent slots are valid only for their
    # exact session and never turn into synthetic trade observations.
    # is_partial=False attests finalization on the historical reader;
    # the completed-session projection additionally supplies unfinalized_count.
    sparse_proof = (
        type(coverage.get("raw_result_id")) is int and coverage["raw_result_id"] > 0
        and coverage.get("absent_slot_evidence") == "NO_QUALIFYING_SIP_AGGREGATE_REPORTED"
        and type(coverage.get("source_absent_slot_count")) is int
        and coverage["source_absent_slot_count"] > 0
        and coverage["source_absent_slot_count"] == coverage.get("missing_slot_count")
    )
    complete = (
        coverage.get("coverage_status") == "complete"
        and value.get("is_partial") is False
        and coverage.get("trade_date") == requested_date
        and coverage.get("requested_scope") == scope and scope in {"regular", "extended", "all"}
        and (scope == "regular" or (isinstance(coverage.get("sessions"), dict)
             and set(coverage["sessions"]) == ({"pre_market", "after_hours"} if scope == "extended"
                                               else {"pre_market", "regular", "after_hours"})))
        and (sparse_proof or all(type(coverage.get(key)) is int and coverage[key] == 0
                                 for key in ("missing_slot_count", "gap_count")))
        and all(type(coverage.get(key)) is int and coverage[key] == 0 for key in (
            "duplicate_count",
            "non_monotonic_count", "off_grid_count",
        ))
        and ("unfinalized_count" not in coverage or (
            type(coverage["unfinalized_count"]) is int and coverage["unfinalized_count"] == 0
        ))
    )
    bar_quality = value.get("bar_source_status") or value.get("source_status") or {}
    if isinstance(bar_quality, dict) and (
        bar_quality.get("facts_usable") is False or bar_quality.get("has_usable_data") is False
    ):
        if not (sparse_proof and coverage.get("point_count") == 0):
            complete = False
    params = {"trade_date": requested_date, "session_scope": scope,
              "interval": value.get("requested_interval") or value.get("interval") or "1m"}
    try:
        request = requested_us_intraday_scope(
            requested_date, now=now if now is not None else datetime.now(timezone.utc), session_scope=scope,
        )
    except (TypeError, ValueError):
        return {"satisfied": False, "refresh_required": True, "refresh_possible_now": False,
                "reason_code": "US_INTRADAY_INVALID_REQUEST", "market_data_params": params,
                "coverage_status": coverage.get("coverage_status", "missing")}
    if request.scope is USIntradayRequestedScope.CURRENT_SESSION:
        if current_state is None:
            return None
        satisfied = _fill_payload_is_satisfied(current_state)
        return {"satisfied": satisfied, "refresh_required": not satisfied,
                "refresh_possible_now": current_state.get("refresh_possible_now") is True,
                "reason_code": "current_session_intraday", "market_data_params": params,
                "coverage_status": coverage.get("coverage_status", "missing")}
    if request.scope is USIntradayRequestedScope.INELIGIBLE:
        # This reason is emitted only after the calendar/session completion
        # checks. Acquisition expiry must not invalidate complete stored evidence.
        satisfied = complete and request.reason_code == "US_INTRADAY_HISTORY_OUTSIDE_BOUNDED_HORIZON"
        return {"satisfied": satisfied, "refresh_required": not satisfied, "refresh_possible_now": False,
                "reason_code": request.reason_code, "market_data_params": params,
                "coverage_status": coverage.get("coverage_status", "missing")}
    reason = "historical_intraday_complete" if complete else "historical_intraday_coverage_partial"
    possible = False
    if not complete:
        try:
            resolution = capability_resolution_for(scope_type=scope_type, capability_id=capability_id)
            possible = bool(resolution and resolution.operation == "us.refresh_intraday_bars"
                            and scope in {"regular", "extended", "all"})
            if not possible:
                reason = "historical_intraday_fill_unsupported"
        except (ValueError, TypeError) as exc:
            reason = str(exc)
    return {"satisfied": complete, "refresh_required": not complete,
            "refresh_possible_now": possible, "reason_code": reason,
            "market_data_params": params, "coverage_status": coverage.get("coverage_status", "missing")}


def _fill_payload_is_satisfied(item: dict[str, Any]) -> bool:
    state = item.get("fill_state")
    if isinstance(state, dict):
        return item.get("payload_included") is True and state.get("satisfied") is True
    return item.get("status_class") == "ready" and item.get("payload_included") is True


def request_accepts_evidence(canonical: dict[str, Any]) -> bool:
    """Keep a valid asynchronous request separate from evidence completion."""
    if canonical.get("ok") is not True:
        return False
    if canonical.get("request_status") == "completed":
        return True
    if canonical.get("request_status") != "background_in_progress":
        return False
    target = canonical.get("target") or {}
    spec = public_contract.TARGETS.get(target.get("type"))
    continuation = canonical.get("continuation") or {}
    return bool(
        spec and spec.target_type != "auto"
        and (not spec.requires_id or target.get("id"))
        and target.get("identity_status") != "unresolved"
        and not canonical.get("error")
        and not (continuation.get("resolution") or {}).get("error")
        and not (continuation.get("clarification") or {}).get("required")
    )


def build_manifest(
    *,
    canonical: dict[str, Any],
    selection: dict[str, Any],
    projected_data: dict[str, Any],
    realtime_assessments: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
    macro_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evidence = canonical.get("evidence") if isinstance(canonical.get("evidence"), dict) else {}
    target = canonical.get("target") if isinstance(canonical.get("target"), dict) else {}
    raw_scope_type = str(target.get("type") or "").strip()
    scope_type = {
        "tw_stock": "stock",
    }.get(raw_scope_type, raw_scope_type)
    freshness_by_domain = (
        evidence.get("freshness_by_domain")
        if isinstance(evidence.get("freshness_by_domain"), dict)
        else {}
    )
    freshness_by_capability = (
        evidence.get("freshness_by_capability")
        if isinstance(evidence.get("freshness_by_capability"), dict)
        else {}
    )
    slots = evidence.get("slots") if isinstance(evidence.get("slots"), dict) else {}
    quality = (
        evidence.get("quality")
        if isinstance(evidence.get("quality"), dict)
        else {}
    )
    quality_by_capability = (
        quality.get("capabilities")
        if isinstance(quality.get("capabilities"), dict)
        else {}
    )
    required = set(selection.get("required") or [])
    capabilities: list[dict[str, Any]] = []
    for capability_id in list(selection.get("required") or []) + list(selection.get("optional") or []):
        spec = CAPABILITIES[capability_id]
        slot = slots.get(spec.slot) if spec.slot and isinstance(slots.get(spec.slot), dict) else {}
        capability_freshness = (
            freshness_by_capability.get(capability_id)
            if isinstance(freshness_by_capability.get(capability_id), dict)
            else {}
        )
        raw_status = (
            capability_freshness
            if capability_freshness
            else freshness_by_domain.get(spec.domain)
            if spec.domain
            else slot.get("freshness") or slot.get("status")
        )
        status = normalize_status(raw_status)
        if capability_id == "target.identity":
            status = (
                "unresolved"
                if not request_accepts_evidence(canonical)
                else "ready"
                if canonical.get("target")
                else "missing"
            )
        if capability_id == "data.freshness" and status == "unknown":
            freshness = evidence.get("freshness")
            if isinstance(freshness, dict):
                status = normalize_status(freshness)
        included = capability_id in projected_data
        projected_value = projected_data.get(capability_id)
        capability_quality = (
            quality_by_capability.get(capability_id)
            if isinstance(
                quality_by_capability.get(capability_id),
                dict,
            )
            else {}
        )
        requested_limits = (
            selection.get("requested_limits")
            if isinstance(selection.get("requested_limits"), dict)
            else {}
        )
        effective_limits = (
            selection.get("limits")
            if isinstance(selection.get("limits"), dict)
            else {}
        )
        limit_aliases = {
            "intraday.bars": "intraday.points",
            "daily.ohlcv": "daily.points",
        }
        limit_alias = limit_aliases.get(capability_id)
        requested_limit = requested_limits.get(
            capability_id,
            requested_limits.get(limit_alias) if limit_alias else None,
        )
        effective_limit = effective_limits.get(
            capability_id,
            effective_limits.get(limit_alias, spec.default_limit)
            if limit_alias
            else spec.default_limit,
        )
        returned_count = _projected_returned_count(
            projected_value,
            included=included,
        )
        if capability_id == "ownership.insider_transactions" and isinstance(projected_value, dict) and isinstance(projected_value.get("transactions"), list):
            returned_count = len(projected_value["transactions"])
        canonical_available_count = _canonical_available_count(
            projected_value,
            included=included,
        )
        payload_truncated = bool(
            isinstance(projected_value, dict)
            and projected_value.get("truncated") is True
        )
        if capability_id == "market.short_volume" and isinstance(capability_freshness, dict):
            observed = capability_freshness.get("observed_row_count")
            if isinstance(observed, int) and observed > (returned_count or 0):
                payload_truncated = True
                canonical_available_count = None  # The extra row proves a next page, not the full inventory.
        realtime = (realtime_assessments or {}).get(capability_id)
        if realtime is None and isinstance(projected_data.get(capability_id), dict):
            realtime = projected_data[capability_id].get("realtime")
        if isinstance(realtime, dict):
            status = normalize_status(realtime.get("state"))
        if status == "unknown" and included:
            status = "available"
        state = (
            str(realtime.get("status_class"))
            if isinstance(realtime, dict)
            else status_class(status)
        )
        resolution = capability_resolution_for(
            scope_type=scope_type,
            capability_id=capability_id,
            target_market=target.get("market") or target.get("id"),
        )
        fill_operation = resolution.operation if resolution else None
        resolution_mode = (
            resolution.resolution_mode
            if resolution
            else "not_applicable"
        )
        refresh_strategy = public_refresh_strategy_for_resolution_mode(
            resolution_mode
        )
        refresh_requires_market_open = (
            spec.refresh_requires_market_open_for_scope(scope_type)
        )
        refresh_possible_now = (
            bool(realtime.get("refresh_possible_now"))
            if isinstance(realtime, dict)
            and "refresh_possible_now" in realtime
            else resolution_mode
            in {"reader_fetch", "granular_fill", "composite_fill"}
        )
        refresh_metadata: dict[str, Any] = {}
        if refresh_strategy != "derived":
            refresh_metadata = {
                "refresh_strategy": refresh_strategy,
                "fill_operation": fill_operation,
                "refresh_possible_now": refresh_possible_now,
                "refresh_requires_market_open": refresh_requires_market_open,
                "writes_market_cache": bool(
                    spec.writes_cache
                    or fill_operation
                    in canonical_fill_operations_writing_cache()
                ),
                "estimated_calls": (
                    1
                    if resolution_mode
                    in {"reader_fetch", "granular_fill", "composite_fill"}
                    else 0
                ),
                "expected_timeout_seconds": (
                    8
                    if resolution_mode
                    in {"reader_fetch", "granular_fill", "composite_fill"}
                    else 0
                ),
            }
        capabilities.append(
            {
                "capability": capability_id,
                "schema_version": spec.schema_version_for_market(target.get("market") or target.get("id")),
                "domain": spec.domain,
                "slot": spec.slot,
                "required": capability_id in required,
                "status": status,
                "status_class": state,
                "decision_usable": (
                    bool(realtime.get("decision_usable"))
                    if isinstance(realtime, dict)
                    else state == "ready"
                    or (state == "neutral" and capability_id not in required)
                ),
                "realtime": realtime,
                "refresh_recommended": (
                    realtime.get("refresh_recommended")
                    if isinstance(realtime, dict)
                    else capability_freshness.get("refresh_recommended")
                    if "refresh_recommended" in capability_freshness
                    else state != "ready"
                ),
                "release_status": capability_freshness.get("release_status"),
                "next_eligible_refresh_at": capability_freshness.get(
                    "next_eligible_refresh_at"
                ),
                **(
                    {
                        "implementation_status": (
                            resolution.implementation_status
                        ),
                        "resolution_mode": resolution_mode,
                    }
                    if resolution
                    and (
                        resolution.operation
                        or resolution.implementation_status != "connected"
                    )
                    else {"resolution_mode": resolution_mode}
                    if resolution_mode
                    in {
                        "reader_fetch",
                        "scheduler_cache",
                        "private",
                        "key_required",
                        "provider_not_connected",
                        "deprecated",
                    }
                    else {}
                ),
                **(
                    {"blocking_reason": resolution.blocking_reason}
                    if resolution and resolution.blocking_reason
                    else {}
                ),
                **(
                    {"next_fill": resolution.next_fill}
                    if resolution and resolution.next_fill
                    else {}
                ),
                **refresh_metadata,
                "payload_included": included,
                "fields": list(
                    (selection.get("fields") or {}).get(capability_id)
                    or spec.default_fields
                ),
                "default_limit": spec.default_limit,
                "maximum_limit": MAX_CAPABILITY_LIMIT,
                "requested_limit": requested_limit,
                "effective_limit": effective_limit,
                "returned_count": returned_count,
                "canonical_available_count": canonical_available_count,
                "truncated": payload_truncated,
                "quality_issues": list(
                    capability_quality.get("issues") or []
                ),
                "coverage_status": capability_quality.get(
                    "coverage_status"
                ),
            }
        )
        fill_state = _historical_intraday_fill_state(
            scope_type=scope_type, capability_id=capability_id, value=projected_value,
            realtime_policy=str(selection.get("realtime_policy") or "prefer_live"),
            current_state=capabilities[-1],
            now=now,
        )
        if scope_type == "us_macro" and macro_context and capability_id in {"macro.series", "macro.observations"}:
            series = macro_context.get("series") or {}
            series_rows = series.get("by_series") or ({series["series_id"]: {
                **series, "freshness": macro_context.get("freshness") or {},
            }} if series.get("series_id") else {})
            pending = [sid for sid, row in series_rows.items() if not
                       ((row.get("freshness") or {}).get("latest_period_verified") and row.get("metadata_status") == "ready")]
            if series_rows:
                fill_state = {"satisfied": not pending, "refresh_possible_now": bool(pending),
                              "refresh_required": bool(pending), "coverage_status": "partial" if pending else "ready",
                              "reason_code": "fred_series_latest_evidence",
                              "market_data_params": {"macro_series_ids": list(series_rows), "macro_pending_series": pending,
                                                     "observations": macro_context.get("requested_observations", 120)}}
        if capability_id == "market.volume_state" and isinstance(projected_value, dict):
            diagnostics = projected_value.get("baseline_diagnostics") or {}
            volume_params = {}
            if diagnostics.get("replay_candidates") and diagnostics.get("replay_checked_at"):
                volume_params["volume_baseline_replay"] = {
                    "checked_at": diagnostics["replay_checked_at"], "candidates": diagnostics["replay_candidates"],
                }
            history = diagnostics.get("historical_acquisition") or {}
            if history.get("trade_dates"):
                volume_params["volume_history_acquisition"] = history
            if projected_value.get("next_fill") == "refresh_current_market_trade_value":
                volume_params["volume_current_trade_date"] = projected_value.get("trade_date")
            if volume_params:
                reason = ("refresh_current_market_trade_value" if "volume_current_trade_date" in volume_params
                          else "historical_volume_provider_acquisition" if history.get("trade_dates")
                          else "historical_volume_receipts_available")
                fill_state = {
                    "satisfied": False, "refresh_possible_now": True, "refresh_required": True,
                    "coverage_status": capabilities[-1].get("coverage_status"), "reason_code": reason,
                    "market_data_params": volume_params,
                }
                if "volume_current_trade_date" in volume_params:
                    from app.market.trading_calendar import taiwan_market_session_phase
                    fill_state["session_phase"] = taiwan_market_session_phase(now or datetime.now(timezone.utc))
        if fill_state is not None:
            capabilities[-1].update(
                fill_state=fill_state,
                coverage_status=fill_state["coverage_status"],
                historical_fill_required=fill_state["refresh_required"] and (
                    fill_state["reason_code"] not in {
                        "current_session_intraday", "refresh_current_market_trade_value", "fred_series_latest_evidence"}
                    or any(key in fill_state.get("market_data_params", {}) for key in
                           ("volume_baseline_replay", "volume_history_acquisition"))),
                refresh_recommended=fill_state["refresh_required"],
                refresh_possible_now=fill_state["refresh_possible_now"],
                refresh_requires_market_open=(capabilities[-1].get("refresh_requires_market_open", False)
                    if fill_state["reason_code"] == "current_session_intraday" else False),
            )
    unsupported_capabilities = [
        dict(item)
        for item in selection.get("unsupported_capabilities") or []
        if isinstance(item, dict)
    ]
    unmet_required_capabilities = [
        dict(item)
        for item in selection.get("unmet_required_capabilities") or []
        if isinstance(item, dict)
    ]
    return {
        "version": "omi.data.manifest.v1",
        "capabilities": capabilities,
        "unsupported_capabilities": unsupported_capabilities,
        "unsupported_count": len(unsupported_capabilities),
        "unmet_required_capabilities": unmet_required_capabilities,
        "unmet_required_count": len(unmet_required_capabilities),
        "ready_count": sum(item["status_class"] == "ready" for item in capabilities),
        "limited_count": sum(item["status_class"] == "limited" for item in capabilities),
        "blocked_count": sum(item["status_class"] == "blocked" for item in capabilities),
    }


def _tool_run_operation_status(run: dict[str, Any]) -> str:
    explicit = str(run.get("operation_status") or "").strip().lower()
    if explicit:
        return explicit
    legacy = str(run.get("status") or "unknown").strip().lower()
    return {
        "success": "succeeded",
        "success_with_fallback": "succeeded",
        "partial_success": "partial",
        "background_running": "pending",
        "queued": "pending",
        "running": "pending",
        "error": "failed",
    }.get(legacy, legacy)


def _fill_resolution_without_operation(
    *,
    capability_id: str,
    item: dict[str, Any],
    refresh_strategy: str,
    resolution_mode: str | None = None,
) -> tuple[str, str]:
    payload_included = item.get("payload_included") is True
    quality_issues = {
        str(issue) for issue in item.get("quality_issues") or []
    }
    if capability_id == "data.freshness":
        return "deferred_action", "dependent_capabilities_unresolved"
    if refresh_strategy == "scheduler_owned":
        return (
            "deferred_action",
            "scheduler_owned_current"
            if payload_included
            else "scheduler_owned",
        )
    if refresh_strategy == "reader_fetch":
        return "deferred_action", "reader_fetch_without_acquisition_receipt"
    if refresh_strategy == "cache_only":
        if resolution_mode == "private":
            return "deferred_action", "server_trust_required"
        if resolution_mode == "key_required":
            return "unfillable_action", "provider_key_required"
        if resolution_mode == "provider_not_connected":
            return "unfillable_action", "provider_not_connected"
        if resolution_mode == "deprecated":
            return "deferred_action", "deprecated_use_replacement"
        return "deferred_action", "cache_only"
    if capability_id == "market.volume_state":
        return "deferred_action", "history_accumulation_required"
    if capability_id == "market.breadth":
        return "deferred_action", "coverage_reconciliation_required"
    if capability_id == "market.sectors":
        return (
            "deferred_action",
            "derived_rebuild_completed_with_quality_limits",
        ) if payload_included else (
            "deferred_action",
            "derived_rebuild_unavailable",
        )
    if capability_id == "market.sample_ranking":
        if quality_issues & {
            "volume_unit_missing",
            "semantic_payload_empty",
        } or not payload_included:
            return "unfillable_action", "contract_schema_fix_required"
        return "deferred_action", "bounded_sample_only"
    if refresh_strategy == "derived":
        return (
            "deferred_action",
            "derived_payload_quality_limited",
        ) if payload_included else (
            "unfillable_action",
            "derived_payload_bug",
        )
    return "unfillable_action", "no_executable_fill_operation"


FILL_PARTITION_GROUPS = (
    "already_satisfied",
    "actions",
    "jobs",
    "deferred",
    "unfillable",
    "not_applicable",
)


def _build_fill_partition(
    *,
    selected: list[str],
    already_satisfied: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    deferred: list[dict[str, Any]],
    unfillable: list[dict[str, Any]],
    not_applicable: list[dict[str, Any]],
) -> dict[str, Any]:
    groups = {
        "already_satisfied": already_satisfied,
        "actions": actions,
        "jobs": jobs,
        "deferred": deferred,
        "unfillable": unfillable,
        "not_applicable": not_applicable,
    }
    memberships: dict[str, list[str]] = {}
    for group_name in FILL_PARTITION_GROUPS:
        for item in groups[group_name]:
            capability_id = str(item.get("capability") or "").strip()
            if capability_id:
                memberships.setdefault(capability_id, []).append(group_name)
    selected_set = set(selected)
    missing = [item for item in selected if item not in memberships]
    duplicates = {
        capability_id: group_names
        for capability_id, group_names in memberships.items()
        if len(group_names) != 1
    }
    unexpected = sorted(set(memberships) - selected_set)
    if missing or duplicates or unexpected:
        raise ValueError(
            "Fill plan partition invariant failed: "
            f"missing={missing}, duplicates={duplicates}, "
            f"unexpected={unexpected}."
        )
    compact_groups = {
        group_name: [
            str(item.get("capability"))
            for item in groups[group_name]
            if str(item.get("capability") or "").strip()
        ]
        for group_name in FILL_PARTITION_GROUPS
    }
    return {
        "version": "omi.fill.partition.v1",
        "selected_capabilities": selected,
        **compact_groups,
        "complete": True,
    }


def build_fill_plan(
    *,
    canonical: dict[str, Any],
    selection: dict[str, Any],
    manifest: dict[str, Any],
    scope_type: str,
    tool_runs: list[dict[str, Any]] | None = None,
    primary_reader_acquisitions: dict[str, dict[str, Any]] | None = None,
    original_question: str | None = None,
) -> dict[str, Any]:
    target = canonical.get("target") if isinstance(canonical.get("target"), dict) else {}
    actions: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    deferred_actions: list[dict[str, Any]] = []
    unfillable_actions: list[dict[str, Any]] = []
    already_attempted_actions: list[dict[str, Any]] = []
    already_satisfied: list[dict[str, Any]] = []
    not_applicable: list[dict[str, Any]] = []
    if not request_accepts_evidence(canonical):
        return {
            "version": "omi.fill.plan.v1",
            "plan_id": fill_plan_id(target=target, action_ids=[]),
            "actions": [],
            "deferred_actions": [],
            "unfillable_actions": [],
            "already_attempted_actions": [],
            "partition": {
                "version": "omi.fill.partition.v1",
                "selected_capabilities": [],
                "already_satisfied": [],
                "actions": [],
                "jobs": [],
                "deferred": [],
                "unfillable": [],
                "not_applicable": [],
                "complete": False,
                "reason": "canonical_request_not_completed",
            },
            "resolutions": [],
            "action_count": 0,
            "summary": {
                "executable_count": 0,
                "job_count": 0,
                "deferred_count": 0,
                "unfillable_count": 0,
                "already_attempted_count": 0,
                "unresolved_count": 0,
            },
            "auto_executed": False,
        }
    selected_list = list(
        dict.fromkeys(
            str(capability)
            for capability in (
                list(selection.get("required") or [])
                + list(selection.get("optional") or [])
            )
            if str(capability).strip()
        )
    )
    selected = set(selected_list)
    attempted_capabilities = {
        capability
        for run in tool_runs or []
        if isinstance(run, dict)
        for capability in _capabilities_for_tool_run(
            run=run,
            selected=selected,
            scope_type=scope_type,
        )
    }
    attempted_capabilities.update(
        capability for capability, receipt in (primary_reader_acquisitions or {}).items()
        if receipt.get("attempted") is True
    )
    background_jobs_by_capability: dict[str, dict[str, Any]] = {}
    for run in tool_runs or []:
        if not isinstance(run, dict):
            continue
        job = run.get("job") if isinstance(run.get("job"), dict) else {}
        job_id = job.get("job_id")
        if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
            continue
        native_jobs = (
            (run.get("result_summary") or {}).get("jobs", [])
            if run.get("tool") == "market.index_summary_refresh" or
            (run.get("tool") == "tw.refresh_daily_price" and (run.get("arguments") or {}).get("quantity_repair"))
            else []
        )
        if job.get("status") not in {"queued", "running"} and not native_jobs:
            continue
        for capability_id in _capabilities_for_tool_run(
            run=run,
            selected=selected,
            scope_type=scope_type,
        ):
            background_jobs_by_capability[capability_id] = {
                "capability": capability_id,
                "operation": str(run.get("tool") or "") or None,
                "job_id": job_id,
                "status": str(job.get("status") or run.get("status") or "running"),
                "operation_status": str(
                    run.get("operation_status") or "pending"
                ),
                "evidence_status": str(
                    run.get("evidence_status") or "pending"
                ),
                "deduplicated": bool(job.get("deduplicated")),
                **({"native_jobs": native_jobs} if native_jobs else {}),
                **({"resume": job["resume"]} if isinstance(job.get("resume"), dict) else {}),
                "status_url": str(
                    job.get("status_url")
                    or f"/api/ai/refresh-status/{job_id}"
                ),
                "resolution_type": "background_job",
                "reason": "background_refresh_in_progress",
            }
    manifest_capabilities: set[str] = set()
    for item in manifest.get("capabilities") or []:
        if not isinstance(item, dict):
            continue
        capability_id = str(item.get("capability") or "")
        if capability_id not in selected:
            continue
        manifest_capabilities.add(capability_id)
        if capability_id in {"target.identity", "data.freshness"}:
            not_applicable.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": item.get("payload_included") is True,
                    "resolution_type": "not_applicable",
                    "reason": "request_meta_capability_has_no_independent_fill",
                    "not_applicable_to": "independent_fill",
                }
            )
            continue
        if (
            item.get("status_class") == "neutral"
            or item.get("status") == "not_applicable"
            or item.get("resolution_mode") == "not_applicable"
        ):
            not_applicable.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": item.get("payload_included") is True,
                    "resolution_type": "not_applicable",
                    "reason": "capability_not_applicable_to_target",
                }
            )
            continue
        # Active repair remains pollable even when cached evidence is usable or
        # the original request cannot currently satisfy require_live.
        if capability_id in background_jobs_by_capability:
            background = background_jobs_by_capability[capability_id].copy()
            native_jobs = background.pop("native_jobs", [])
            for native_job in native_jobs or [{}]:
                terminal = bool(native_jobs and native_job.get("status") not in {"queued", "running", "paused"})
                jobs.append({
                    **background, **native_job,
                    **({"operation_status": native_job["status"], "evidence_status": "requires_readback",
                        "reason": "native_job_terminal"} if terminal else {}),
                    "capability_status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": item.get("payload_included") is True,
                })
            continue
        if _fill_payload_is_satisfied(item):
            already_satisfied.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": True,
                    "resolution_type": "already_satisfied",
                    "reason": "usable_payload_already_included",
                }
            )
            continue
        fill_state = item.get("fill_state") or {}
        if capability_id == "market.volume_state" and not fill_state.get("market_data_params"):
            deferred_actions.append({"capability": capability_id, "status": item.get("status"),
                                     "resolution_type": "deferred_action", "reason": "history_accumulation_required"})
            continue
        if fill_state and not fill_state.get("refresh_possible_now"):
            unfillable_actions.append({
                "capability": capability_id, "status": item.get("status"),
                "resolution_type": "unfillable_action",
                "reason": fill_state.get("reason_code"),
            })
            continue
        if (
            capability_id in attempted_capabilities
            and item.get("payload_included") is True
            and fill_state.get("reason_code") != "fred_series_latest_evidence"
        ):
            already_attempted_actions.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": item.get("payload_included") is True,
                    "resolution_type": "already_attempted",
                    "reason": "already_attempted_primary_reader",
                    "quality_issues": list(
                        item.get("quality_issues") or []
                    ),
                }
            )
            continue
        refresh_is_deferred = bool(
            item.get("refresh_recommended") is False
            and (
                item.get("release_status") == "pending"
                or item.get("next_eligible_refresh_at")
            )
        )
        if refresh_is_deferred:
            deferred_actions.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "resolution_type": "deferred_action",
                    "reason": (
                        "release_pending"
                        if item.get("release_status") == "pending"
                        else "refresh_cooldown"
                        if item.get("next_eligible_refresh_at")
                        else "refresh_not_recommended"
                    ),
                    "release_status": item.get("release_status"),
                    "next_eligible_refresh_at": item.get(
                        "next_eligible_refresh_at"
                    ),
                }
            )
            continue
        spec = CAPABILITIES.get(capability_id)
        resolution_spec = capability_resolution_for(
            scope_type=scope_type,
            capability_id=capability_id,
            target_market=target.get("market") or target.get("id"),
        )
        if spec is None or resolution_spec is None:
            unfillable_actions.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "resolution_type": "unfillable_action",
                    "reason": "unsupported_target_scope",
                }
            )
            continue
        refresh_strategy = str(
            item.get("refresh_strategy")
            or public_refresh_strategy_for_resolution_mode(
                resolution_spec.resolution_mode
            )
        )
        resolution_mode = str(
            item.get("resolution_mode")
            or resolution_spec.resolution_mode
        )
        operation = resolution_spec.operation
        if not operation:
            if capability_id in attempted_capabilities:
                resolution_type = "already_attempted"
                reason = "already_attempted_primary_reader"
            else:
                resolution_type, reason = _fill_resolution_without_operation(
                    capability_id=capability_id,
                    item=item,
                    refresh_strategy=refresh_strategy,
                    resolution_mode=resolution_mode,
                )
            resolution = {
                "capability": capability_id,
                "status": item.get("status"),
                "status_class": item.get("status_class"),
                "payload_included": item.get("payload_included") is True,
                "resolution_type": resolution_type,
                "reason": reason,
                "refresh_strategy": refresh_strategy,
                "resolution_mode": resolution_mode,
                **(
                    {"blocking_reason": resolution_spec.blocking_reason}
                    if resolution_spec.blocking_reason
                    else {}
                ),
                **(
                    {"next_fill": resolution_spec.next_fill}
                    if resolution_spec.next_fill
                    else {}
                ),
                "refresh_possible_now": bool(
                    item.get("refresh_possible_now")
                ),
                "refresh_requires_market_open": bool(
                    item.get("refresh_requires_market_open")
                ),
                "writes_market_cache": bool(
                    item.get("writes_market_cache")
                ),
                "estimated_calls": item.get("estimated_calls", 0),
                "expected_timeout_seconds": item.get(
                    "expected_timeout_seconds",
                    0,
                ),
                "quality_issues": list(item.get("quality_issues") or []),
            }
            if resolution_type == "unfillable_action":
                unfillable_actions.append(resolution)
            elif resolution_type == "already_attempted":
                already_attempted_actions.append(resolution)
            else:
                deferred_actions.append(resolution)
            continue
        if (
            item.get("refresh_recommended") is False
            and item.get("payload_included") is True
        ):
            deferred_actions.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "status_class": item.get("status_class"),
                    "payload_included": True,
                    "resolution_type": "deferred_action",
                    "reason": "refresh_not_recommended",
                    "operation": operation,
                    "refresh_strategy": refresh_strategy,
                    "quality_issues": list(
                        item.get("quality_issues") or []
                    ),
                }
            )
            continue
        produced_capabilities = list(
            canonical_fill_operation_produced_capabilities().get(
                operation,
                (),
            )
        )
        if capability_id not in produced_capabilities:
            deferred_actions.append(
                {
                    "capability": capability_id,
                    "status": item.get("status"),
                    "resolution_type": "deferred_action",
                    "reason": "operation_does_not_produce_capability",
                    "operation": operation,
                    "produced_capabilities": produced_capabilities,
                }
            )
            continue
        action_params = fill_state.get("market_data_params") if fill_state else None
        if scope_type in {"stock", "tw_stock", "tw_index"} and capability_id == "intraday.bars":
            action_params = _taiwan_fill_window(action_params)
        volume_fetches = None
        if operation == "market.index_summary_refresh" and capability_id == "market.volume_state" and action_params:
            volume_fetches = ((action_params.get("volume_history_acquisition") or {}).get("required_external_calls", 0)
                              + (2 if "volume_current_trade_date" in action_params else 0))
        action_id = fill_action_id(
            capability_id=capability_id,
            target=target,
            selection_version=str(selection.get("version") or ""),
            market_data_params=action_params,
        )
        actions.append(
            {
                "action_id": action_id,
                "capability": capability_id,
                "target": target,
                "operation": operation,
                "refresh_strategy": refresh_strategy,
                "resolution_mode": resolution_mode,
                "produced_capabilities": produced_capabilities,
                "status": "planned",
                "resolution_type": "executable_action",
                "executable": (
                    operation in canonical_executable_fill_operations()
                ),
                "required": bool(item.get("required")),
                "fields": list(item.get("fields") or []),
                "limit": item.get("limit"),
                "reason": (
                    fill_state["reason_code"] if fill_state else ("payload_not_included"
                    if item.get("payload_included") is not True
                    else f"capability_status={item.get('status') or 'unknown'}")
                ),
                "primary_reader_attempted": (
                    capability_id in attempted_capabilities
                ),
                "auto_retry_eligible": False,
                "estimated_calls": volume_fetches if volume_fetches is not None else (2 if operation == "us.refresh_macro_series" else 1),
                "estimated_timeout_seconds": 8,
                "refresh_possible_now": bool(
                    item.get("refresh_possible_now", True)
                ),
                "refresh_requires_market_open": bool(
                    item.get("refresh_requires_market_open")
                ),
                "writes_cache": (
                    spec.writes_cache
                    or operation in canonical_fill_operations_writing_cache()
                ),
                "requires_external_fetch": bool(volume_fetches) if volume_fetches is not None else True,
                **({"market_data_params": action_params} if action_params else {}),
            }
        )
    for capability_id in selected_list:
        if capability_id in manifest_capabilities:
            continue
        unfillable_actions.append(
            {
                "capability": capability_id,
                "status": "unknown",
                "status_class": "blocked",
                "payload_included": False,
                "resolution_type": "unfillable_action",
                "reason": "manifest_entry_missing",
            }
        )
    plan_id = fill_plan_id(
        target=target,
        action_ids=[str(action["action_id"]) for action in actions],
    )
    plan_action_ids = [str(action["action_id"]) for action in actions]
    for action in actions:
        macro_action = action["operation"] == "us.refresh_macro_series"
        action["invoke"] = {
            "tool": "omi.ask",
            "arguments": {
                "contract_version": "omi.decision.v4",
                "question": original_question if macro_action and original_question else (
                    "Fill selected capability "
                    f"{action['capability']} for target "
                    f"{target.get('id') or target.get('type') or 'unknown'}."
                ),
                "target": _fill_target_identity(target),
                "selection": {
                    "include": [action["capability"]],
                    # An omitted field list already resolves to spec.default_fields.
                    # Repeating it in every continuation displaced selected evidence.
                    "fields": {action["capability"]: list(selection["fields"][action["capability"]])}
                    if (selection.get("fields") or {}).get(action["capability"]) else {},
                    **({"parameters": {action["capability"]: selection["parameters"][action["capability"]]}}
                       if (selection.get("parameters") or {}).get(action["capability"]) else {}),
                    "limits": {
                        action["capability"]: action.get("limit")
                    }
                    if action.get("limit")
                    else {},
                    **({"max_response_bytes": selection["max_response_bytes"]}
                       if selection.get("max_response_bytes") is not None else {}),
                    **({"include": list(dict.fromkeys([*selection.get("required", []), *selection.get("optional", [])])),
                        **{key: selection[key] for key in ("required", "optional", "fields", "limits", "parameters")
                           if selection.get(key)}}
                       if macro_action else {}),
                },
                **({"output": selection["output"]} if selection.get("output") else {}),
                "realtime_policy": "prefer_live",
                **({"analysis_horizon": "intraday"}
                   if scope_type in {"stock", "tw_stock", "tw_index"} and action["capability"] == "intraday.bars" else {}),
                "refresh_if_missing": True,
                **({"tool_budget": {key: value for key, value in
                                     ((canonical.get("execution") or {}).get("policy") or {}).get("tool_budget", {}).items()
                                     if key in {"max_external_fetches", "max_calls", "max_total_seconds"}}} if macro_action else {}),
                **({"market_data_params": action["market_data_params"]} if action.get("market_data_params") else {}),
                **({"tool_budget": {"max_calls": 1, "max_external_fetches":
                       action["estimated_calls"] if action["capability"] == "market.volume_state" else 1, "max_total_seconds": 30}}
                   if action.get("market_data_params") and action.get("requires_external_fetch") and not macro_action else {}),
                "continuation": {
                    "plan_id": plan_id,
                    "plan_action_ids": plan_action_ids,
                    "selected_action_ids": [action["action_id"]],
                },
            },
        }
    resolutions = [
        *actions,
        *jobs,
        *deferred_actions,
        *unfillable_actions,
        *already_attempted_actions,
    ]
    partition = _build_fill_partition(
        selected=selected_list,
        already_satisfied=already_satisfied,
        actions=actions,
        jobs=jobs,
        deferred=[*deferred_actions, *already_attempted_actions],
        unfillable=unfillable_actions,
        not_applicable=not_applicable,
    )
    return {
        "version": "omi.fill.plan.v1",
        "plan_id": plan_id,
        "actions": actions,
        **({"jobs": jobs} if jobs else {}),
        "deferred_actions": deferred_actions,
        "unfillable_actions": unfillable_actions,
        "already_attempted_actions": already_attempted_actions,
        "partition": partition,
        "resolutions": resolutions,
        "action_count": len(actions),
        "summary": {
            "executable_count": len(actions),
            "job_count": len(jobs),
            "deferred_count": len(deferred_actions),
            "unfillable_count": len(unfillable_actions),
            "already_attempted_count": len(already_attempted_actions),
            "unresolved_count": len(resolutions),
        },
        "auto_executed": False,
    }


def _capabilities_for_tool_run(
    *,
    run: dict[str, Any],
    selected: set[str],
    scope_type: str,
) -> list[str]:
    tool = str(run.get("tool") or "").strip()
    arguments = run.get("arguments") if isinstance(run.get("arguments"), dict) else {}
    requested = [
        str(capability)
        for capability in arguments.get("requested_capabilities") or []
        if str(capability) in selected
    ]
    if requested or not tool:
        return list(dict.fromkeys(requested))
    matched: list[str] = []
    for capability in selected:
        resolution = capability_resolution_for(
            scope_type=scope_type,
            capability_id=capability,
        )
        if resolution is not None and resolution.operation == tool:
            matched.append(capability)
    return matched


def build_refresh_reconciliation(
    *,
    selection: dict[str, Any],
    manifest: dict[str, Any],
    fill_plan: dict[str, Any],
    tool_runs: list[dict[str, Any]],
    scope_type: str,
    request_policy: dict[str, Any] | None = None,
    primary_reader_provider_attempts: dict[str, list[dict[str, Any]]] | None = None,
    primary_reader_acquisitions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    policy = request_policy if isinstance(request_policy, dict) else {}
    refresh_requested = bool(
        policy.get("allow_external_fetch")
        or policy.get("allow_market_cache_refresh")
    )
    refresh_allowed = bool(
        policy.get("can_external_fetch")
        and str(selection.get("realtime_policy") or "prefer_live")
        != "cache_only"
    )
    selected = list(
        dict.fromkeys(
            [
                str(capability)
                for capability in (
                    list(selection.get("required") or [])
                    + list(selection.get("optional") or [])
                )
                if str(capability).strip()
            ]
        )
    )
    selected_set = set(selected)
    manifest_by_capability = {
        str(item.get("capability")): item
        for item in manifest.get("capabilities") or []
        if isinstance(item, dict) and item.get("capability")
    }
    remaining_actions = {
        str(action.get("capability")): action
        for action in fill_plan.get("actions") or []
        if isinstance(action, dict) and action.get("capability")
    }
    deferred_by_capability = {
        str(action.get("capability")): action
        for action in fill_plan.get("deferred_actions") or []
        if isinstance(action, dict) and action.get("capability")
    }
    unfillable_by_capability = {
        str(action.get("capability")): action
        for action in fill_plan.get("unfillable_actions") or []
        if isinstance(action, dict) and action.get("capability")
    }
    already_attempted_by_capability = {
        str(action.get("capability")): action
        for action in fill_plan.get("already_attempted_actions") or []
        if isinstance(action, dict) and action.get("capability")
    }
    partition = (
        fill_plan.get("partition")
        if isinstance(fill_plan.get("partition"), dict)
        else {}
    )
    already_satisfied_by_capability = {
        str(capability): {
            "capability": str(capability),
            "resolution_type": "already_satisfied",
        }
        for capability in partition.get("already_satisfied") or []
        if str(capability).strip()
    }
    not_applicable_by_capability = {
        str(capability): {
            "capability": str(capability),
            "resolution_type": "not_applicable",
        }
        for capability in partition.get("not_applicable") or []
        if str(capability).strip()
    }
    jobs_by_capability = {
        str(action.get("capability")): action
        for action in fill_plan.get("jobs") or []
        if isinstance(action, dict) and action.get("capability")
    }
    attempts: list[dict[str, Any]] = []
    attempt_indexes_by_capability: dict[str, list[int]] = {
        capability: [] for capability in selected
    }

    for run_index, run in enumerate(tool_runs):
        if not isinstance(run, dict):
            continue
        tool = str(run.get("tool") or "").strip()
        requested = _capabilities_for_tool_run(
            run=run,
            selected=selected_set,
            scope_type=scope_type,
        )

        status = str(run.get("status") or "unknown").strip().lower()
        transport_status = str(
            run.get("transport_status") or status
        ).strip().lower()
        operation_status = _tool_run_operation_status(run)
        result_summary = (
            run.get("result_summary")
            if isinstance(run.get("result_summary"), dict)
            else {}
        )
        refresh_outcome = str(
            result_summary.get("refresh_outcome")
            or (
                "data_returned"
                if operation_status == "succeeded"
                and (
                    isinstance(result_summary.get("points"), list)
                    and bool(result_summary.get("points"))
                    or any(
                        isinstance(result_summary.get(key), (int, float))
                        and result_summary.get(key) > 0
                        for key in (
                            "point_count",
                            "returned_point_count",
                            "fetched_count",
                            "refreshed_count",
                            "inserted_count",
                            "updated_count",
                            "changed_row_count",
                        )
                    )
                )
                else "completed"
                if operation_status == "succeeded"
                else operation_status
            )
        ).strip().lower()
        attempt = {
            "run_index": run_index,
            "tool": tool,
            "status": status,
            "transport_status": transport_status,
            "operation_status": operation_status,
            "evidence_status": run.get("evidence_status"),
            "result_status": run.get("result_status"),
            "requested_capabilities": requested,
            "refresh_outcome": refresh_outcome,
            **({"external_call_count": result_summary["external_call_count"]}
               if type(result_summary.get("external_call_count")) is int else {}),
            "external_fetch": bool(run.get("external_fetch")),
            "writes_cache": bool(
                run.get("writes_cache") or run.get("writes_market_cache")
            ),
            "duration_ms": run.get("duration_ms"),
            "error": run.get("error"),
        }
        if result_summary.get("refreshed_count") is not None:
            attempt["refreshed_count"] = result_summary.get("refreshed_count")
            attempt["refreshed_count_semantics"] = result_summary.get(
                "refreshed_count_semantics"
            )
        attempts.append(attempt)
        attempt_index = len(attempts) - 1
        for capability in requested:
            attempt_indexes_by_capability[capability].append(attempt_index)

    capability_outcomes: dict[str, dict[str, Any]] = {}
    for capability in selected:
        manifest_item = manifest_by_capability.get(capability) or {}
        reader_acquisition = (primary_reader_acquisitions or {}).get(capability) or {}
        indexes = attempt_indexes_by_capability.get(capability) or []
        related_attempts = [attempts[index] for index in indexes]
        reader_attempts = [
            attempt for attempt in (primary_reader_provider_attempts or {}).get(capability, [])
            if isinstance(attempt, dict) and attempt.get("provider")
        ]
        statuses = [
            str(attempt.get("operation_status") or "")
            for attempt in related_attempts
        ]
        tool_run_attempted = bool(related_attempts)
        provider_fetch_requested = reader_acquisition.get("requested") is True or bool(reader_attempts) or any(
            attempt.get("external_fetch") is True
            for attempt in related_attempts
        )
        provider_fetch_attempted = reader_acquisition.get("attempted") is True or any(
            attempt.get("attempted") is True or str(attempt.get("status") or "").lower()
            in {"completed", "partial", "failed", "unavailable", "selected", "attempted"}
            for attempt in reader_attempts
        ) or any(
            attempt.get("external_fetch") is True
            and attempt.get("external_call_count") != 0
            and str(attempt.get("operation_status") or "")
            not in {"blocked", "skipped", "not_attempted"}
            for attempt in related_attempts
        )
        cache_hit = any(
            str(attempt.get("refresh_outcome") or "")
            in {"cache_hit", "cached", "served_from_cache"}
            for attempt in related_attempts
        )
        usable_evidence_available = bool(
            manifest_item.get("payload_included") is True
            and manifest_item.get("status_class") in {"ready", "limited"}
        )
        evidence_payload_available = manifest_item.get("payload_included") is True
        tool_succeeded = any(
            status
            in {
                "succeeded",
                "partial",
            }
            for status in statuses
        )
        fill_satisfied = _fill_payload_is_satisfied(manifest_item)
        provider_succeeded = bool(
            reader_acquisition.get("attempted") is True
            and reader_acquisition.get("status") == "completed"
        )
        historical_incomplete = isinstance(manifest_item.get("fill_state"), dict) and not fill_satisfied
        if usable_evidence_available and not historical_incomplete:
            reconciliation = "satisfied"
        elif evidence_payload_available and (tool_succeeded or provider_succeeded):
            reconciliation = "evidence_available_with_quality_limits"
        elif tool_succeeded or provider_succeeded:
            reconciliation = "successful_without_usable_evidence"
        elif any(
            status in {"pending", "timeout"}
            for status in statuses
        ):
            reconciliation = "pending_or_incomplete"
        elif related_attempts or provider_fetch_attempted:
            reconciliation = "attempt_failed_or_blocked"
        elif reader_acquisition.get("status") == "unverified":
            reconciliation = "acquisition_outcome_unverified"
        else:
            reconciliation = "not_attempted"
        remaining_action = remaining_actions.get(capability)
        resolution_detail = (
            remaining_action
            or jobs_by_capability.get(capability)
            or already_satisfied_by_capability.get(capability)
            or not_applicable_by_capability.get(capability)
            or already_attempted_by_capability.get(capability)
            or deferred_by_capability.get(capability)
            or unfillable_by_capability.get(capability)
        )
        resolution_type = (
            "satisfied"
            if fill_satisfied
            else str(
                (resolution_detail or {}).get("resolution_type")
                or "unresolved"
            )
        )
        unresolved_reason = (
            None
            if resolution_type
            in {"satisfied", "already_satisfied", "not_applicable"}
            else (resolution_detail or {}).get("reason")
            or "no_resolution_recorded"
        )
        primary_reader_attempted = bool(
            reader_acquisition.get("requested") is True
            or reader_acquisition.get("attempted") is True
            or reader_attempts
            or capability in already_attempted_by_capability
        )
        not_attempted_reason = (
            None
            if tool_run_attempted or provider_fetch_attempted
            else "primary_reader_completed_without_tracked_provider_fetch"
            if primary_reader_attempted
            else "refresh_policy_denied"
            if refresh_requested and not refresh_allowed
            else "refresh_not_requested"
            if not refresh_requested
            else str(unresolved_reason or "no_executable_tool_run")
        )
        capability_outcomes[capability] = {
            "primary_reader_acquisition": reader_acquisition or None,
            "primary_reader_provider_attempts": reader_attempts,
            "attempted": tool_run_attempted,
            "tool_run_attempted": tool_run_attempted,
            "primary_reader_attempted": primary_reader_attempted,
            "provider_fetch_requested": provider_fetch_requested,
            "provider_fetch_attempted": provider_fetch_attempted,
            "cache_hit": cache_hit,
            "refresh_requested": refresh_requested,
            "refresh_allowed": refresh_allowed,
            "not_attempted_reason": not_attempted_reason,
            "attempt_count": len(related_attempts),
            "attempt_indexes": indexes,
            "tool_succeeded": tool_succeeded,
            "provider_succeeded": provider_succeeded,
            "tool_statuses": statuses,
            "refresh_outcomes": list(
                dict.fromkeys(
                    str(attempt.get("refresh_outcome") or "unknown")
                    for attempt in related_attempts
                )
            ),
            "final_status": manifest_item.get("status") or "unknown",
            "final_status_class": manifest_item.get("status_class") or "blocked",
            "payload_included": evidence_payload_available,
            "final_payload_present": evidence_payload_available,
            "final_quality_issue": list(
                manifest_item.get("quality_issues") or []
            ),
            "usable_evidence_available": usable_evidence_available,
            "reconciliation": reconciliation,
            "resolution_type": resolution_type,
            "unresolved_reason": unresolved_reason,
            "remaining_fill_action": remaining_action.get("action_id")
            if isinstance(remaining_action, dict)
            else None,
            "remaining_fill_action_detail": (
                {
                    key: remaining_action.get(key)
                    for key in (
                        "action_id",
                        "capability",
                        "operation",
                        "refresh_strategy",
                        "resolution_mode",
                        "status",
                        "reason",
                        "executable",
                    )
                }
                if isinstance(remaining_action, dict)
                else None
            ),
        }

    primary_reader_attempted = any(
        outcome.get("primary_reader_attempted") is True
        for outcome in capability_outcomes.values()
    )
    provider_fetch_requested = any(
        outcome.get("provider_fetch_requested") is True
        for outcome in capability_outcomes.values()
    )
    provider_fetch_attempted = any(
        outcome.get("provider_fetch_attempted") is True
        for outcome in capability_outcomes.values()
    )
    cache_hit = any(
        outcome.get("cache_hit") is True
        for outcome in capability_outcomes.values()
    )
    not_attempted_reason = (
        None
        if attempts or provider_fetch_attempted
        else "primary_reader_completed_without_tracked_provider_fetch"
        if primary_reader_attempted
        else "refresh_policy_denied"
        if refresh_requested and not refresh_allowed
        else "refresh_not_requested"
        if not refresh_requested
        else "no_executable_tool_run"
    )
    return {
        "version": "omi.refresh.reconciliation.v1",
        "attempted": bool(attempts) or provider_fetch_attempted,
        "tool_run_attempted": bool(attempts),
        "primary_reader_attempted": primary_reader_attempted,
        "provider_fetch_requested": provider_fetch_requested,
        "provider_fetch_attempted": provider_fetch_attempted,
        "cache_hit": cache_hit,
        "refresh_requested": refresh_requested,
        "refresh_allowed": refresh_allowed,
        "request_policy_observed": bool(policy),
        "not_attempted_reason": not_attempted_reason,
        "attempt_count": len(attempts),
        "attempts": attempts,
        "capabilities": capability_outcomes,
        "remaining_action_count": len(remaining_actions),
        "remaining_action_ids": [
            str(action.get("action_id"))
            for action in fill_plan.get("actions") or []
            if isinstance(action, dict) and action.get("action_id")
        ],
    }


def _fill_target_identity(target: dict[str, Any]) -> dict[str, Any]:
    identity = {
        key: target[key]
        for key in ("type", "id", "market")
        if target.get(key) not in (None, "")
    }
    # Resource identity defaults to lower case; explicit scope resolution uses
    # upper case. Canonicalize that same market in invokes and both bindings.
    if identity.get("type") == "resource_asset" and str(identity.get("market", "")).casefold() == "resource":
        identity["market"] = "resource"
    return identity


def _taiwan_fill_window(params: dict[str, Any] | None) -> dict[str, Any]:
    from app.market.trading_calendar import taiwan_presentation_session
    session_date = taiwan_presentation_session(datetime.now(timezone.utc))["trade_date"].isoformat()
    params = params or {}
    trade_date = str(params.get("trade_date") or session_date)
    session_scope = params.get("session_scope") or "regular"
    # The current TW bar projection names its regular window current_session.
    # Use the public scope for both invoke and binding; do not alias other dates.
    if session_scope == "current_session" and trade_date == session_date:
        session_scope = "regular"
    return {"trade_date": trade_date,
        "session_scope": session_scope,
        "intraday_interval": params.get("intraday_interval") or params.get("interval") or "1m",
        "fill_plan_session": session_date}


def fill_action_id(
    *,
    capability_id: str,
    target: dict[str, Any],
    selection_version: str = public_contract.CAPABILITY_SELECTION_VERSION,
    market_data_params: dict[str, Any] | None = None,
) -> str:
    if capability_id == "intraday.bars" and target.get("type") in {"stock", "tw_stock", "tw_index"}:
        # Both generation and validation bind the same effective window. A
        # previous-session plan cannot silently become a new day's command.
        market_data_params = _taiwan_fill_window(market_data_params)
    action_seed = json.dumps(
        {
            "capability": capability_id,
            "target": _fill_target_identity(target),
            "selection_version": selection_version,
            **({"macro_fill": {key: (market_data_params or {}).get(key)
                               for key in ("macro_series_ids", "macro_pending_series", "observations")}}
               if target.get("type") == "us_macro" and capability_id in {"macro.series", "macro.observations"} else {}),
            **({"volume_fill": {key: value for key, value in (market_data_params or {}).items()
                                if key in {"volume_baseline_replay", "volume_current_trade_date", "volume_history_acquisition"}}}
               if capability_id == "market.volume_state" else {}),
            **({"historical_window": {
                "trade_date": market_data_params["trade_date"],
                "session_scope": market_data_params.get("session_scope") or "regular",
                "interval": market_data_params.get("intraday_interval") or market_data_params.get("interval") or "1m",
                **({"fill_plan_session": market_data_params["fill_plan_session"]}
                   if market_data_params.get("fill_plan_session") else {}),
            }} if capability_id == "intraday.bars" and market_data_params and market_data_params.get("trade_date") else {}),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "fill_" + hashlib.sha256(action_seed.encode("utf-8")).hexdigest()[:16]


def fill_plan_id(*, target: dict[str, Any], action_ids: list[str]) -> str:
    plan_seed = json.dumps(
        {
            "target": _fill_target_identity(target),
            "actions": action_ids,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "plan_" + hashlib.sha256(plan_seed.encode("utf-8")).hexdigest()[:16]


def selected_fill_capabilities(
    *,
    continuation: dict[str, Any],
    selection: dict[str, Any],
    target: dict[str, Any],
    scope_type: str,
    market_data_params: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    # Bind completed-session continuations to their exact market-owned window.
    if scope_type not in {"us_stock", "stock", "tw_stock", "tw_index", "market", "us_macro"}:
        market_data_params = None
    selected_action_ids = {
        str(value).strip()
        for value in continuation.get("selected_action_ids") or []
        if str(value).strip()
    }
    if not selected_action_ids:
        return ()
    plan_id = str(continuation.get("plan_id") or "").strip()
    plan_action_ids = [
        str(value).strip()
        for value in continuation.get("plan_action_ids") or []
        if str(value).strip()
    ]
    if not plan_id or not plan_action_ids:
        raise ValueError(
            "Continuation fill execution requires plan_id and plan_action_ids."
        )
    if selected_action_ids - set(plan_action_ids):
        raise ValueError(
            "Continuation selected_action_ids must be a subset of plan_action_ids."
        )
    expected_plan_id = fill_plan_id(
        target=target,
        action_ids=plan_action_ids,
    )
    if plan_id != expected_plan_id:
        raise ValueError("Continuation plan_id does not match target and plan_action_ids.")
    selected: list[str] = []
    for capability_id in list(selection.get("required") or []) + list(
        selection.get("optional") or []
    ):
        resolution = capability_resolution_for(
            scope_type=scope_type,
            capability_id=str(capability_id),
        )
        if resolution is None:
            continue
        operation = resolution.operation
        if operation not in canonical_executable_fill_operations():
            continue
        if str(capability_id) not in (
            canonical_fill_operation_produced_capabilities().get(
                operation,
                (),
            )
        ):
            continue
        expected_action_id = fill_action_id(
            capability_id=str(capability_id),
            target=target,
            selection_version=str(selection.get("version") or ""),
            market_data_params=market_data_params,
        )
        if expected_action_id in selected_action_ids:
            selected.append(str(capability_id))
    unknown_action_ids = selected_action_ids - {
        fill_action_id(
            capability_id=capability_id,
            target=target,
            selection_version=str(selection.get("version") or ""),
            market_data_params=market_data_params,
        )
        for capability_id in selected
    }
    if unknown_action_ids:
        raise ValueError(
            "Continuation contains unknown or non-executable fill action id(s): "
            + ", ".join(sorted(unknown_action_ids))
        )
    return tuple(selected)
