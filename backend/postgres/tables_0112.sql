-- Frozen PostgreSQL table and index definitions at pg_0112. Add a new revision for changes.
CREATE TABLE ai_memory (
    id SERIAL NOT NULL,
    memory_type VARCHAR(50) NOT NULL,
    scope_type VARCHAR(50) NOT NULL,
    scope_id VARCHAR(120),
    title VARCHAR(200) NOT NULL,
    content TEXT NOT NULL,
    tags_json TEXT,
    metadata_json TEXT,
    importance INTEGER NOT NULL,
    status VARCHAR(30) NOT NULL,
    source VARCHAR(80) NOT NULL,
    created_by VARCHAR(120),
    last_used_at TIMESTAMP WITH TIME ZONE,
    archived_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_ai_memory_id ON ai_memory (id);

CREATE INDEX ix_ai_memory_importance ON ai_memory (importance);

CREATE INDEX ix_ai_memory_memory_type ON ai_memory (memory_type);

CREATE INDEX ix_ai_memory_scope_id ON ai_memory (scope_id);

CREATE INDEX ix_ai_memory_scope_type ON ai_memory (scope_type);

CREATE INDEX ix_ai_memory_status ON ai_memory (status);

CREATE INDEX ix_ai_memory_title ON ai_memory (title);

CREATE TABLE app_setting (
    id SERIAL NOT NULL,
    setting_key VARCHAR(120) NOT NULL,
    value_json TEXT NOT NULL,
    source VARCHAR(80) NOT NULL,
    description TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_app_setting_id ON app_setting (id);

CREATE UNIQUE INDEX ix_app_setting_setting_key ON app_setting (setting_key);

CREATE INDEX ix_app_setting_source ON app_setting (source);

CREATE TABLE chart_drawing_snapshot (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    timeframe VARCHAR(20) NOT NULL,
    label VARCHAR(120),
    time_mode VARCHAR(20),
    selected_drawing_id VARCHAR(120),
    drawing_count INTEGER NOT NULL,
    drawings_json TEXT NOT NULL,
    summary_json TEXT,
    source VARCHAR(80) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_chart_drawing_snapshot_market_symbol_timeframe UNIQUE (market, symbol, timeframe)
);

CREATE INDEX ix_chart_drawing_snapshot_id ON chart_drawing_snapshot (id);

CREATE INDEX ix_chart_drawing_snapshot_market ON chart_drawing_snapshot (market);

CREATE INDEX ix_chart_drawing_snapshot_source ON chart_drawing_snapshot (source);

CREATE INDEX ix_chart_drawing_snapshot_symbol ON chart_drawing_snapshot (symbol);

CREATE INDEX ix_chart_drawing_snapshot_timeframe ON chart_drawing_snapshot (timeframe);

CREATE TABLE cross_market_relation (
    id SERIAL NOT NULL,
    source_market VARCHAR(16) NOT NULL,
    source_instrument_type VARCHAR(32) NOT NULL,
    source_canonical_symbol VARCHAR(80) NOT NULL,
    source_provider_symbol VARCHAR(80),
    source_exchange VARCHAR(40),
    source_currency VARCHAR(12),
    target_market VARCHAR(16) NOT NULL,
    target_instrument_type VARCHAR(32) NOT NULL,
    target_canonical_symbol VARCHAR(80) NOT NULL,
    target_provider_symbol VARCHAR(80),
    target_exchange VARCHAR(40),
    target_currency VARCHAR(12),
    relation_type VARCHAR(40) NOT NULL,
    relation_subtype VARCHAR(80),
    bucket VARCHAR(40) NOT NULL,
    directionality VARCHAR(30) NOT NULL,
    base_weight NUMERIC(8, 6) NOT NULL,
    confidence_tier VARCHAR(2) NOT NULL,
    evidence_grade VARCHAR(40) NOT NULL,
    ratio_numerator NUMERIC(20, 8),
    ratio_denominator NUMERIC(20, 8),
    depositary VARCHAR(160),
    listing_tier VARCHAR(40),
    valid_from DATE NOT NULL,
    valid_to DATE,
    verified_at TIMESTAMP WITH TIME ZONE NOT NULL,
    review_status VARCHAR(20) NOT NULL,
    is_active BOOLEAN NOT NULL,
    version INTEGER NOT NULL,
    created_by VARCHAR(160) NOT NULL,
    reviewed_by VARCHAR(160),
    reviewed_at TIMESTAMP WITH TIME ZONE,
    change_reason TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_cross_market_relation_identity_valid_from UNIQUE (source_canonical_symbol, target_canonical_symbol, relation_type, valid_from),
    CONSTRAINT uq_cross_market_relation_identity_version UNIQUE (source_canonical_symbol, target_canonical_symbol, relation_type, version),
    CONSTRAINT ck_cross_market_relation_base_weight_range CHECK (base_weight >= 0 AND base_weight <= 1),
    CONSTRAINT ck_cross_market_relation_confidence_tier CHECK (confidence_tier IN ('A', 'B', 'C', 'D')),
    CONSTRAINT ck_cross_market_relation_review_status CHECK (review_status IN ('candidate', 'approved', 'rejected', 'revoked')),
    CONSTRAINT ck_cross_market_relation_validity_range CHECK (valid_to IS NULL OR valid_to >= valid_from),
    CONSTRAINT ck_cross_market_relation_ratio_semantics CHECK (((relation_type IN ('same_equity_dr', 'secondary_listing') AND ratio_numerator IS NOT NULL AND ratio_numerator > 0 AND ratio_denominator IS NOT NULL AND ratio_denominator > 0) OR (relation_type NOT IN ('same_equity_dr', 'secondary_listing') AND ratio_numerator IS NULL AND ratio_denominator IS NULL)))
);

CREATE INDEX ix_cross_market_relation_bucket ON cross_market_relation (bucket);

CREATE INDEX ix_cross_market_relation_confidence_tier ON cross_market_relation (confidence_tier);

CREATE INDEX ix_cross_market_relation_evidence_grade ON cross_market_relation (evidence_grade);

CREATE INDEX ix_cross_market_relation_id ON cross_market_relation (id);

CREATE INDEX ix_cross_market_relation_is_active ON cross_market_relation (is_active);

CREATE INDEX ix_cross_market_relation_relation_type ON cross_market_relation (relation_type);

CREATE INDEX ix_cross_market_relation_review_status ON cross_market_relation (review_status);

CREATE INDEX ix_cross_market_relation_source_canonical_symbol ON cross_market_relation (source_canonical_symbol);

CREATE INDEX ix_cross_market_relation_source_instrument_type ON cross_market_relation (source_instrument_type);

CREATE INDEX ix_cross_market_relation_source_market ON cross_market_relation (source_market);

CREATE INDEX ix_cross_market_relation_target_canonical_symbol ON cross_market_relation (target_canonical_symbol);

CREATE INDEX ix_cross_market_relation_target_instrument_type ON cross_market_relation (target_instrument_type);

CREATE INDEX ix_cross_market_relation_target_market ON cross_market_relation (target_market);

CREATE INDEX ix_cross_market_relation_target_validity ON cross_market_relation (target_market, target_canonical_symbol, is_active, valid_from, valid_to);

CREATE INDEX ix_cross_market_relation_valid_from ON cross_market_relation (valid_from);

CREATE INDEX ix_cross_market_relation_valid_to ON cross_market_relation (valid_to);

CREATE INDEX ix_cross_market_relation_verified_at ON cross_market_relation (verified_at);

CREATE TABLE cross_market_signal_snapshot (
    id SERIAL NOT NULL,
    snapshot_id VARCHAR(40) NOT NULL,
    schema_version VARCHAR(60) NOT NULL,
    methodology_version VARCHAR(80) NOT NULL,
    relation_snapshot_version VARCHAR(120) NOT NULL,
    target_market VARCHAR(16) NOT NULL,
    target_canonical_symbol VARCHAR(80) NOT NULL,
    target_provider_symbol VARCHAR(80),
    decision_at TIMESTAMP WITH TIME ZONE NOT NULL,
    as_of DATE,
    status VARCHAR(24) NOT NULL,
    decision_usable BOOLEAN NOT NULL,
    coverage_ratio NUMERIC(10, 8) NOT NULL,
    payload_hash VARCHAR(64) NOT NULL,
    payload_json TEXT NOT NULL,
    projection_source VARCHAR(40) NOT NULL,
    source_cutoff_at TIMESTAMP WITH TIME ZONE NOT NULL,
    materialized_at TIMESTAMP WITH TIME ZONE NOT NULL,
    materialized_by VARCHAR(120) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_cross_market_signal_snapshot_id UNIQUE (snapshot_id),
    CONSTRAINT uq_cross_market_signal_snapshot_target_decision_method UNIQUE (target_canonical_symbol, decision_at, methodology_version),
    CONSTRAINT ck_cross_market_signal_snapshot_status CHECK (status IN ('ready', 'partial', 'stale', 'limited', 'blocked', 'not_applicable')),
    CONSTRAINT ck_cross_market_signal_snapshot_projection_source CHECK (projection_source = 'materialized_snapshot')
);

CREATE INDEX ix_cross_market_signal_snapshot_as_of ON cross_market_signal_snapshot (as_of);

CREATE INDEX ix_cross_market_signal_snapshot_created_at ON cross_market_signal_snapshot (created_at);

CREATE INDEX ix_cross_market_signal_snapshot_decision_at ON cross_market_signal_snapshot (decision_at);

CREATE INDEX ix_cross_market_signal_snapshot_decision_usable ON cross_market_signal_snapshot (decision_usable);

CREATE INDEX ix_cross_market_signal_snapshot_id ON cross_market_signal_snapshot (id);

CREATE INDEX ix_cross_market_signal_snapshot_materialized_at ON cross_market_signal_snapshot (materialized_at);

CREATE INDEX ix_cross_market_signal_snapshot_methodology_version ON cross_market_signal_snapshot (methodology_version);

CREATE INDEX ix_cross_market_signal_snapshot_payload_hash ON cross_market_signal_snapshot (payload_hash);

CREATE INDEX ix_cross_market_signal_snapshot_projection_source ON cross_market_signal_snapshot (projection_source);

CREATE INDEX ix_cross_market_signal_snapshot_relation_snapshot_version ON cross_market_signal_snapshot (relation_snapshot_version);

CREATE INDEX ix_cross_market_signal_snapshot_schema_version ON cross_market_signal_snapshot (schema_version);

CREATE INDEX ix_cross_market_signal_snapshot_source_cutoff_at ON cross_market_signal_snapshot (source_cutoff_at);

CREATE INDEX ix_cross_market_signal_snapshot_status ON cross_market_signal_snapshot (status);

CREATE INDEX ix_cross_market_signal_snapshot_target_canonical_symbol ON cross_market_signal_snapshot (target_canonical_symbol);

CREATE INDEX ix_cross_market_signal_snapshot_target_decision ON cross_market_signal_snapshot (target_canonical_symbol, decision_at, id);

CREATE INDEX ix_cross_market_signal_snapshot_target_market ON cross_market_signal_snapshot (target_market);

CREATE INDEX ix_cross_market_signal_snapshot_target_provider_symbol ON cross_market_signal_snapshot (target_provider_symbol);

CREATE TABLE crypto_cvd_history (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    bucket_seconds INTEGER NOT NULL,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    buy_base_volume FLOAT,
    sell_base_volume FLOAT,
    buy_quote_volume FLOAT,
    sell_quote_volume FLOAT,
    net_base_volume FLOAT,
    net_quote_volume FLOAT,
    cumulative_base_delta FLOAT,
    cumulative_quote_delta FLOAT,
    trade_count INTEGER NOT NULL,
    event_time TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_cvd_history_provider_symbol_instrument_bucket_sampled UNIQUE (provider, symbol, instrument_type, bucket_seconds, sampled_at)
);

CREATE INDEX ix_crypto_cvd_history_base_asset ON crypto_cvd_history (base_asset);

CREATE INDEX ix_crypto_cvd_history_bucket_seconds ON crypto_cvd_history (bucket_seconds);

CREATE INDEX ix_crypto_cvd_history_event_time ON crypto_cvd_history (event_time);

CREATE INDEX ix_crypto_cvd_history_exchange ON crypto_cvd_history (exchange);

CREATE INDEX ix_crypto_cvd_history_fetched_at ON crypto_cvd_history (fetched_at);

CREATE INDEX ix_crypto_cvd_history_id ON crypto_cvd_history (id);

CREATE INDEX ix_crypto_cvd_history_instrument_type ON crypto_cvd_history (instrument_type);

CREATE INDEX ix_crypto_cvd_history_provider ON crypto_cvd_history (provider);

CREATE INDEX ix_crypto_cvd_history_provider_symbol ON crypto_cvd_history (provider_symbol);

CREATE INDEX ix_crypto_cvd_history_quote_asset ON crypto_cvd_history (quote_asset);

CREATE INDEX ix_crypto_cvd_history_sampled_at ON crypto_cvd_history (sampled_at);

CREATE INDEX ix_crypto_cvd_history_symbol ON crypto_cvd_history (symbol);

CREATE TABLE crypto_derivatives_metric (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    mark_price FLOAT,
    index_price FLOAT,
    funding_rate FLOAT,
    next_funding_time TIMESTAMP WITH TIME ZONE,
    open_interest FLOAT,
    open_interest_value FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_derivatives_provider_symbol_instrument UNIQUE (provider, symbol, instrument_type)
);

CREATE INDEX ix_crypto_derivatives_metric_base_asset ON crypto_derivatives_metric (base_asset);

CREATE INDEX ix_crypto_derivatives_metric_event_time ON crypto_derivatives_metric (event_time);

CREATE INDEX ix_crypto_derivatives_metric_exchange ON crypto_derivatives_metric (exchange);

CREATE INDEX ix_crypto_derivatives_metric_fetched_at ON crypto_derivatives_metric (fetched_at);

CREATE INDEX ix_crypto_derivatives_metric_id ON crypto_derivatives_metric (id);

CREATE INDEX ix_crypto_derivatives_metric_instrument_type ON crypto_derivatives_metric (instrument_type);

CREATE INDEX ix_crypto_derivatives_metric_next_funding_time ON crypto_derivatives_metric (next_funding_time);

CREATE INDEX ix_crypto_derivatives_metric_provider ON crypto_derivatives_metric (provider);

CREATE INDEX ix_crypto_derivatives_metric_provider_symbol ON crypto_derivatives_metric (provider_symbol);

CREATE INDEX ix_crypto_derivatives_metric_quote_asset ON crypto_derivatives_metric (quote_asset);

CREATE INDEX ix_crypto_derivatives_metric_symbol ON crypto_derivatives_metric (symbol);

CREATE TABLE crypto_derivatives_metric_history (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    mark_price FLOAT,
    index_price FLOAT,
    funding_rate FLOAT,
    next_funding_time TIMESTAMP WITH TIME ZONE,
    open_interest FLOAT,
    open_interest_value FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_derivatives_history_provider_symbol_instrumen_33c4 UNIQUE (provider, symbol, instrument_type, sampled_at)
);

CREATE INDEX ix_crypto_derivatives_metric_history_base_asset ON crypto_derivatives_metric_history (base_asset);

CREATE INDEX ix_crypto_derivatives_metric_history_event_time ON crypto_derivatives_metric_history (event_time);

CREATE INDEX ix_crypto_derivatives_metric_history_exchange ON crypto_derivatives_metric_history (exchange);

CREATE INDEX ix_crypto_derivatives_metric_history_fetched_at ON crypto_derivatives_metric_history (fetched_at);

CREATE INDEX ix_crypto_derivatives_metric_history_id ON crypto_derivatives_metric_history (id);

CREATE INDEX ix_crypto_derivatives_metric_history_instrument_type ON crypto_derivatives_metric_history (instrument_type);

CREATE INDEX ix_crypto_derivatives_metric_history_next_funding_time ON crypto_derivatives_metric_history (next_funding_time);

CREATE INDEX ix_crypto_derivatives_metric_history_provider ON crypto_derivatives_metric_history (provider);

CREATE INDEX ix_crypto_derivatives_metric_history_provider_symbol ON crypto_derivatives_metric_history (provider_symbol);

CREATE INDEX ix_crypto_derivatives_metric_history_quote_asset ON crypto_derivatives_metric_history (quote_asset);

CREATE INDEX ix_crypto_derivatives_metric_history_sampled_at ON crypto_derivatives_metric_history (sampled_at);

CREATE INDEX ix_crypto_derivatives_metric_history_symbol ON crypto_derivatives_metric_history (symbol);

CREATE TABLE crypto_liquidation_event (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    liquidation_side VARCHAR(20) NOT NULL,
    order_side VARCHAR(20),
    price FLOAT,
    average_price FLOAT,
    quantity FLOAT,
    notional FLOAT,
    event_time TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_liquidation_event_identity UNIQUE (provider, symbol, instrument_type, event_time, liquidation_side, price, quantity)
);

CREATE INDEX ix_crypto_liquidation_event_base_asset ON crypto_liquidation_event (base_asset);

CREATE INDEX ix_crypto_liquidation_event_event_time ON crypto_liquidation_event (event_time);

CREATE INDEX ix_crypto_liquidation_event_exchange ON crypto_liquidation_event (exchange);

CREATE INDEX ix_crypto_liquidation_event_fetched_at ON crypto_liquidation_event (fetched_at);

CREATE INDEX ix_crypto_liquidation_event_id ON crypto_liquidation_event (id);

CREATE INDEX ix_crypto_liquidation_event_instrument_type ON crypto_liquidation_event (instrument_type);

CREATE INDEX ix_crypto_liquidation_event_liquidation_side ON crypto_liquidation_event (liquidation_side);

CREATE INDEX ix_crypto_liquidation_event_order_side ON crypto_liquidation_event (order_side);

CREATE INDEX ix_crypto_liquidation_event_provider ON crypto_liquidation_event (provider);

CREATE INDEX ix_crypto_liquidation_event_provider_symbol ON crypto_liquidation_event (provider_symbol);

CREATE INDEX ix_crypto_liquidation_event_quote_asset ON crypto_liquidation_event (quote_asset);

CREATE INDEX ix_crypto_liquidation_event_symbol ON crypto_liquidation_event (symbol);

CREATE TABLE crypto_liquidation_heatmap_cell (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    source_kind VARCHAR(40) NOT NULL,
    method VARCHAR(80) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    time_bucket TIMESTAMP WITH TIME ZONE NOT NULL,
    bucket_seconds INTEGER NOT NULL,
    price_bucket FLOAT NOT NULL,
    price_bucket_size FLOAT,
    liquidation_side VARCHAR(20) NOT NULL,
    liquidation_notional FLOAT,
    liquidation_quantity FLOAT,
    event_count INTEGER NOT NULL,
    intensity FLOAT,
    generated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_liquidation_heatmap_cell_identity UNIQUE (provider, source_kind, method, symbol, instrument_type, time_bucket, bucket_seconds, price_bucket, liquidation_side)
);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_base_asset ON crypto_liquidation_heatmap_cell (base_asset);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_bucket_seconds ON crypto_liquidation_heatmap_cell (bucket_seconds);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_exchange ON crypto_liquidation_heatmap_cell (exchange);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_fetched_at ON crypto_liquidation_heatmap_cell (fetched_at);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_generated_at ON crypto_liquidation_heatmap_cell (generated_at);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_id ON crypto_liquidation_heatmap_cell (id);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_instrument_type ON crypto_liquidation_heatmap_cell (instrument_type);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_liquidation_side ON crypto_liquidation_heatmap_cell (liquidation_side);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_method ON crypto_liquidation_heatmap_cell (method);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_price_bucket ON crypto_liquidation_heatmap_cell (price_bucket);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_provider ON crypto_liquidation_heatmap_cell (provider);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_provider_symbol ON crypto_liquidation_heatmap_cell (provider_symbol);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_quote_asset ON crypto_liquidation_heatmap_cell (quote_asset);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_source_kind ON crypto_liquidation_heatmap_cell (source_kind);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_symbol ON crypto_liquidation_heatmap_cell (symbol);

CREATE INDEX ix_crypto_liquidation_heatmap_cell_time_bucket ON crypto_liquidation_heatmap_cell (time_bucket);

CREATE TABLE crypto_liquidity_history (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    depth_limit INTEGER NOT NULL,
    best_bid_price FLOAT,
    best_bid_size FLOAT,
    best_ask_price FLOAT,
    best_ask_size FLOAT,
    spread FLOAT,
    spread_pct FLOAT,
    bids_json TEXT,
    asks_json TEXT,
    event_time TIMESTAMP WITH TIME ZONE,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_liquidity_history_provider_symbol_instrument__08cc UNIQUE (provider, symbol, instrument_type, depth_limit, sampled_at)
);

CREATE INDEX ix_crypto_liquidity_history_base_asset ON crypto_liquidity_history (base_asset);

CREATE INDEX ix_crypto_liquidity_history_depth_limit ON crypto_liquidity_history (depth_limit);

CREATE INDEX ix_crypto_liquidity_history_event_time ON crypto_liquidity_history (event_time);

CREATE INDEX ix_crypto_liquidity_history_exchange ON crypto_liquidity_history (exchange);

CREATE INDEX ix_crypto_liquidity_history_fetched_at ON crypto_liquidity_history (fetched_at);

CREATE INDEX ix_crypto_liquidity_history_id ON crypto_liquidity_history (id);

CREATE INDEX ix_crypto_liquidity_history_instrument_type ON crypto_liquidity_history (instrument_type);

CREATE INDEX ix_crypto_liquidity_history_provider ON crypto_liquidity_history (provider);

CREATE INDEX ix_crypto_liquidity_history_provider_symbol ON crypto_liquidity_history (provider_symbol);

CREATE INDEX ix_crypto_liquidity_history_quote_asset ON crypto_liquidity_history (quote_asset);

CREATE INDEX ix_crypto_liquidity_history_sampled_at ON crypto_liquidity_history (sampled_at);

CREATE INDEX ix_crypto_liquidity_history_symbol ON crypto_liquidity_history (symbol);

CREATE TABLE crypto_long_short_ratio_history (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    ratio_scope VARCHAR(60) NOT NULL,
    long_ratio FLOAT,
    short_ratio FLOAT,
    long_short_ratio FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_long_short_ratio_provider_symbol_scope_sampled UNIQUE (provider, symbol, instrument_type, ratio_scope, sampled_at)
);

CREATE INDEX ix_crypto_long_short_ratio_history_base_asset ON crypto_long_short_ratio_history (base_asset);

CREATE INDEX ix_crypto_long_short_ratio_history_event_time ON crypto_long_short_ratio_history (event_time);

CREATE INDEX ix_crypto_long_short_ratio_history_exchange ON crypto_long_short_ratio_history (exchange);

CREATE INDEX ix_crypto_long_short_ratio_history_fetched_at ON crypto_long_short_ratio_history (fetched_at);

CREATE INDEX ix_crypto_long_short_ratio_history_id ON crypto_long_short_ratio_history (id);

CREATE INDEX ix_crypto_long_short_ratio_history_instrument_type ON crypto_long_short_ratio_history (instrument_type);

CREATE INDEX ix_crypto_long_short_ratio_history_provider ON crypto_long_short_ratio_history (provider);

CREATE INDEX ix_crypto_long_short_ratio_history_provider_symbol ON crypto_long_short_ratio_history (provider_symbol);

CREATE INDEX ix_crypto_long_short_ratio_history_quote_asset ON crypto_long_short_ratio_history (quote_asset);

CREATE INDEX ix_crypto_long_short_ratio_history_ratio_scope ON crypto_long_short_ratio_history (ratio_scope);

CREATE INDEX ix_crypto_long_short_ratio_history_sampled_at ON crypto_long_short_ratio_history (sampled_at);

CREATE INDEX ix_crypto_long_short_ratio_history_symbol ON crypto_long_short_ratio_history (symbol);

CREATE TABLE crypto_market_cap_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    coin_id VARCHAR(80) NOT NULL,
    symbol VARCHAR(20) NOT NULL,
    name VARCHAR(120),
    vs_currency VARCHAR(10) NOT NULL,
    current_price FLOAT,
    market_cap FLOAT,
    market_cap_rank INTEGER,
    total_volume FLOAT,
    high_24h FLOAT,
    low_24h FLOAT,
    price_change_pct_24h FLOAT,
    circulating_supply FLOAT,
    total_supply FLOAT,
    max_supply FLOAT,
    last_updated TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_market_cap_provider_coin_currency UNIQUE (provider, coin_id, vs_currency)
);

CREATE INDEX ix_crypto_market_cap_snapshot_coin_id ON crypto_market_cap_snapshot (coin_id);

CREATE INDEX ix_crypto_market_cap_snapshot_fetched_at ON crypto_market_cap_snapshot (fetched_at);

CREATE INDEX ix_crypto_market_cap_snapshot_id ON crypto_market_cap_snapshot (id);

CREATE INDEX ix_crypto_market_cap_snapshot_last_updated ON crypto_market_cap_snapshot (last_updated);

CREATE INDEX ix_crypto_market_cap_snapshot_market_cap_rank ON crypto_market_cap_snapshot (market_cap_rank);

CREATE INDEX ix_crypto_market_cap_snapshot_provider ON crypto_market_cap_snapshot (provider);

CREATE INDEX ix_crypto_market_cap_snapshot_symbol ON crypto_market_cap_snapshot (symbol);

CREATE INDEX ix_crypto_market_cap_snapshot_vs_currency ON crypto_market_cap_snapshot (vs_currency);

CREATE TABLE crypto_ohlcv_bar (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    interval VARCHAR(10) NOT NULL,
    bar_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    base_volume FLOAT,
    quote_volume FLOAT,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_ohlcv_provider_symbol_instrument_interval_time UNIQUE (provider, symbol, instrument_type, interval, bar_time)
);

CREATE INDEX ix_crypto_ohlcv_bar_bar_time ON crypto_ohlcv_bar (bar_time);

CREATE INDEX ix_crypto_ohlcv_bar_base_asset ON crypto_ohlcv_bar (base_asset);

CREATE INDEX ix_crypto_ohlcv_bar_exchange ON crypto_ohlcv_bar (exchange);

CREATE INDEX ix_crypto_ohlcv_bar_fetched_at ON crypto_ohlcv_bar (fetched_at);

CREATE INDEX ix_crypto_ohlcv_bar_id ON crypto_ohlcv_bar (id);

CREATE INDEX ix_crypto_ohlcv_bar_instrument_type ON crypto_ohlcv_bar (instrument_type);

CREATE INDEX ix_crypto_ohlcv_bar_interval ON crypto_ohlcv_bar (interval);

CREATE INDEX ix_crypto_ohlcv_bar_provider ON crypto_ohlcv_bar (provider);

CREATE INDEX ix_crypto_ohlcv_bar_provider_symbol ON crypto_ohlcv_bar (provider_symbol);

CREATE INDEX ix_crypto_ohlcv_bar_quote_asset ON crypto_ohlcv_bar (quote_asset);

CREATE INDEX ix_crypto_ohlcv_bar_symbol ON crypto_ohlcv_bar (symbol);

CREATE TABLE crypto_order_book_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    depth_limit INTEGER NOT NULL,
    best_bid_price FLOAT,
    best_bid_size FLOAT,
    best_ask_price FLOAT,
    best_ask_size FLOAT,
    spread FLOAT,
    spread_pct FLOAT,
    bids_json TEXT,
    asks_json TEXT,
    event_time TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_order_book_provider_symbol_instrument_depth UNIQUE (provider, symbol, instrument_type, depth_limit)
);

CREATE INDEX ix_crypto_order_book_snapshot_base_asset ON crypto_order_book_snapshot (base_asset);

CREATE INDEX ix_crypto_order_book_snapshot_depth_limit ON crypto_order_book_snapshot (depth_limit);

CREATE INDEX ix_crypto_order_book_snapshot_event_time ON crypto_order_book_snapshot (event_time);

CREATE INDEX ix_crypto_order_book_snapshot_exchange ON crypto_order_book_snapshot (exchange);

CREATE INDEX ix_crypto_order_book_snapshot_fetched_at ON crypto_order_book_snapshot (fetched_at);

CREATE INDEX ix_crypto_order_book_snapshot_id ON crypto_order_book_snapshot (id);

CREATE INDEX ix_crypto_order_book_snapshot_instrument_type ON crypto_order_book_snapshot (instrument_type);

CREATE INDEX ix_crypto_order_book_snapshot_provider ON crypto_order_book_snapshot (provider);

CREATE INDEX ix_crypto_order_book_snapshot_provider_symbol ON crypto_order_book_snapshot (provider_symbol);

CREATE INDEX ix_crypto_order_book_snapshot_quote_asset ON crypto_order_book_snapshot (quote_asset);

CREATE INDEX ix_crypto_order_book_snapshot_symbol ON crypto_order_book_snapshot (symbol);

CREATE TABLE crypto_spread_history (
    id SERIAL NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    local_provider VARCHAR(40) NOT NULL,
    global_provider VARCHAR(40) NOT NULL,
    fx_provider VARCHAR(40) NOT NULL,
    local_symbol VARCHAR(40) NOT NULL,
    global_symbol VARCHAR(40) NOT NULL,
    fx_symbol VARCHAR(40) NOT NULL,
    local_price FLOAT,
    global_price FLOAT,
    fx_rate FLOAT,
    implied_twd_price FLOAT,
    spread FLOAT,
    spread_pct FLOAT,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_state_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_spread_history_base_local_global_fx_sampled UNIQUE (base_asset, local_provider, global_provider, local_symbol, global_symbol, fx_symbol, sampled_at)
);

CREATE INDEX ix_crypto_spread_history_base_asset ON crypto_spread_history (base_asset);

CREATE INDEX ix_crypto_spread_history_fx_provider ON crypto_spread_history (fx_provider);

CREATE INDEX ix_crypto_spread_history_fx_symbol ON crypto_spread_history (fx_symbol);

CREATE INDEX ix_crypto_spread_history_global_provider ON crypto_spread_history (global_provider);

CREATE INDEX ix_crypto_spread_history_global_symbol ON crypto_spread_history (global_symbol);

CREATE INDEX ix_crypto_spread_history_id ON crypto_spread_history (id);

CREATE INDEX ix_crypto_spread_history_local_provider ON crypto_spread_history (local_provider);

CREATE INDEX ix_crypto_spread_history_local_symbol ON crypto_spread_history (local_symbol);

CREATE INDEX ix_crypto_spread_history_observed_at ON crypto_spread_history (observed_at);

CREATE INDEX ix_crypto_spread_history_quote_asset ON crypto_spread_history (quote_asset);

CREATE INDEX ix_crypto_spread_history_sampled_at ON crypto_spread_history (sampled_at);

CREATE TABLE crypto_spread_snapshot (
    id SERIAL NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    local_provider VARCHAR(40) NOT NULL,
    global_provider VARCHAR(40) NOT NULL,
    fx_provider VARCHAR(40) NOT NULL,
    local_symbol VARCHAR(40) NOT NULL,
    global_symbol VARCHAR(40) NOT NULL,
    fx_symbol VARCHAR(40) NOT NULL,
    local_price FLOAT,
    global_price FLOAT,
    fx_rate FLOAT,
    implied_twd_price FLOAT,
    spread FLOAT,
    spread_pct FLOAT,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_state_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_spread_base_local_global_fx UNIQUE (base_asset, local_provider, global_provider, local_symbol, global_symbol, fx_symbol)
);

CREATE INDEX ix_crypto_spread_snapshot_base_asset ON crypto_spread_snapshot (base_asset);

CREATE INDEX ix_crypto_spread_snapshot_fx_provider ON crypto_spread_snapshot (fx_provider);

CREATE INDEX ix_crypto_spread_snapshot_fx_symbol ON crypto_spread_snapshot (fx_symbol);

CREATE INDEX ix_crypto_spread_snapshot_global_provider ON crypto_spread_snapshot (global_provider);

CREATE INDEX ix_crypto_spread_snapshot_global_symbol ON crypto_spread_snapshot (global_symbol);

CREATE INDEX ix_crypto_spread_snapshot_id ON crypto_spread_snapshot (id);

CREATE INDEX ix_crypto_spread_snapshot_local_provider ON crypto_spread_snapshot (local_provider);

CREATE INDEX ix_crypto_spread_snapshot_local_symbol ON crypto_spread_snapshot (local_symbol);

CREATE INDEX ix_crypto_spread_snapshot_observed_at ON crypto_spread_snapshot (observed_at);

CREATE INDEX ix_crypto_spread_snapshot_quote_asset ON crypto_spread_snapshot (quote_asset);

CREATE TABLE crypto_ticker_history (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    last_price FLOAT,
    bid_price FLOAT,
    bid_size FLOAT,
    ask_price FLOAT,
    ask_size FLOAT,
    high_24h FLOAT,
    low_24h FLOAT,
    price_change_24h FLOAT,
    price_change_pct_24h FLOAT,
    base_volume_24h FLOAT,
    quote_volume_24h FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    sampled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_ticker_history_provider_symbol_instrument_sampled UNIQUE (provider, symbol, instrument_type, sampled_at)
);

CREATE INDEX ix_crypto_ticker_history_base_asset ON crypto_ticker_history (base_asset);

CREATE INDEX ix_crypto_ticker_history_event_time ON crypto_ticker_history (event_time);

CREATE INDEX ix_crypto_ticker_history_exchange ON crypto_ticker_history (exchange);

CREATE INDEX ix_crypto_ticker_history_fetched_at ON crypto_ticker_history (fetched_at);

CREATE INDEX ix_crypto_ticker_history_id ON crypto_ticker_history (id);

CREATE INDEX ix_crypto_ticker_history_instrument_type ON crypto_ticker_history (instrument_type);

CREATE INDEX ix_crypto_ticker_history_provider ON crypto_ticker_history (provider);

CREATE INDEX ix_crypto_ticker_history_provider_symbol ON crypto_ticker_history (provider_symbol);

CREATE INDEX ix_crypto_ticker_history_quote_asset ON crypto_ticker_history (quote_asset);

CREATE INDEX ix_crypto_ticker_history_sampled_at ON crypto_ticker_history (sampled_at);

CREATE INDEX ix_crypto_ticker_history_symbol ON crypto_ticker_history (symbol);

CREATE TABLE crypto_ticker_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(60) NOT NULL,
    base_asset VARCHAR(20) NOT NULL,
    quote_asset VARCHAR(20) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    last_price FLOAT,
    bid_price FLOAT,
    bid_size FLOAT,
    ask_price FLOAT,
    ask_size FLOAT,
    high_24h FLOAT,
    low_24h FLOAT,
    price_change_24h FLOAT,
    price_change_pct_24h FLOAT,
    base_volume_24h FLOAT,
    quote_volume_24h FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_crypto_ticker_provider_symbol_instrument UNIQUE (provider, symbol, instrument_type)
);

CREATE INDEX ix_crypto_ticker_snapshot_base_asset ON crypto_ticker_snapshot (base_asset);

CREATE INDEX ix_crypto_ticker_snapshot_event_time ON crypto_ticker_snapshot (event_time);

CREATE INDEX ix_crypto_ticker_snapshot_exchange ON crypto_ticker_snapshot (exchange);

CREATE INDEX ix_crypto_ticker_snapshot_fetched_at ON crypto_ticker_snapshot (fetched_at);

CREATE INDEX ix_crypto_ticker_snapshot_id ON crypto_ticker_snapshot (id);

CREATE INDEX ix_crypto_ticker_snapshot_instrument_type ON crypto_ticker_snapshot (instrument_type);

CREATE INDEX ix_crypto_ticker_snapshot_provider ON crypto_ticker_snapshot (provider);

CREATE INDEX ix_crypto_ticker_snapshot_provider_symbol ON crypto_ticker_snapshot (provider_symbol);

CREATE INDEX ix_crypto_ticker_snapshot_quote_asset ON crypto_ticker_snapshot (quote_asset);

CREATE INDEX ix_crypto_ticker_snapshot_symbol ON crypto_ticker_snapshot (symbol);

CREATE TABLE dispatch_recipient_group (
    id SERIAL NOT NULL,
    name VARCHAR(120) NOT NULL,
    description TEXT,
    emails_json TEXT NOT NULL,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_dispatch_recipient_group_enabled ON dispatch_recipient_group (enabled);

CREATE INDEX ix_dispatch_recipient_group_id ON dispatch_recipient_group (id);

CREATE UNIQUE INDEX ix_dispatch_recipient_group_name ON dispatch_recipient_group (name);

CREATE TABLE job_run (
    id SERIAL NOT NULL,
    job_type VARCHAR(100) NOT NULL,
    status VARCHAR(30) NOT NULL,
    target VARCHAR(160),
    progress_current INTEGER NOT NULL,
    progress_total INTEGER NOT NULL,
    message TEXT,
    error_message TEXT,
    request_json TEXT,
    result_json TEXT,
    result_summary_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE,
    ended_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_job_run_id ON job_run (id);

CREATE INDEX ix_job_run_job_type ON job_run (job_type);

CREATE INDEX ix_job_run_status ON job_run (status);

CREATE INDEX ix_job_run_target ON job_run (target);

CREATE INDEX ix_job_run_type_created ON job_run (job_type, created_at);

CREATE INDEX ix_job_run_type_status_id ON job_run (job_type, status, id);

CREATE INDEX ix_job_run_type_target_id ON job_run (job_type, target, id);

CREATE UNIQUE INDEX uq_job_run_tw_intraday_active_demand ON job_run (job_type, target) WHERE job_type = 'tw.bootstrap_intraday_base_1m' AND substr(target, 1, 10) = 'tw-demand:' AND status IN ('queued', 'running');

CREATE UNIQUE INDEX uq_job_run_us_eod_obligation ON job_run (job_type, target) WHERE job_type = 'us.intraday_eod_obligation';

CREATE TABLE jp_company_fundamental (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    company_name VARCHAR(240),
    exchange VARCHAR(80),
    sector VARCHAR(120),
    industry VARCHAR(160),
    currency VARCHAR(10),
    market_cap BIGINT,
    enterprise_value BIGINT,
    trailing_pe FLOAT,
    forward_pe FLOAT,
    price_to_book FLOAT,
    dividend_yield FLOAT,
    beta FLOAT,
    disclosed_date DATE,
    fiscal_period VARCHAR(40),
    fiscal_year_end DATE,
    document_type VARCHAR(120),
    eps_ttm FLOAT,
    forward_eps FLOAT,
    revenue_ttm BIGINT,
    net_sales BIGINT,
    operating_profit BIGINT,
    ordinary_profit BIGINT,
    profit BIGINT,
    forecast_net_sales BIGINT,
    forecast_operating_profit BIGINT,
    forecast_ordinary_profit BIGINT,
    forecast_profit BIGINT,
    gross_margin FLOAT,
    operating_margin FLOAT,
    profit_margin FLOAT,
    return_on_equity FLOAT,
    return_on_assets FLOAT,
    revenue_growth FLOAT,
    earnings_growth FLOAT,
    total_assets BIGINT,
    equity BIGINT,
    equity_to_asset_ratio FLOAT,
    total_cash BIGINT,
    total_debt BIGINT,
    operating_cash_flow BIGINT,
    investing_cash_flow BIGINT,
    financing_cash_flow BIGINT,
    debt_to_equity FLOAT,
    current_ratio FLOAT,
    quick_ratio FLOAT,
    shares_outstanding BIGINT,
    book_value FLOAT,
    earnings_date DATE,
    ex_dividend_date DATE,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_company_fundamental_provider_symbol UNIQUE (provider, symbol)
);

CREATE INDEX ix_jp_company_fundamental_currency ON jp_company_fundamental (currency);

CREATE INDEX ix_jp_company_fundamental_disclosed_date ON jp_company_fundamental (disclosed_date);

CREATE INDEX ix_jp_company_fundamental_earnings_date ON jp_company_fundamental (earnings_date);

CREATE INDEX ix_jp_company_fundamental_ex_dividend_date ON jp_company_fundamental (ex_dividend_date);

CREATE INDEX ix_jp_company_fundamental_exchange ON jp_company_fundamental (exchange);

CREATE INDEX ix_jp_company_fundamental_fiscal_period ON jp_company_fundamental (fiscal_period);

CREATE INDEX ix_jp_company_fundamental_fiscal_year_end ON jp_company_fundamental (fiscal_year_end);

CREATE INDEX ix_jp_company_fundamental_id ON jp_company_fundamental (id);

CREATE INDEX ix_jp_company_fundamental_industry ON jp_company_fundamental (industry);

CREATE INDEX ix_jp_company_fundamental_provider ON jp_company_fundamental (provider);

CREATE INDEX ix_jp_company_fundamental_raw_payload_hash ON jp_company_fundamental (raw_payload_hash);

CREATE INDEX ix_jp_company_fundamental_sector ON jp_company_fundamental (sector);

CREATE INDEX ix_jp_company_fundamental_symbol ON jp_company_fundamental (symbol);

CREATE TABLE jp_daily_price (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    currency VARCHAR(10) NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    adjusted_close FLOAT,
    trade_volume BIGINT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_daily_price_provider_symbol_date UNIQUE (provider, symbol, trade_date)
);

CREATE INDEX ix_jp_daily_price_currency ON jp_daily_price (currency);

CREATE INDEX ix_jp_daily_price_id ON jp_daily_price (id);

CREATE INDEX ix_jp_daily_price_provider ON jp_daily_price (provider);

CREATE INDEX ix_jp_daily_price_raw_payload_hash ON jp_daily_price (raw_payload_hash);

CREATE INDEX ix_jp_daily_price_symbol ON jp_daily_price (symbol);

CREATE INDEX ix_jp_daily_price_trade_date ON jp_daily_price (trade_date);

CREATE TABLE jp_investor_type (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    section VARCHAR(80) NOT NULL,
    published_date DATE,
    start_date DATE,
    end_date DATE,
    proprietary_sell BIGINT,
    proprietary_buy BIGINT,
    proprietary_total BIGINT,
    proprietary_balance BIGINT,
    broker_sell BIGINT,
    broker_buy BIGINT,
    broker_total BIGINT,
    broker_balance BIGINT,
    total_sell BIGINT,
    total_buy BIGINT,
    total_traded BIGINT,
    total_balance BIGINT,
    individual_sell BIGINT,
    individual_buy BIGINT,
    individual_total BIGINT,
    individual_balance BIGINT,
    foreign_sell BIGINT,
    foreign_buy BIGINT,
    foreign_total BIGINT,
    foreign_balance BIGINT,
    investment_trust_sell BIGINT,
    investment_trust_buy BIGINT,
    investment_trust_total BIGINT,
    investment_trust_balance BIGINT,
    trust_bank_sell BIGINT,
    trust_bank_buy BIGINT,
    trust_bank_total BIGINT,
    trust_bank_balance BIGINT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_investor_type_provider_section_period UNIQUE (provider, section, published_date, start_date, end_date)
);

CREATE INDEX ix_jp_investor_type_end_date ON jp_investor_type (end_date);

CREATE INDEX ix_jp_investor_type_id ON jp_investor_type (id);

CREATE INDEX ix_jp_investor_type_provider ON jp_investor_type (provider);

CREATE INDEX ix_jp_investor_type_published_date ON jp_investor_type (published_date);

CREATE INDEX ix_jp_investor_type_raw_payload_hash ON jp_investor_type (raw_payload_hash);

CREATE INDEX ix_jp_investor_type_section ON jp_investor_type (section);

CREATE INDEX ix_jp_investor_type_start_date ON jp_investor_type (start_date);

CREATE TABLE jp_margin_interest (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    report_date DATE NOT NULL,
    short_volume BIGINT,
    long_volume BIGINT,
    short_negotiable_volume BIGINT,
    long_negotiable_volume BIGINT,
    short_standardized_volume BIGINT,
    long_standardized_volume BIGINT,
    issue_type VARCHAR(20),
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_margin_interest_provider_symbol_date UNIQUE (provider, symbol, report_date)
);

CREATE INDEX ix_jp_margin_interest_id ON jp_margin_interest (id);

CREATE INDEX ix_jp_margin_interest_issue_type ON jp_margin_interest (issue_type);

CREATE INDEX ix_jp_margin_interest_provider ON jp_margin_interest (provider);

CREATE INDEX ix_jp_margin_interest_raw_payload_hash ON jp_margin_interest (raw_payload_hash);

CREATE INDEX ix_jp_margin_interest_report_date ON jp_margin_interest (report_date);

CREATE INDEX ix_jp_margin_interest_symbol ON jp_margin_interest (symbol);

CREATE TABLE jp_stock_master (
    id SERIAL NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    local_code VARCHAR(20),
    security_name VARCHAR(240),
    exchange VARCHAR(80),
    market_segment VARCHAR(80),
    sector_33_code VARCHAR(20),
    sector_33_name VARCHAR(120),
    sector_17_code VARCHAR(20),
    sector_17_name VARCHAR(120),
    size_code VARCHAR(20),
    size_name VARCHAR(80),
    asset_type VARCHAR(40) NOT NULL,
    listing_source VARCHAR(40) NOT NULL,
    currency VARCHAR(10) NOT NULL,
    exchange_timezone_name VARCHAR(80),
    is_active BOOLEAN NOT NULL,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_stock_master_symbol UNIQUE (symbol)
);

CREATE INDEX ix_jp_stock_master_asset_type ON jp_stock_master (asset_type);

CREATE INDEX ix_jp_stock_master_currency ON jp_stock_master (currency);

CREATE INDEX ix_jp_stock_master_exchange ON jp_stock_master (exchange);

CREATE INDEX ix_jp_stock_master_id ON jp_stock_master (id);

CREATE INDEX ix_jp_stock_master_is_active ON jp_stock_master (is_active);

CREATE INDEX ix_jp_stock_master_listing_source ON jp_stock_master (listing_source);

CREATE INDEX ix_jp_stock_master_local_code ON jp_stock_master (local_code);

CREATE INDEX ix_jp_stock_master_market_segment ON jp_stock_master (market_segment);

CREATE INDEX ix_jp_stock_master_sector_17_code ON jp_stock_master (sector_17_code);

CREATE INDEX ix_jp_stock_master_sector_17_name ON jp_stock_master (sector_17_name);

CREATE INDEX ix_jp_stock_master_sector_33_code ON jp_stock_master (sector_33_code);

CREATE INDEX ix_jp_stock_master_sector_33_name ON jp_stock_master (sector_33_name);

CREATE INDEX ix_jp_stock_master_size_code ON jp_stock_master (size_code);

CREATE INDEX ix_jp_stock_master_size_name ON jp_stock_master (size_name);

CREATE UNIQUE INDEX ix_jp_stock_master_symbol ON jp_stock_master (symbol);

CREATE TABLE jp_watchlist_group (
    id SERIAL NOT NULL,
    parent_id INTEGER,
    group_name VARCHAR(120) NOT NULL,
    description TEXT,
    sort_order INTEGER NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(parent_id) REFERENCES jp_watchlist_group (id)
);

CREATE INDEX ix_jp_watchlist_group_group_name ON jp_watchlist_group (group_name);

CREATE INDEX ix_jp_watchlist_group_id ON jp_watchlist_group (id);

CREATE INDEX ix_jp_watchlist_group_is_active ON jp_watchlist_group (is_active);

CREATE INDEX ix_jp_watchlist_group_parent_id ON jp_watchlist_group (parent_id);

CREATE INDEX ix_jp_watchlist_group_sort_order ON jp_watchlist_group (sort_order);

CREATE TABLE kr_company_fundamental (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    corp_code VARCHAR(20),
    stock_code VARCHAR(20),
    company_name VARCHAR(240),
    fiscal_year INTEGER,
    report_code VARCHAR(20),
    report_name VARCHAR(120),
    statement_name VARCHAR(160),
    account_name VARCHAR(160),
    account_id VARCHAR(80),
    current_amount BIGINT,
    previous_amount BIGINT,
    currency VARCHAR(10),
    disclosed_date DATE,
    receipt_no VARCHAR(80),
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_company_fundamental_provider_symbol_account UNIQUE (provider, symbol, fiscal_year, report_code, statement_name, account_name)
);

CREATE INDEX ix_kr_company_fundamental_account_id ON kr_company_fundamental (account_id);

CREATE INDEX ix_kr_company_fundamental_account_name ON kr_company_fundamental (account_name);

CREATE INDEX ix_kr_company_fundamental_corp_code ON kr_company_fundamental (corp_code);

CREATE INDEX ix_kr_company_fundamental_currency ON kr_company_fundamental (currency);

CREATE INDEX ix_kr_company_fundamental_disclosed_date ON kr_company_fundamental (disclosed_date);

CREATE INDEX ix_kr_company_fundamental_fiscal_year ON kr_company_fundamental (fiscal_year);

CREATE INDEX ix_kr_company_fundamental_id ON kr_company_fundamental (id);

CREATE INDEX ix_kr_company_fundamental_provider ON kr_company_fundamental (provider);

CREATE INDEX ix_kr_company_fundamental_raw_payload_hash ON kr_company_fundamental (raw_payload_hash);

CREATE INDEX ix_kr_company_fundamental_receipt_no ON kr_company_fundamental (receipt_no);

CREATE INDEX ix_kr_company_fundamental_report_code ON kr_company_fundamental (report_code);

CREATE INDEX ix_kr_company_fundamental_statement_name ON kr_company_fundamental (statement_name);

CREATE INDEX ix_kr_company_fundamental_stock_code ON kr_company_fundamental (stock_code);

CREATE INDEX ix_kr_company_fundamental_symbol ON kr_company_fundamental (symbol);

CREATE TABLE kr_daily_price (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    currency VARCHAR(10) NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    adjusted_close FLOAT,
    price_change FLOAT,
    change_pct FLOAT,
    trade_volume BIGINT,
    trade_value BIGINT,
    market_cap BIGINT,
    listed_shares BIGINT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_daily_price_provider_symbol_date UNIQUE (provider, symbol, trade_date)
);

CREATE INDEX ix_kr_daily_price_currency ON kr_daily_price (currency);

CREATE INDEX ix_kr_daily_price_id ON kr_daily_price (id);

CREATE INDEX ix_kr_daily_price_provider ON kr_daily_price (provider);

CREATE INDEX ix_kr_daily_price_raw_payload_hash ON kr_daily_price (raw_payload_hash);

CREATE INDEX ix_kr_daily_price_symbol ON kr_daily_price (symbol);

CREATE INDEX ix_kr_daily_price_trade_date ON kr_daily_price (trade_date);

CREATE TABLE kr_index_daily_price (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    index_id VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    currency VARCHAR(10) NOT NULL,
    open_value FLOAT,
    high_value FLOAT,
    low_value FLOAT,
    close_value FLOAT,
    price_change FLOAT,
    change_pct FLOAT,
    trade_volume BIGINT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_index_daily_provider_index_date UNIQUE (provider, index_id, trade_date)
);

CREATE INDEX ix_kr_index_daily_price_currency ON kr_index_daily_price (currency);

CREATE INDEX ix_kr_index_daily_price_id ON kr_index_daily_price (id);

CREATE INDEX ix_kr_index_daily_price_index_id ON kr_index_daily_price (index_id);

CREATE INDEX ix_kr_index_daily_price_provider ON kr_index_daily_price (provider);

CREATE INDEX ix_kr_index_daily_price_raw_payload_hash ON kr_index_daily_price (raw_payload_hash);

CREATE INDEX ix_kr_index_daily_price_trade_date ON kr_index_daily_price (trade_date);

CREATE TABLE kr_investor_trade_daily (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    investor_type VARCHAR(80) NOT NULL,
    buy_value BIGINT,
    sell_value BIGINT,
    net_buy_value BIGINT,
    buy_volume BIGINT,
    sell_volume BIGINT,
    net_buy_volume BIGINT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_investor_trade_provider_symbol_date_type UNIQUE (provider, symbol, trade_date, investor_type)
);

CREATE INDEX ix_kr_investor_trade_daily_id ON kr_investor_trade_daily (id);

CREATE INDEX ix_kr_investor_trade_daily_investor_type ON kr_investor_trade_daily (investor_type);

CREATE INDEX ix_kr_investor_trade_daily_provider ON kr_investor_trade_daily (provider);

CREATE INDEX ix_kr_investor_trade_daily_raw_payload_hash ON kr_investor_trade_daily (raw_payload_hash);

CREATE INDEX ix_kr_investor_trade_daily_symbol ON kr_investor_trade_daily (symbol);

CREATE INDEX ix_kr_investor_trade_daily_trade_date ON kr_investor_trade_daily (trade_date);

CREATE TABLE kr_market_index (
    id SERIAL NOT NULL,
    index_id VARCHAR(32) NOT NULL,
    provider_symbol VARCHAR(32) NOT NULL,
    name VARCHAR(160) NOT NULL,
    short_name VARCHAR(80) NOT NULL,
    name_kr VARCHAR(160),
    market_segment VARCHAR(80) NOT NULL,
    index_family VARCHAR(80) NOT NULL,
    provider VARCHAR(40) NOT NULL,
    currency VARCHAR(10) NOT NULL,
    source_url TEXT,
    exchange_timezone_name VARCHAR(80) NOT NULL,
    sort_order INTEGER NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_market_index_index_id UNIQUE (index_id)
);

CREATE INDEX ix_kr_market_index_currency ON kr_market_index (currency);

CREATE INDEX ix_kr_market_index_id ON kr_market_index (id);

CREATE INDEX ix_kr_market_index_index_family ON kr_market_index (index_family);

CREATE UNIQUE INDEX ix_kr_market_index_index_id ON kr_market_index (index_id);

CREATE INDEX ix_kr_market_index_is_active ON kr_market_index (is_active);

CREATE INDEX ix_kr_market_index_market_segment ON kr_market_index (market_segment);

CREATE INDEX ix_kr_market_index_provider ON kr_market_index (provider);

CREATE INDEX ix_kr_market_index_provider_symbol ON kr_market_index (provider_symbol);

CREATE INDEX ix_kr_market_index_sort_order ON kr_market_index (sort_order);

CREATE TABLE kr_stock_master (
    id SERIAL NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    local_code VARCHAR(20),
    security_name VARCHAR(240),
    security_name_kr VARCHAR(240),
    exchange VARCHAR(80),
    market_segment VARCHAR(80),
    sector VARCHAR(120),
    industry VARCHAR(160),
    asset_type VARCHAR(40) NOT NULL,
    listing_source VARCHAR(40) NOT NULL,
    currency VARCHAR(10) NOT NULL,
    exchange_timezone_name VARCHAR(80),
    is_active BOOLEAN NOT NULL,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_stock_master_symbol UNIQUE (symbol)
);

CREATE INDEX ix_kr_stock_master_asset_type ON kr_stock_master (asset_type);

CREATE INDEX ix_kr_stock_master_currency ON kr_stock_master (currency);

CREATE INDEX ix_kr_stock_master_exchange ON kr_stock_master (exchange);

CREATE INDEX ix_kr_stock_master_id ON kr_stock_master (id);

CREATE INDEX ix_kr_stock_master_industry ON kr_stock_master (industry);

CREATE INDEX ix_kr_stock_master_is_active ON kr_stock_master (is_active);

CREATE INDEX ix_kr_stock_master_listing_source ON kr_stock_master (listing_source);

CREATE INDEX ix_kr_stock_master_local_code ON kr_stock_master (local_code);

CREATE INDEX ix_kr_stock_master_market_segment ON kr_stock_master (market_segment);

CREATE INDEX ix_kr_stock_master_sector ON kr_stock_master (sector);

CREATE UNIQUE INDEX ix_kr_stock_master_symbol ON kr_stock_master (symbol);

CREATE TABLE kr_watchlist_group (
    id SERIAL NOT NULL,
    parent_id INTEGER,
    group_name VARCHAR(120) NOT NULL,
    description TEXT,
    sort_order INTEGER NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(parent_id) REFERENCES kr_watchlist_group (id)
);

CREATE INDEX ix_kr_watchlist_group_group_name ON kr_watchlist_group (group_name);

CREATE INDEX ix_kr_watchlist_group_id ON kr_watchlist_group (id);

CREATE INDEX ix_kr_watchlist_group_is_active ON kr_watchlist_group (is_active);

CREATE INDEX ix_kr_watchlist_group_parent_id ON kr_watchlist_group (parent_id);

CREATE INDEX ix_kr_watchlist_group_sort_order ON kr_watchlist_group (sort_order);

CREATE TABLE macro_series_observation (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    series_id VARCHAR(80) NOT NULL,
    series_name VARCHAR(240),
    observation_date DATE NOT NULL,
    value FLOAT,
    unit VARCHAR(80),
    frequency VARCHAR(80),
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_macro_series_observation_provider_series_date UNIQUE (provider, series_id, observation_date)
);

CREATE INDEX ix_macro_series_observation_id ON macro_series_observation (id);

CREATE INDEX ix_macro_series_observation_observation_date ON macro_series_observation (observation_date);

CREATE INDEX ix_macro_series_observation_provider ON macro_series_observation (provider);

CREATE INDEX ix_macro_series_observation_raw_payload_hash ON macro_series_observation (raw_payload_hash);

CREATE INDEX ix_macro_series_observation_series_id ON macro_series_observation (series_id);

CREATE TABLE market_chip_daily (
    id SERIAL NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    market VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    close_value FLOAT,
    price_change FLOAT,
    price_change_pct FLOAT,
    trade_value BIGINT,
    foreign_futures_net_oi INTEGER,
    foreign_futures_net_oi_change INTEGER,
    retail_futures_net_oi INTEGER,
    retail_futures_net_oi_change INTEGER,
    put_volume BIGINT,
    call_volume BIGINT,
    put_call_volume_ratio_pct FLOAT,
    put_open_interest BIGINT,
    call_open_interest BIGINT,
    put_call_open_interest_ratio_pct FLOAT,
    total_institutional_net_value BIGINT,
    foreign_investor_net_value BIGINT,
    investment_trust_net_value BIGINT,
    dealer_net_value BIGINT,
    dealer_self_net_value BIGINT,
    dealer_hedge_net_value BIGINT,
    government_bank_net_value BIGINT,
    margin_balance_change_value BIGINT,
    margin_balance_change_shares BIGINT,
    short_balance_change_shares BIGINT,
    source_grade VARCHAR(50) NOT NULL,
    source_details_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_chip_daily_index_date UNIQUE (index_id, trade_date)
);

CREATE INDEX ix_market_chip_daily_id ON market_chip_daily (id);

CREATE INDEX ix_market_chip_daily_index_id ON market_chip_daily (index_id);

CREATE INDEX ix_market_chip_daily_market ON market_chip_daily (market);

CREATE INDEX ix_market_chip_daily_source_grade ON market_chip_daily (source_grade);

CREATE INDEX ix_market_chip_daily_trade_date ON market_chip_daily (trade_date);

CREATE TABLE market_daily_price_revision (
    id INTEGER NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    canonical_market VARCHAR(20),
    venue VARCHAR(20),
    instrument_type VARCHAR(32),
    trade_volume BIGINT,
    trade_value BIGINT,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    price_change FLOAT,
    transaction_count BIGINT,
    authority VARCHAR(32),
    finalization VARCHAR(32),
    official BOOLEAN,
    release_status VARCHAR(32),
    reconciliation_status VARCHAR(32),
    derivation_kind VARCHAR(96),
    aggregation_version VARCHAR(96),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id, raw_result_id)
);

CREATE INDEX ix_market_daily_revision_source_stock_date ON market_daily_price_revision (source_id, stock_id, trade_date);

CREATE INDEX ix_market_daily_revision_stock_date_read ON market_daily_price_revision (stock_id, trade_date);

CREATE TABLE market_refresh_priority (
    id SERIAL NOT NULL,
    market VARCHAR(8) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    requested_at TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_refresh_priority_identity UNIQUE (market, venue, symbol)
);

CREATE INDEX ix_market_refresh_priority_expiry ON market_refresh_priority (market, expires_at);

CREATE TABLE portfolio_holding (
    account_ref VARCHAR(128) DEFAULT 'unbound' NOT NULL,
    position_type VARCHAR(32) DEFAULT 'legacy_unclassified' NOT NULL,
    side VARCHAR(12) DEFAULT 'long' NOT NULL,
    quantity_unit VARCHAR(16) DEFAULT 'SHARES' NOT NULL,
    revision INTEGER DEFAULT '0' NOT NULL,
    reconciliation_status VARCHAR(40) DEFAULT 'unconfirmed' NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE,
    confirmed_at TIMESTAMP WITH TIME ZONE,
    evidence_json TEXT DEFAULT '{}' NOT NULL,
    id SERIAL NOT NULL,
    market VARCHAR(10) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    symbol_name VARCHAR(240),
    quantity FLOAT NOT NULL,
    cost_amount FLOAT,
    currency VARCHAR(10) NOT NULL,
    source VARCHAR(40) NOT NULL,
    source_updated_at TIMESTAMP WITH TIME ZONE,
    note TEXT,
    tags TEXT,
    strategy_horizon VARCHAR(40),
    opened_at DATE,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_portfolio_position UNIQUE (account_ref, market, symbol, position_type, side)
);

CREATE INDEX ix_portfolio_holding_currency ON portfolio_holding (currency);

CREATE INDEX ix_portfolio_holding_id ON portfolio_holding (id);

CREATE INDEX ix_portfolio_holding_is_active ON portfolio_holding (is_active);

CREATE INDEX ix_portfolio_holding_market ON portfolio_holding (market);

CREATE INDEX ix_portfolio_holding_market_symbol ON portfolio_holding (market, symbol);

CREATE INDEX ix_portfolio_holding_source ON portfolio_holding (source);

CREATE INDEX ix_portfolio_holding_symbol ON portfolio_holding (symbol);

CREATE TABLE portfolio_receipt (
    observation_accepted BOOLEAN DEFAULT '0' NOT NULL,
    before_json TEXT DEFAULT '{}' NOT NULL,
    revision SERIAL NOT NULL,
    operation_id VARCHAR(180) NOT NULL,
    kind VARCHAR(32) NOT NULL,
    market VARCHAR(10) NOT NULL,
    account_ref VARCHAR(128) NOT NULL,
    recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
    evidence_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (revision),
    UNIQUE (operation_id)
);

CREATE INDEX ix_portfolio_receipt_scope ON portfolio_receipt (market, account_ref, revision);

CREATE TABLE radar_backtest_run (
    id SERIAL NOT NULL,
    run_key VARCHAR(128) NOT NULL,
    status VARCHAR(30) NOT NULL,
    rule_version VARCHAR(80) NOT NULL,
    rule_config_hash VARCHAR(64) NOT NULL,
    feature_version VARCHAR(80) NOT NULL,
    feature_config_hash VARCHAR(64) NOT NULL,
    outcome_contract_version VARCHAR(80) NOT NULL,
    outcome_config_hash VARCHAR(64) NOT NULL,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    purge_trading_days INTEGER NOT NULL,
    embargo_trading_days INTEGER NOT NULL,
    requested_sample_count INTEGER NOT NULL,
    eligible_sample_count INTEGER NOT NULL,
    excluded_sample_count INTEGER NOT NULL,
    coverage_ratio FLOAT NOT NULL,
    horizons_json TEXT NOT NULL,
    universe_json TEXT NOT NULL,
    coverage_json TEXT NOT NULL,
    split_json TEXT NOT NULL,
    baseline_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    limitations_json TEXT NOT NULL,
    error_message TEXT,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    completed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_radar_backtest_run_feature_config_hash ON radar_backtest_run (feature_config_hash);

CREATE INDEX ix_radar_backtest_run_feature_version ON radar_backtest_run (feature_version);

CREATE INDEX ix_radar_backtest_run_id ON radar_backtest_run (id);

CREATE INDEX ix_radar_backtest_run_outcome_config_hash ON radar_backtest_run (outcome_config_hash);

CREATE INDEX ix_radar_backtest_run_outcome_contract_version ON radar_backtest_run (outcome_contract_version);

CREATE INDEX ix_radar_backtest_run_period_end ON radar_backtest_run (period_end);

CREATE INDEX ix_radar_backtest_run_period_start ON radar_backtest_run (period_start);

CREATE INDEX ix_radar_backtest_run_rule_config_hash ON radar_backtest_run (rule_config_hash);

CREATE INDEX ix_radar_backtest_run_rule_version ON radar_backtest_run (rule_version);

CREATE UNIQUE INDEX ix_radar_backtest_run_run_key ON radar_backtest_run (run_key);

CREATE INDEX ix_radar_backtest_run_status ON radar_backtest_run (status);

CREATE TABLE radar_feature_snapshot (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    signal_trade_date DATE NOT NULL,
    effective_at TIMESTAMP WITH TIME ZONE NOT NULL,
    available_at TIMESTAMP WITH TIME ZONE NOT NULL,
    source_available_at TIMESTAMP WITH TIME ZONE NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    feature_basis VARCHAR(40) NOT NULL,
    source_timeframe VARCHAR(20) NOT NULL,
    feature_version VARCHAR(80) NOT NULL,
    feature_config_hash VARCHAR(64) NOT NULL,
    input_manifest_hash VARCHAR(64) NOT NULL,
    market_data_revision VARCHAR(128),
    data_status VARCHAR(30) NOT NULL,
    freshness_status VARCHAR(30) NOT NULL,
    freshness_score FLOAT NOT NULL,
    completeness_score FLOAT NOT NULL,
    source_quality_score FLOAT NOT NULL,
    data_quality_score FLOAT NOT NULL,
    is_provisional BOOLEAN NOT NULL,
    is_stale BOOLEAN NOT NULL,
    close_price FLOAT,
    previous_close FLOAT,
    volume BIGINT,
    signal_atr FLOAT,
    features_json TEXT NOT NULL,
    signals_json TEXT NOT NULL,
    input_manifest_json TEXT NOT NULL,
    data_limitations_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_feature_snapshot_identity UNIQUE (market, stock_id, signal_trade_date, feature_basis, feature_version, feature_config_hash, input_manifest_hash)
);

CREATE INDEX ix_radar_feature_snapshot_available_at ON radar_feature_snapshot (available_at);

CREATE INDEX ix_radar_feature_snapshot_data_status ON radar_feature_snapshot (data_status);

CREATE INDEX ix_radar_feature_snapshot_effective_at ON radar_feature_snapshot (effective_at);

CREATE INDEX ix_radar_feature_snapshot_feature_basis ON radar_feature_snapshot (feature_basis);

CREATE INDEX ix_radar_feature_snapshot_feature_config_hash ON radar_feature_snapshot (feature_config_hash);

CREATE INDEX ix_radar_feature_snapshot_feature_version ON radar_feature_snapshot (feature_version);

CREATE INDEX ix_radar_feature_snapshot_freshness_status ON radar_feature_snapshot (freshness_status);

CREATE INDEX ix_radar_feature_snapshot_id ON radar_feature_snapshot (id);

CREATE INDEX ix_radar_feature_snapshot_input_manifest_hash ON radar_feature_snapshot (input_manifest_hash);

CREATE INDEX ix_radar_feature_snapshot_is_provisional ON radar_feature_snapshot (is_provisional);

CREATE INDEX ix_radar_feature_snapshot_is_stale ON radar_feature_snapshot (is_stale);

CREATE INDEX ix_radar_feature_snapshot_market ON radar_feature_snapshot (market);

CREATE INDEX ix_radar_feature_snapshot_observed_at ON radar_feature_snapshot (observed_at);

CREATE INDEX ix_radar_feature_snapshot_signal_trade_date ON radar_feature_snapshot (signal_trade_date);

CREATE INDEX ix_radar_feature_snapshot_source_available_at ON radar_feature_snapshot (source_available_at);

CREATE INDEX ix_radar_feature_snapshot_source_timeframe ON radar_feature_snapshot (source_timeframe);

CREATE INDEX ix_radar_feature_snapshot_stock_id ON radar_feature_snapshot (stock_id);

CREATE TABLE radar_rule_config (
    id SERIAL NOT NULL,
    contract_type VARCHAR(40) NOT NULL,
    version VARCHAR(80) NOT NULL,
    config_hash VARCHAR(64) NOT NULL,
    status VARCHAR(30) NOT NULL,
    config_json TEXT NOT NULL,
    description TEXT,
    code_commit_sha VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_rule_config_contract_version_hash UNIQUE (contract_type, version, config_hash)
);

CREATE INDEX ix_radar_rule_config_code_commit_sha ON radar_rule_config (code_commit_sha);

CREATE INDEX ix_radar_rule_config_config_hash ON radar_rule_config (config_hash);

CREATE INDEX ix_radar_rule_config_contract_type ON radar_rule_config (contract_type);

CREATE INDEX ix_radar_rule_config_id ON radar_rule_config (id);

CREATE INDEX ix_radar_rule_config_status ON radar_rule_config (status);

CREATE INDEX ix_radar_rule_config_version ON radar_rule_config (version);

CREATE TABLE resource_market_instrument (
    id SERIAL NOT NULL,
    key VARCHAR(80) NOT NULL,
    root_folder VARCHAR(40) NOT NULL,
    "group" VARCHAR(40) NOT NULL,
    asset_class VARCHAR(40) NOT NULL,
    name VARCHAR(120) NOT NULL,
    display_name VARCHAR(120) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    provider_symbol VARCHAR(80) NOT NULL,
    base_asset VARCHAR(30) NOT NULL,
    quote_asset VARCHAR(30) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    contract_type VARCHAR(40) NOT NULL,
    tradable BOOLEAN NOT NULL,
    trade_candidate BOOLEAN NOT NULL,
    resources_json TEXT,
    provider_status VARCHAR(40) NOT NULL,
    notes TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_resource_market_instrument_key UNIQUE (key)
);

CREATE INDEX ix_resource_market_instrument_asset_class ON resource_market_instrument (asset_class);

CREATE INDEX ix_resource_market_instrument_base_asset ON resource_market_instrument (base_asset);

CREATE INDEX ix_resource_market_instrument_contract_type ON resource_market_instrument (contract_type);

CREATE INDEX ix_resource_market_instrument_exchange ON resource_market_instrument (exchange);

CREATE INDEX ix_resource_market_instrument_group ON resource_market_instrument ("group");

CREATE INDEX ix_resource_market_instrument_id ON resource_market_instrument (id);

CREATE INDEX ix_resource_market_instrument_instrument_type ON resource_market_instrument (instrument_type);

CREATE INDEX ix_resource_market_instrument_key ON resource_market_instrument (key);

CREATE INDEX ix_resource_market_instrument_provider ON resource_market_instrument (provider);

CREATE INDEX ix_resource_market_instrument_provider_status ON resource_market_instrument (provider_status);

CREATE INDEX ix_resource_market_instrument_provider_symbol ON resource_market_instrument (provider_symbol);

CREATE INDEX ix_resource_market_instrument_quote_asset ON resource_market_instrument (quote_asset);

CREATE INDEX ix_resource_market_instrument_root_folder ON resource_market_instrument (root_folder);

CREATE INDEX ix_resource_market_instrument_symbol ON resource_market_instrument (symbol);

CREATE INDEX ix_resource_market_instrument_tradable ON resource_market_instrument (tradable);

CREATE INDEX ix_resource_market_instrument_trade_candidate ON resource_market_instrument (trade_candidate);

CREATE TABLE resource_ohlcv_bar (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(80) NOT NULL,
    name VARCHAR(120),
    root_folder VARCHAR(40) NOT NULL,
    "group" VARCHAR(40) NOT NULL,
    asset_class VARCHAR(40) NOT NULL,
    base_asset VARCHAR(30) NOT NULL,
    quote_asset VARCHAR(30) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    contract_key VARCHAR(80) NOT NULL,
    contract_month VARCHAR(20),
    interval VARCHAR(10) NOT NULL,
    bar_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    volume FLOAT,
    open_interest FLOAT,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_resource_ohlcv_provider_symbol_instrument_contract_i_1db5 UNIQUE (provider, symbol, instrument_type, contract_key, interval, bar_time)
);

CREATE INDEX ix_resource_ohlcv_bar_asset_class ON resource_ohlcv_bar (asset_class);

CREATE INDEX ix_resource_ohlcv_bar_bar_time ON resource_ohlcv_bar (bar_time);

CREATE INDEX ix_resource_ohlcv_bar_base_asset ON resource_ohlcv_bar (base_asset);

CREATE INDEX ix_resource_ohlcv_bar_contract_key ON resource_ohlcv_bar (contract_key);

CREATE INDEX ix_resource_ohlcv_bar_contract_month ON resource_ohlcv_bar (contract_month);

CREATE INDEX ix_resource_ohlcv_bar_exchange ON resource_ohlcv_bar (exchange);

CREATE INDEX ix_resource_ohlcv_bar_fetched_at ON resource_ohlcv_bar (fetched_at);

CREATE INDEX ix_resource_ohlcv_bar_group ON resource_ohlcv_bar ("group");

CREATE INDEX ix_resource_ohlcv_bar_id ON resource_ohlcv_bar (id);

CREATE INDEX ix_resource_ohlcv_bar_instrument_type ON resource_ohlcv_bar (instrument_type);

CREATE INDEX ix_resource_ohlcv_bar_interval ON resource_ohlcv_bar (interval);

CREATE INDEX ix_resource_ohlcv_bar_provider ON resource_ohlcv_bar (provider);

CREATE INDEX ix_resource_ohlcv_bar_provider_symbol ON resource_ohlcv_bar (provider_symbol);

CREATE INDEX ix_resource_ohlcv_bar_quote_asset ON resource_ohlcv_bar (quote_asset);

CREATE INDEX ix_resource_ohlcv_bar_root_folder ON resource_ohlcv_bar (root_folder);

CREATE INDEX ix_resource_ohlcv_bar_symbol ON resource_ohlcv_bar (symbol);

CREATE INDEX ix_resource_ohlcv_contract_interval_bar_time ON resource_ohlcv_bar (provider, symbol, instrument_type, contract_key, interval, bar_time, id);

CREATE INDEX ix_resource_ohlcv_contract_interval_fetched ON resource_ohlcv_bar (provider, symbol, instrument_type, contract_key, interval, fetched_at, id);

CREATE INDEX ix_resource_ohlcv_symbol_interval_bar_time ON resource_ohlcv_bar (symbol, interval, bar_time, id);

CREATE TABLE resource_quote_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    exchange VARCHAR(80) NOT NULL,
    symbol VARCHAR(40) NOT NULL,
    provider_symbol VARCHAR(80) NOT NULL,
    name VARCHAR(120),
    root_folder VARCHAR(40) NOT NULL,
    "group" VARCHAR(40) NOT NULL,
    asset_class VARCHAR(40) NOT NULL,
    base_asset VARCHAR(30) NOT NULL,
    quote_asset VARCHAR(30) NOT NULL,
    instrument_type VARCHAR(30) NOT NULL,
    contract_key VARCHAR(80) NOT NULL,
    contract_month VARCHAR(20),
    last_price FLOAT,
    bid_price FLOAT,
    ask_price FLOAT,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    previous_close FLOAT,
    price_change FLOAT,
    price_change_pct FLOAT,
    volume FLOAT,
    open_interest FLOAT,
    event_time TIMESTAMP WITH TIME ZONE,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_resource_quote_provider_symbol_instrument_contract UNIQUE (provider, symbol, instrument_type, contract_key)
);

CREATE INDEX ix_resource_quote_contract_fetched ON resource_quote_snapshot (provider, symbol, instrument_type, contract_key, fetched_at, id);

CREATE INDEX ix_resource_quote_snapshot_asset_class ON resource_quote_snapshot (asset_class);

CREATE INDEX ix_resource_quote_snapshot_base_asset ON resource_quote_snapshot (base_asset);

CREATE INDEX ix_resource_quote_snapshot_contract_key ON resource_quote_snapshot (contract_key);

CREATE INDEX ix_resource_quote_snapshot_contract_month ON resource_quote_snapshot (contract_month);

CREATE INDEX ix_resource_quote_snapshot_event_time ON resource_quote_snapshot (event_time);

CREATE INDEX ix_resource_quote_snapshot_exchange ON resource_quote_snapshot (exchange);

CREATE INDEX ix_resource_quote_snapshot_fetched_at ON resource_quote_snapshot (fetched_at);

CREATE INDEX ix_resource_quote_snapshot_group ON resource_quote_snapshot ("group");

CREATE INDEX ix_resource_quote_snapshot_id ON resource_quote_snapshot (id);

CREATE INDEX ix_resource_quote_snapshot_instrument_type ON resource_quote_snapshot (instrument_type);

CREATE INDEX ix_resource_quote_snapshot_provider ON resource_quote_snapshot (provider);

CREATE INDEX ix_resource_quote_snapshot_provider_symbol ON resource_quote_snapshot (provider_symbol);

CREATE INDEX ix_resource_quote_snapshot_quote_asset ON resource_quote_snapshot (quote_asset);

CREATE INDEX ix_resource_quote_snapshot_root_folder ON resource_quote_snapshot (root_folder);

CREATE INDEX ix_resource_quote_snapshot_symbol ON resource_quote_snapshot (symbol);

CREATE INDEX ix_resource_quote_symbol_fetched ON resource_quote_snapshot (symbol, fetched_at, id);

CREATE TABLE source_registry (
    id SERIAL NOT NULL,
    source_name VARCHAR(120) NOT NULL,
    source_type VARCHAR(50) NOT NULL,
    category VARCHAR(80) NOT NULL,
    endpoint_url TEXT,
    enabled BOOLEAN NOT NULL,
    fetch_interval_minutes INTEGER,
    priority INTEGER NOT NULL,
    parser_type VARCHAR(80),
    auth_type VARCHAR(50) NOT NULL,
    reliability_level VARCHAR(50) NOT NULL,
    last_success_at TIMESTAMP WITH TIME ZONE,
    last_error_at TIMESTAMP WITH TIME ZONE,
    last_error_message TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_source_registry_category ON source_registry (category);

CREATE INDEX ix_source_registry_enabled ON source_registry (enabled);

CREATE INDEX ix_source_registry_id ON source_registry (id);

CREATE UNIQUE INDEX ix_source_registry_source_name ON source_registry (source_name);

CREATE INDEX ix_source_registry_source_type ON source_registry (source_type);

CREATE TABLE stock_master (
    id SERIAL NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    market VARCHAR(50) NOT NULL,
    instrument_type VARCHAR(50) NOT NULL,
    industry VARCHAR(120),
    category VARCHAR(120),
    is_active BOOLEAN NOT NULL,
    notes TEXT,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_stock_master_stock_id UNIQUE (stock_id)
);

CREATE INDEX ix_stock_master_category ON stock_master (category);

CREATE INDEX ix_stock_master_id ON stock_master (id);

CREATE INDEX ix_stock_master_industry ON stock_master (industry);

CREATE INDEX ix_stock_master_instrument_type ON stock_master (instrument_type);

CREATE INDEX ix_stock_master_is_active ON stock_master (is_active);

CREATE INDEX ix_stock_master_market ON stock_master (market);

CREATE UNIQUE INDEX ix_stock_master_stock_id ON stock_master (stock_id);

CREATE TABLE taiwan_derivatives_large_trader_daily (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    trade_date DATE NOT NULL,
    instrument_type VARCHAR(20) NOT NULL,
    contract_code VARCHAR(20) NOT NULL,
    contract_name VARCHAR(160),
    option_type VARCHAR(20) NOT NULL,
    settlement_bucket VARCHAR(20) NOT NULL,
    trader_type VARCHAR(30) NOT NULL,
    top5_buy BIGINT,
    top5_sell BIGINT,
    top10_buy BIGINT,
    top10_sell BIGINT,
    market_open_interest BIGINT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_deriv_large_trader_contract_bucket UNIQUE (provider, trade_date, instrument_type, contract_code, option_type, settlement_bucket, trader_type)
);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_contract_code ON taiwan_derivatives_large_trader_daily (contract_code);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_fetched_at ON taiwan_derivatives_large_trader_daily (fetched_at);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_id ON taiwan_derivatives_large_trader_daily (id);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_instrument_type ON taiwan_derivatives_large_trader_daily (instrument_type);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_option_type ON taiwan_derivatives_large_trader_daily (option_type);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_provider ON taiwan_derivatives_large_trader_daily (provider);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_settlement_bucket ON taiwan_derivatives_large_trader_daily (settlement_bucket);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_source ON taiwan_derivatives_large_trader_daily (source);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_trade_date ON taiwan_derivatives_large_trader_daily (trade_date);

CREATE INDEX ix_taiwan_derivatives_large_trader_daily_trader_type ON taiwan_derivatives_large_trader_daily (trader_type);

CREATE TABLE taiwan_etf_inav_snapshot (
    id SERIAL NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fund_short_name VARCHAR(320),
    investment_area VARCHAR(20),
    estimated_nav NUMERIC(20, 6) NOT NULL,
    nav_change NUMERIC(20, 6),
    market_price NUMERIC(20, 6),
    price_change NUMERIC(20, 6),
    premium_discount_pct NUMERIC(14, 6),
    source VARCHAR(80) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_taiwan_etf_inav_snapshot_stock_time UNIQUE (stock_id, observed_at)
);

CREATE INDEX ix_taiwan_etf_inav_snapshot_id ON taiwan_etf_inav_snapshot (id);

CREATE INDEX ix_taiwan_etf_inav_snapshot_observed_at ON taiwan_etf_inav_snapshot (observed_at);

CREATE INDEX ix_taiwan_etf_inav_snapshot_source ON taiwan_etf_inav_snapshot (source);

CREATE INDEX ix_taiwan_etf_inav_snapshot_stock_id ON taiwan_etf_inav_snapshot (stock_id);

CREATE INDEX ix_taiwan_etf_inav_snapshot_stock_time ON taiwan_etf_inav_snapshot (stock_id, observed_at);

CREATE TABLE taiwan_etf_nav_daily (
    id SERIAL NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    nav_date DATE NOT NULL,
    issuer_name VARCHAR(240),
    fund_name VARCHAR(320),
    nav NUMERIC(20, 6),
    previous_nav NUMERIC(20, 6),
    nav_change NUMERIC(20, 6),
    nav_change_pct NUMERIC(14, 6),
    close_price NUMERIC(20, 6),
    premium_discount_pct NUMERIC(14, 6),
    benchmark_name VARCHAR(320),
    benchmark_date DATE,
    benchmark_close NUMERIC(20, 6),
    benchmark_previous_close NUMERIC(20, 6),
    benchmark_change NUMERIC(20, 6),
    benchmark_change_pct NUMERIC(14, 6),
    source VARCHAR(80) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_taiwan_etf_nav_daily_stock_date UNIQUE (stock_id, nav_date)
);

CREATE INDEX ix_taiwan_etf_nav_daily_id ON taiwan_etf_nav_daily (id);

CREATE INDEX ix_taiwan_etf_nav_daily_nav_date ON taiwan_etf_nav_daily (nav_date);

CREATE INDEX ix_taiwan_etf_nav_daily_source ON taiwan_etf_nav_daily (source);

CREATE INDEX ix_taiwan_etf_nav_daily_stock_date ON taiwan_etf_nav_daily (stock_id, nav_date);

CREATE INDEX ix_taiwan_etf_nav_daily_stock_id ON taiwan_etf_nav_daily (stock_id);

CREATE TABLE taiwan_etf_pcf_snapshot (
    id SERIAL NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    effective_date DATE NOT NULL,
    reference_date DATE,
    fund_id VARCHAR(40),
    fund_name VARCHAR(320),
    full_name VARCHAR(480),
    name_en VARCHAR(480),
    total_net_assets NUMERIC(24, 6),
    issued_units BIGINT,
    unit_nav NUMERIC(20, 6),
    creation_unit BIGINT,
    estimated_creation_value NUMERIC(24, 6),
    estimated_cash_component NUMERIC(24, 6),
    unit_change BIGINT,
    actual_cash_component NUMERIC(24, 6),
    redemption_method VARCHAR(40) NOT NULL,
    source_updated_at TIMESTAMP WITH TIME ZONE,
    source VARCHAR(80) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_taiwan_etf_pcf_snapshot_stock_date UNIQUE (stock_id, effective_date)
);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_effective_date ON taiwan_etf_pcf_snapshot (effective_date);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_id ON taiwan_etf_pcf_snapshot (id);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_redemption_method ON taiwan_etf_pcf_snapshot (redemption_method);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_reference_date ON taiwan_etf_pcf_snapshot (reference_date);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_source ON taiwan_etf_pcf_snapshot (source);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_stock_date ON taiwan_etf_pcf_snapshot (stock_id, effective_date);

CREATE INDEX ix_taiwan_etf_pcf_snapshot_stock_id ON taiwan_etf_pcf_snapshot (stock_id);

CREATE TABLE taiwan_etf_profile (
    id SERIAL NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    market VARCHAR(20) NOT NULL,
    report_date DATE,
    fund_short_name VARCHAR(160),
    fund_name VARCHAR(320),
    fund_name_en VARCHAR(320),
    fund_type VARCHAR(160),
    benchmark_name VARCHAR(320),
    is_customized_index BOOLEAN,
    investment_scope TEXT,
    has_performance_benchmark BOOLEAN,
    performance_benchmark_name VARCHAR(320),
    has_foreign_components BOOLEAN,
    tax_id VARCHAR(20),
    established_date DATE,
    listed_date DATE,
    fund_manager VARCHAR(160),
    issued_units BIGINT,
    custodian VARCHAR(160),
    issuer_name VARCHAR(240),
    source VARCHAR(80) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_taiwan_etf_profile_stock_id UNIQUE (stock_id)
);

CREATE INDEX ix_taiwan_etf_profile_fund_type ON taiwan_etf_profile (fund_type);

CREATE INDEX ix_taiwan_etf_profile_id ON taiwan_etf_profile (id);

CREATE INDEX ix_taiwan_etf_profile_market ON taiwan_etf_profile (market);

CREATE INDEX ix_taiwan_etf_profile_report_date ON taiwan_etf_profile (report_date);

CREATE INDEX ix_taiwan_etf_profile_source ON taiwan_etf_profile (source);

CREATE UNIQUE INDEX ix_taiwan_etf_profile_stock_id ON taiwan_etf_profile (stock_id);

CREATE TABLE taiwan_futures_daily_bar (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    market VARCHAR(20) NOT NULL,
    symbol VARCHAR(20) NOT NULL,
    product_code VARCHAR(20) NOT NULL,
    product_name VARCHAR(80) NOT NULL,
    contract_symbol VARCHAR(40) NOT NULL,
    contract_month VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    settlement_price FLOAT,
    change FLOAT,
    change_pct FLOAT,
    after_hours_volume BIGINT,
    regular_volume BIGINT,
    total_volume BIGINT,
    open_interest BIGINT,
    bid_price FLOAT,
    ask_price FLOAT,
    historical_high_price FLOAT,
    historical_low_price FLOAT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_futures_daily_provider_symbol_contract_date UNIQUE (provider, symbol, contract_month, trade_date)
);

CREATE INDEX ix_taiwan_futures_daily_bar_contract_month ON taiwan_futures_daily_bar (contract_month);

CREATE INDEX ix_taiwan_futures_daily_bar_contract_symbol ON taiwan_futures_daily_bar (contract_symbol);

CREATE INDEX ix_taiwan_futures_daily_bar_fetched_at ON taiwan_futures_daily_bar (fetched_at);

CREATE INDEX ix_taiwan_futures_daily_bar_id ON taiwan_futures_daily_bar (id);

CREATE INDEX ix_taiwan_futures_daily_bar_market ON taiwan_futures_daily_bar (market);

CREATE INDEX ix_taiwan_futures_daily_bar_product_code ON taiwan_futures_daily_bar (product_code);

CREATE INDEX ix_taiwan_futures_daily_bar_provider ON taiwan_futures_daily_bar (provider);

CREATE INDEX ix_taiwan_futures_daily_bar_source ON taiwan_futures_daily_bar (source);

CREATE INDEX ix_taiwan_futures_daily_bar_symbol ON taiwan_futures_daily_bar (symbol);

CREATE INDEX ix_taiwan_futures_daily_bar_trade_date ON taiwan_futures_daily_bar (trade_date);

CREATE TABLE taiwan_futures_intraday_bar (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    market VARCHAR(20) NOT NULL,
    symbol VARCHAR(20) NOT NULL,
    product_code VARCHAR(20) NOT NULL,
    product_name VARCHAR(80) NOT NULL,
    contract_symbol VARCHAR(40) NOT NULL,
    contract_month VARCHAR(20),
    session VARCHAR(20) NOT NULL,
    interval VARCHAR(10) NOT NULL,
    bar_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    total_volume BIGINT,
    open_interest BIGINT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_futures_bar_provider_symbol_contract_interval_time UNIQUE (provider, symbol, contract_month, interval, bar_time)
);

CREATE INDEX ix_taiwan_futures_intraday_bar_bar_time ON taiwan_futures_intraday_bar (bar_time);

CREATE INDEX ix_taiwan_futures_intraday_bar_contract_month ON taiwan_futures_intraday_bar (contract_month);

CREATE INDEX ix_taiwan_futures_intraday_bar_contract_symbol ON taiwan_futures_intraday_bar (contract_symbol);

CREATE INDEX ix_taiwan_futures_intraday_bar_id ON taiwan_futures_intraday_bar (id);

CREATE INDEX ix_taiwan_futures_intraday_bar_interval ON taiwan_futures_intraday_bar (interval);

CREATE INDEX ix_taiwan_futures_intraday_bar_market ON taiwan_futures_intraday_bar (market);

CREATE INDEX ix_taiwan_futures_intraday_bar_product_code ON taiwan_futures_intraday_bar (product_code);

CREATE INDEX ix_taiwan_futures_intraday_bar_provider ON taiwan_futures_intraday_bar (provider);

CREATE INDEX ix_taiwan_futures_intraday_bar_session ON taiwan_futures_intraday_bar (session);

CREATE INDEX ix_taiwan_futures_intraday_bar_source ON taiwan_futures_intraday_bar (source);

CREATE INDEX ix_taiwan_futures_intraday_bar_symbol ON taiwan_futures_intraday_bar (symbol);

CREATE TABLE taiwan_futures_quote_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    market VARCHAR(20) NOT NULL,
    symbol VARCHAR(20) NOT NULL,
    product_code VARCHAR(20) NOT NULL,
    product_name VARCHAR(80) NOT NULL,
    contract_symbol VARCHAR(40) NOT NULL,
    contract_month VARCHAR(20),
    session VARCHAR(20) NOT NULL,
    trade_date DATE,
    quote_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    last_price FLOAT,
    reference_price FLOAT,
    settlement_price FLOAT,
    change FLOAT,
    change_pct FLOAT,
    amplitude_pct FLOAT,
    total_volume BIGINT,
    open_interest BIGINT,
    bid_price FLOAT,
    bid_size BIGINT,
    ask_price FLOAT,
    ask_size BIGINT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_futures_quote_provider_symbol_contract_session_time UNIQUE (provider, symbol, contract_month, session, quote_time)
);

CREATE INDEX ix_taiwan_futures_quote_snapshot_contract_month ON taiwan_futures_quote_snapshot (contract_month);

CREATE INDEX ix_taiwan_futures_quote_snapshot_contract_symbol ON taiwan_futures_quote_snapshot (contract_symbol);

CREATE INDEX ix_taiwan_futures_quote_snapshot_fetched_at ON taiwan_futures_quote_snapshot (fetched_at);

CREATE INDEX ix_taiwan_futures_quote_snapshot_id ON taiwan_futures_quote_snapshot (id);

CREATE INDEX ix_taiwan_futures_quote_snapshot_market ON taiwan_futures_quote_snapshot (market);

CREATE INDEX ix_taiwan_futures_quote_snapshot_product_code ON taiwan_futures_quote_snapshot (product_code);

CREATE INDEX ix_taiwan_futures_quote_snapshot_provider ON taiwan_futures_quote_snapshot (provider);

CREATE INDEX ix_taiwan_futures_quote_snapshot_quote_time ON taiwan_futures_quote_snapshot (quote_time);

CREATE INDEX ix_taiwan_futures_quote_snapshot_session ON taiwan_futures_quote_snapshot (session);

CREATE INDEX ix_taiwan_futures_quote_snapshot_source ON taiwan_futures_quote_snapshot (source);

CREATE INDEX ix_taiwan_futures_quote_snapshot_symbol ON taiwan_futures_quote_snapshot (symbol);

CREATE INDEX ix_taiwan_futures_quote_snapshot_trade_date ON taiwan_futures_quote_snapshot (trade_date);

CREATE TABLE taiwan_futures_term_structure_daily (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    trade_date DATE NOT NULL,
    symbol VARCHAR(20) NOT NULL,
    product_code VARCHAR(20) NOT NULL,
    contract_month VARCHAR(20) NOT NULL,
    expiry_date DATE,
    last_price FLOAT,
    settlement_price FLOAT,
    open_interest BIGINT,
    spot_close FLOAT,
    basis_points FLOAT,
    basis_pct FLOAT,
    annualized_basis_pct FLOAT,
    calculation_status VARCHAR(50) NOT NULL,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_futures_curve_symbol_month_date UNIQUE (provider, trade_date, symbol, contract_month)
);

CREATE INDEX ix_taiwan_futures_term_structure_daily_calculation_status ON taiwan_futures_term_structure_daily (calculation_status);

CREATE INDEX ix_taiwan_futures_term_structure_daily_contract_month ON taiwan_futures_term_structure_daily (contract_month);

CREATE INDEX ix_taiwan_futures_term_structure_daily_expiry_date ON taiwan_futures_term_structure_daily (expiry_date);

CREATE INDEX ix_taiwan_futures_term_structure_daily_fetched_at ON taiwan_futures_term_structure_daily (fetched_at);

CREATE INDEX ix_taiwan_futures_term_structure_daily_id ON taiwan_futures_term_structure_daily (id);

CREATE INDEX ix_taiwan_futures_term_structure_daily_product_code ON taiwan_futures_term_structure_daily (product_code);

CREATE INDEX ix_taiwan_futures_term_structure_daily_provider ON taiwan_futures_term_structure_daily (provider);

CREATE INDEX ix_taiwan_futures_term_structure_daily_source ON taiwan_futures_term_structure_daily (source);

CREATE INDEX ix_taiwan_futures_term_structure_daily_symbol ON taiwan_futures_term_structure_daily (symbol);

CREATE INDEX ix_taiwan_futures_term_structure_daily_trade_date ON taiwan_futures_term_structure_daily (trade_date);

CREATE TABLE taiwan_index_contract_snapshot (
    id SERIAL NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    market VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    capture_slot VARCHAR(5) NOT NULL,
    scheduled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
    session_phase VARCHAR(40),
    capture_status VARCHAR(30) NOT NULL,
    selected_candidate VARCHAR(40),
    selected_value FLOAT,
    selection_reason VARCHAR(160),
    official_close_status VARCHAR(40),
    source VARCHAR(120) NOT NULL,
    payload_json TEXT,
    error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_index_contract_index_date_slot UNIQUE (index_id, trade_date, capture_slot)
);

CREATE INDEX ix_taiwan_index_contract_snapshot_capture_slot ON taiwan_index_contract_snapshot (capture_slot);

CREATE INDEX ix_taiwan_index_contract_snapshot_capture_status ON taiwan_index_contract_snapshot (capture_status);

CREATE INDEX ix_taiwan_index_contract_snapshot_captured_at ON taiwan_index_contract_snapshot (captured_at);

CREATE INDEX ix_taiwan_index_contract_snapshot_id ON taiwan_index_contract_snapshot (id);

CREATE INDEX ix_taiwan_index_contract_snapshot_index_id ON taiwan_index_contract_snapshot (index_id);

CREATE INDEX ix_taiwan_index_contract_snapshot_market ON taiwan_index_contract_snapshot (market);

CREATE INDEX ix_taiwan_index_contract_snapshot_official_close_status ON taiwan_index_contract_snapshot (official_close_status);

CREATE INDEX ix_taiwan_index_contract_snapshot_scheduled_at ON taiwan_index_contract_snapshot (scheduled_at);

CREATE INDEX ix_taiwan_index_contract_snapshot_session_phase ON taiwan_index_contract_snapshot (session_phase);

CREATE INDEX ix_taiwan_index_contract_snapshot_trade_date ON taiwan_index_contract_snapshot (trade_date);

CREATE TABLE taiwan_index_minute_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    market VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    minute_at TIMESTAMP WITH TIME ZONE NOT NULL,
    event_time TIMESTAMP WITH TIME ZONE,
    open_value FLOAT,
    high_value FLOAT,
    low_value FLOAT,
    close_value FLOAT,
    previous_close FLOAT,
    source_interval VARCHAR(20) NOT NULL,
    source_point_count INTEGER NOT NULL,
    synthetic BOOLEAN NOT NULL,
    indicator_eligible BOOLEAN NOT NULL,
    quality_status VARCHAR(30) NOT NULL,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_index_minute_provider_index_time UNIQUE (provider, index_id, minute_at)
);

CREATE INDEX ix_taiwan_index_minute_snapshot_event_time ON taiwan_index_minute_snapshot (event_time);

CREATE INDEX ix_taiwan_index_minute_snapshot_id ON taiwan_index_minute_snapshot (id);

CREATE INDEX ix_taiwan_index_minute_snapshot_index_id ON taiwan_index_minute_snapshot (index_id);

CREATE INDEX ix_taiwan_index_minute_snapshot_indicator_eligible ON taiwan_index_minute_snapshot (indicator_eligible);

CREATE INDEX ix_taiwan_index_minute_snapshot_market ON taiwan_index_minute_snapshot (market);

CREATE INDEX ix_taiwan_index_minute_snapshot_minute_at ON taiwan_index_minute_snapshot (minute_at);

CREATE INDEX ix_taiwan_index_minute_snapshot_provider ON taiwan_index_minute_snapshot (provider);

CREATE INDEX ix_taiwan_index_minute_snapshot_quality_status ON taiwan_index_minute_snapshot (quality_status);

CREATE INDEX ix_taiwan_index_minute_snapshot_source ON taiwan_index_minute_snapshot (source);

CREATE INDEX ix_taiwan_index_minute_snapshot_source_interval ON taiwan_index_minute_snapshot (source_interval);

CREATE INDEX ix_taiwan_index_minute_snapshot_synthetic ON taiwan_index_minute_snapshot (synthetic);

CREATE INDEX ix_taiwan_index_minute_snapshot_trade_date ON taiwan_index_minute_snapshot (trade_date);

CREATE TABLE taiwan_intraday_stock_state (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    event_time TIMESTAMP WITH TIME ZONE NOT NULL,
    snapshot_as_of TIMESTAMP WITH TIME ZONE,
    price_as_of TIMESTAMP WITH TIME ZONE,
    price_semantics VARCHAR(40) NOT NULL,
    price_source VARCHAR(40),
    has_actual_trade BOOLEAN NOT NULL,
    indicative_match_available BOOLEAN NOT NULL,
    indicative_match_price FLOAT,
    indicative_match_volume_lots BIGINT,
    session_phase VARCHAR(30) NOT NULL,
    state_contract_version VARCHAR(80) NOT NULL,
    decision_usable BOOLEAN NOT NULL,
    current_price FLOAT,
    previous_close FLOAT,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    cumulative_volume_lots BIGINT,
    estimated_trade_value BIGINT,
    change_pct FLOAT,
    distance_from_high_pct FLOAT,
    rebound_from_low_pct FLOAT,
    five_minute_return FLOAT,
    fifteen_minute_return FLOAT,
    intraday_range_pct FLOAT,
    vwap_estimate FLOAT,
    vwap_deviation_pct FLOAT,
    order_book_imbalance FLOAT,
    sample_count INTEGER NOT NULL,
    samples_json TEXT,
    freshness_status VARCHAR(30) NOT NULL,
    quality_status VARCHAR(30) NOT NULL,
    trade_value_semantics VARCHAR(120) NOT NULL,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    component_raw_result_ids_json TEXT,
    component_sources_json TEXT,
    component_event_times_json TEXT,
    component_time_skew_seconds INTEGER,
    calculation_version VARCHAR(96),
    lineage_complete BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_intraday_state_provider_market_stock UNIQUE (provider, market, stock_id)
);

CREATE INDEX ix_taiwan_intraday_stock_state_decision_usable ON taiwan_intraday_stock_state (decision_usable);

CREATE INDEX ix_taiwan_intraday_stock_state_event_time ON taiwan_intraday_stock_state (event_time);

CREATE INDEX ix_taiwan_intraday_stock_state_freshness_status ON taiwan_intraday_stock_state (freshness_status);

CREATE INDEX ix_taiwan_intraday_stock_state_has_actual_trade ON taiwan_intraday_stock_state (has_actual_trade);

CREATE INDEX ix_taiwan_intraday_stock_state_id ON taiwan_intraday_stock_state (id);

CREATE INDEX ix_taiwan_intraday_stock_state_market ON taiwan_intraday_stock_state (market);

CREATE INDEX ix_taiwan_intraday_stock_state_price_as_of ON taiwan_intraday_stock_state (price_as_of);

CREATE INDEX ix_taiwan_intraday_stock_state_price_semantics ON taiwan_intraday_stock_state (price_semantics);

CREATE INDEX ix_taiwan_intraday_stock_state_provider ON taiwan_intraday_stock_state (provider);

CREATE INDEX ix_taiwan_intraday_stock_state_quality_status ON taiwan_intraday_stock_state (quality_status);

CREATE INDEX ix_taiwan_intraday_stock_state_session_phase ON taiwan_intraday_stock_state (session_phase);

CREATE INDEX ix_taiwan_intraday_stock_state_snapshot_as_of ON taiwan_intraday_stock_state (snapshot_as_of);

CREATE INDEX ix_taiwan_intraday_stock_state_source ON taiwan_intraday_stock_state (source);

CREATE INDEX ix_taiwan_intraday_stock_state_state_contract_version ON taiwan_intraday_stock_state (state_contract_version);

CREATE INDEX ix_taiwan_intraday_stock_state_stock_id ON taiwan_intraday_stock_state (stock_id);

CREATE INDEX ix_taiwan_intraday_stock_state_trade_date ON taiwan_intraday_stock_state (trade_date);

CREATE TABLE taiwan_market_minute_state (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    minute_at TIMESTAMP WITH TIME ZONE NOT NULL,
    session_status VARCHAR(30) NOT NULL,
    breadth_session_phase VARCHAR(30) NOT NULL,
    breadth_contract_version VARCHAR(80) NOT NULL,
    breadth_decision_usable BOOLEAN NOT NULL,
    breadth_is_provisional BOOLEAN NOT NULL,
    breadth_snapshot_as_of TIMESTAMP WITH TIME ZONE,
    breadth_oldest_price_as_of TIMESTAMP WITH TIME ZONE,
    breadth_newest_price_as_of TIMESTAMP WITH TIME ZONE,
    quote_quality_status VARCHAR(30) NOT NULL,
    breadth_status VARCHAR(30) NOT NULL,
    breadth_scope VARCHAR(40),
    trade_value_quality_status VARCHAR(30) NOT NULL,
    quality_status VARCHAR(30) NOT NULL,
    index_value FLOAT,
    index_change FLOAT,
    index_change_pct FLOAT,
    advance_count INTEGER,
    decline_count INTEGER,
    unchanged_count INTEGER,
    total_count INTEGER,
    limit_up_count INTEGER,
    limit_down_count INTEGER,
    unknown_count INTEGER,
    missing_count INTEGER,
    cumulative_trade_value BIGINT,
    estimated_full_day_trade_value BIGINT,
    trade_value_semantics VARCHAR(120),
    trade_value_confidence VARCHAR(20),
    trade_value_is_estimate BOOLEAN NOT NULL,
    source VARCHAR(120) NOT NULL,
    source_category VARCHAR(40) NOT NULL,
    source_url TEXT,
    official_flag BOOLEAN NOT NULL,
    derived_flag BOOLEAN NOT NULL,
    component_raw_result_ids_json TEXT,
    component_sources_json TEXT,
    component_event_times_json TEXT,
    component_time_skew_seconds INTEGER,
    calculation_version VARCHAR(96),
    lineage_complete BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_market_minute_state_market_index_time UNIQUE (market, index_id, minute_at)
);

CREATE INDEX ix_taiwan_market_minute_state_breadth_contract_version ON taiwan_market_minute_state (breadth_contract_version);

CREATE INDEX ix_taiwan_market_minute_state_breadth_decision_usable ON taiwan_market_minute_state (breadth_decision_usable);

CREATE INDEX ix_taiwan_market_minute_state_breadth_session_phase ON taiwan_market_minute_state (breadth_session_phase);

CREATE INDEX ix_taiwan_market_minute_state_breadth_snapshot_as_of ON taiwan_market_minute_state (breadth_snapshot_as_of);

CREATE INDEX ix_taiwan_market_minute_state_breadth_status ON taiwan_market_minute_state (breadth_status);

CREATE INDEX ix_taiwan_market_minute_state_id ON taiwan_market_minute_state (id);

CREATE INDEX ix_taiwan_market_minute_state_index_id ON taiwan_market_minute_state (index_id);

CREATE INDEX ix_taiwan_market_minute_state_market ON taiwan_market_minute_state (market);

CREATE INDEX ix_taiwan_market_minute_state_minute_at ON taiwan_market_minute_state (minute_at);

CREATE INDEX ix_taiwan_market_minute_state_quality_status ON taiwan_market_minute_state (quality_status);

CREATE INDEX ix_taiwan_market_minute_state_quote_quality_status ON taiwan_market_minute_state (quote_quality_status);

CREATE INDEX ix_taiwan_market_minute_state_session_status ON taiwan_market_minute_state (session_status);

CREATE INDEX ix_taiwan_market_minute_state_source ON taiwan_market_minute_state (source);

CREATE INDEX ix_taiwan_market_minute_state_source_category ON taiwan_market_minute_state (source_category);

CREATE INDEX ix_taiwan_market_minute_state_trade_date ON taiwan_market_minute_state (trade_date);

CREATE INDEX ix_taiwan_market_minute_state_trade_value_quality_status ON taiwan_market_minute_state (trade_value_quality_status);

CREATE TABLE taiwan_option_chain_daily (
    id SERIAL NOT NULL,
    provider VARCHAR(60) NOT NULL,
    trade_date DATE NOT NULL,
    product_code VARCHAR(20) NOT NULL,
    contract_month VARCHAR(20) NOT NULL,
    expiry_date DATE,
    strike_price FLOAT NOT NULL,
    option_type VARCHAR(10) NOT NULL,
    session VARCHAR(20) NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    settlement_price FLOAT,
    volume BIGINT,
    open_interest BIGINT,
    bid_price FLOAT,
    ask_price FLOAT,
    historical_high_price FLOAT,
    historical_low_price FLOAT,
    official_delta FLOAT,
    implied_volatility_pct FLOAT,
    gamma FLOAT,
    vega_per_vol_pct FLOAT,
    theta_per_day FLOAT,
    spot_reference FLOAT,
    pricing_source VARCHAR(40),
    calculation_model VARCHAR(80),
    calculation_status VARCHAR(50) NOT NULL,
    risk_free_rate FLOAT,
    dividend_yield FLOAT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    delta_source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_option_chain_contract_strike_session UNIQUE (provider, trade_date, product_code, contract_month, strike_price, option_type, session)
);

CREATE INDEX ix_taiwan_option_chain_daily_calculation_status ON taiwan_option_chain_daily (calculation_status);

CREATE INDEX ix_taiwan_option_chain_daily_contract_month ON taiwan_option_chain_daily (contract_month);

CREATE INDEX ix_taiwan_option_chain_daily_expiry_date ON taiwan_option_chain_daily (expiry_date);

CREATE INDEX ix_taiwan_option_chain_daily_fetched_at ON taiwan_option_chain_daily (fetched_at);

CREATE INDEX ix_taiwan_option_chain_daily_id ON taiwan_option_chain_daily (id);

CREATE INDEX ix_taiwan_option_chain_daily_option_type ON taiwan_option_chain_daily (option_type);

CREATE INDEX ix_taiwan_option_chain_daily_product_code ON taiwan_option_chain_daily (product_code);

CREATE INDEX ix_taiwan_option_chain_daily_provider ON taiwan_option_chain_daily (provider);

CREATE INDEX ix_taiwan_option_chain_daily_session ON taiwan_option_chain_daily (session);

CREATE INDEX ix_taiwan_option_chain_daily_source ON taiwan_option_chain_daily (source);

CREATE INDEX ix_taiwan_option_chain_daily_strike_price ON taiwan_option_chain_daily (strike_price);

CREATE INDEX ix_taiwan_option_chain_daily_trade_date ON taiwan_option_chain_daily (trade_date);

CREATE INDEX ix_tw_option_chain_date_contract_strike ON taiwan_option_chain_daily (trade_date, product_code, contract_month, strike_price);

CREATE TABLE taiwan_price_map_snapshot (
    stock_id VARCHAR(20) NOT NULL,
    timeframe VARCHAR(16) NOT NULL,
    claim_token VARCHAR(64) NOT NULL,
    input_revision BIGINT NOT NULL,
    parameter_revision VARCHAR(64) NOT NULL,
    corporate_revision VARCHAR(64) NOT NULL,
    methodology_version VARCHAR(32) NOT NULL,
    status VARCHAR(24) NOT NULL,
    basis_date DATE NOT NULL,
    claimed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    published_at TIMESTAMP WITH TIME ZONE,
    retry_after TIMESTAMP WITH TIME ZONE,
    attempts INTEGER NOT NULL,
    error_code VARCHAR(120),
    payload_json TEXT,
    PRIMARY KEY (stock_id, timeframe)
);

CREATE TABLE taiwan_quote_contract_snapshot (
    id SERIAL NOT NULL,
    provider VARCHAR(60),
    market VARCHAR(20),
    stock_id VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    capture_slot VARCHAR(5) NOT NULL,
    scheduled_at TIMESTAMP WITH TIME ZONE NOT NULL,
    captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
    quote_time TIMESTAMP WITH TIME ZONE,
    session_phase VARCHAR(40),
    capture_status VARCHAR(30) NOT NULL,
    refresh_outcome VARCHAR(30),
    freshness_status VARCHAR(30),
    source VARCHAR(120) NOT NULL,
    payload_json TEXT,
    error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_quote_contract_stock_date_slot UNIQUE (stock_id, trade_date, capture_slot)
);

CREATE INDEX ix_taiwan_quote_contract_snapshot_capture_slot ON taiwan_quote_contract_snapshot (capture_slot);

CREATE INDEX ix_taiwan_quote_contract_snapshot_capture_status ON taiwan_quote_contract_snapshot (capture_status);

CREATE INDEX ix_taiwan_quote_contract_snapshot_captured_at ON taiwan_quote_contract_snapshot (captured_at);

CREATE INDEX ix_taiwan_quote_contract_snapshot_freshness_status ON taiwan_quote_contract_snapshot (freshness_status);

CREATE INDEX ix_taiwan_quote_contract_snapshot_id ON taiwan_quote_contract_snapshot (id);

CREATE INDEX ix_taiwan_quote_contract_snapshot_market ON taiwan_quote_contract_snapshot (market);

CREATE INDEX ix_taiwan_quote_contract_snapshot_provider ON taiwan_quote_contract_snapshot (provider);

CREATE INDEX ix_taiwan_quote_contract_snapshot_quote_time ON taiwan_quote_contract_snapshot (quote_time);

CREATE INDEX ix_taiwan_quote_contract_snapshot_scheduled_at ON taiwan_quote_contract_snapshot (scheduled_at);

CREATE INDEX ix_taiwan_quote_contract_snapshot_session_phase ON taiwan_quote_contract_snapshot (session_phase);

CREATE INDEX ix_taiwan_quote_contract_snapshot_stock_id ON taiwan_quote_contract_snapshot (stock_id);

CREATE INDEX ix_taiwan_quote_contract_snapshot_trade_date ON taiwan_quote_contract_snapshot (trade_date);

CREATE TABLE taiwan_technical_input_revision (
    stock_id VARCHAR(20) NOT NULL,
    generation BIGINT NOT NULL,
    intraday_generation BIGINT DEFAULT '0' NOT NULL,
    PRIMARY KEY (stock_id)
);

CREATE TABLE tw_fixed_research_session (
    basis DATE NOT NULL,
    policy_json TEXT NOT NULL,
    policy_revision VARCHAR(64) NOT NULL,
    roster_revision VARCHAR(64) NOT NULL,
    enabled_json TEXT NOT NULL,
    PRIMARY KEY (basis)
);

CREATE TABLE tw_intraday_repair_item (
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    status VARCHAR(24) NOT NULL,
    acquisition_lane VARCHAR(16) DEFAULT 'repair' NOT NULL,
    scanned_at TIMESTAMP WITH TIME ZONE,
    normal_attempted_at TIMESTAMP WITH TIME ZONE,
    attempt_count INTEGER NOT NULL,
    last_job_id INTEGER,
    last_reason VARCHAR(160),
    coverage_json TEXT NOT NULL,
    next_check_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (trade_date, stock_id),
    CONSTRAINT ck_tw_intraday_repair_status CHECK (status IN ('pending','active','complete','unfillable','not_applicable'))
);

CREATE INDEX ix_tw_intraday_repair_due ON tw_intraday_repair_item (trade_date, status, next_check_at);

CREATE TABLE tw_intraday_scheduler_state (
    key VARCHAR(160) NOT NULL,
    state_json TEXT NOT NULL,
    revision INTEGER NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (key)
);

CREATE TABLE us_company_profile (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    company_name VARCHAR(240),
    description TEXT,
    exchange VARCHAR(80),
    sector VARCHAR(120),
    industry VARCHAR(160),
    country VARCHAR(80),
    currency VARCHAR(10),
    market_cap BIGINT,
    ebitda BIGINT,
    pe_ratio FLOAT,
    peg_ratio FLOAT,
    beta FLOAT,
    dividend_yield FLOAT,
    eps FLOAT,
    revenue_ttm BIGINT,
    profit_margin FLOAT,
    fiscal_year_end VARCHAR(40),
    latest_quarter DATE,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_company_profile_provider_symbol UNIQUE (provider, symbol)
);

CREATE INDEX ix_us_company_profile_country ON us_company_profile (country);

CREATE INDEX ix_us_company_profile_currency ON us_company_profile (currency);

CREATE INDEX ix_us_company_profile_exchange ON us_company_profile (exchange);

CREATE INDEX ix_us_company_profile_id ON us_company_profile (id);

CREATE INDEX ix_us_company_profile_industry ON us_company_profile (industry);

CREATE INDEX ix_us_company_profile_latest_quarter ON us_company_profile (latest_quarter);

CREATE INDEX ix_us_company_profile_provider ON us_company_profile (provider);

CREATE INDEX ix_us_company_profile_raw_payload_hash ON us_company_profile (raw_payload_hash);

CREATE INDEX ix_us_company_profile_sector ON us_company_profile (sector);

CREATE INDEX ix_us_company_profile_symbol ON us_company_profile (symbol);

CREATE TABLE us_corporate_action (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    action_type VARCHAR(40) NOT NULL,
    event_date DATE NOT NULL,
    declaration_date DATE,
    record_date DATE,
    payment_date DATE,
    amount FLOAT,
    split_from FLOAT,
    split_to FLOAT,
    split_ratio FLOAT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_corporate_action_provider_symbol_type_date UNIQUE (provider, symbol, action_type, event_date)
);

CREATE INDEX ix_us_corporate_action_action_type ON us_corporate_action (action_type);

CREATE INDEX ix_us_corporate_action_declaration_date ON us_corporate_action (declaration_date);

CREATE INDEX ix_us_corporate_action_event_date ON us_corporate_action (event_date);

CREATE INDEX ix_us_corporate_action_id ON us_corporate_action (id);

CREATE INDEX ix_us_corporate_action_payment_date ON us_corporate_action (payment_date);

CREATE INDEX ix_us_corporate_action_provider ON us_corporate_action (provider);

CREATE INDEX ix_us_corporate_action_raw_payload_hash ON us_corporate_action (raw_payload_hash);

CREATE INDEX ix_us_corporate_action_record_date ON us_corporate_action (record_date);

CREATE INDEX ix_us_corporate_action_symbol ON us_corporate_action (symbol);

CREATE TABLE us_corporate_event (
    id SERIAL NOT NULL,
    event_uid VARCHAR(180) NOT NULL,
    provider VARCHAR(40) NOT NULL,
    source_event_id VARCHAR(160),
    symbol VARCHAR(32) NOT NULL,
    company_name VARCHAR(240),
    event_type VARCHAR(40) NOT NULL,
    event_subtype VARCHAR(80),
    title VARCHAR(320) NOT NULL,
    description TEXT,
    event_status VARCHAR(40) NOT NULL,
    verification_status VARCHAR(40) NOT NULL,
    event_date DATE NOT NULL,
    event_time TIME WITHOUT TIME ZONE,
    timezone_name VARCHAR(80) NOT NULL,
    market_session VARCHAR(30) NOT NULL,
    is_all_day BOOLEAN NOT NULL,
    fiscal_year INTEGER,
    fiscal_quarter VARCHAR(20),
    fiscal_period_end DATE,
    estimated_eps FLOAT,
    currency VARCHAR(10),
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_corporate_event_uid UNIQUE (event_uid)
);

CREATE INDEX ix_us_corporate_event_currency ON us_corporate_event (currency);

CREATE INDEX ix_us_corporate_event_event_date ON us_corporate_event (event_date);

CREATE INDEX ix_us_corporate_event_event_status ON us_corporate_event (event_status);

CREATE INDEX ix_us_corporate_event_event_subtype ON us_corporate_event (event_subtype);

CREATE INDEX ix_us_corporate_event_event_type ON us_corporate_event (event_type);

CREATE UNIQUE INDEX ix_us_corporate_event_event_uid ON us_corporate_event (event_uid);

CREATE INDEX ix_us_corporate_event_fetched_at ON us_corporate_event (fetched_at);

CREATE INDEX ix_us_corporate_event_fiscal_period_end ON us_corporate_event (fiscal_period_end);

CREATE INDEX ix_us_corporate_event_fiscal_quarter ON us_corporate_event (fiscal_quarter);

CREATE INDEX ix_us_corporate_event_fiscal_year ON us_corporate_event (fiscal_year);

CREATE INDEX ix_us_corporate_event_id ON us_corporate_event (id);

CREATE INDEX ix_us_corporate_event_is_active ON us_corporate_event (is_active);

CREATE INDEX ix_us_corporate_event_is_all_day ON us_corporate_event (is_all_day);

CREATE INDEX ix_us_corporate_event_market_session ON us_corporate_event (market_session);

CREATE INDEX ix_us_corporate_event_provider ON us_corporate_event (provider);

CREATE INDEX ix_us_corporate_event_raw_payload_hash ON us_corporate_event (raw_payload_hash);

CREATE INDEX ix_us_corporate_event_source_event_id ON us_corporate_event (source_event_id);

CREATE INDEX ix_us_corporate_event_symbol ON us_corporate_event (symbol);

CREATE INDEX ix_us_corporate_event_verification_status ON us_corporate_event (verification_status);

CREATE TABLE us_fixed_research_session (
    basis DATE NOT NULL,
    policy_json TEXT NOT NULL,
    policy_revision VARCHAR(64) NOT NULL,
    roster_revision VARCHAR(64) NOT NULL,
    enabled_json TEXT NOT NULL,
    PRIMARY KEY (basis)
);

CREATE TABLE us_sec_company_fact (
    id SERIAL NOT NULL,
    fact_key VARCHAR(128) NOT NULL,
    cik VARCHAR(20) NOT NULL,
    symbol VARCHAR(32),
    entity_name VARCHAR(240),
    taxonomy VARCHAR(40) NOT NULL,
    tag VARCHAR(160) NOT NULL,
    label VARCHAR(240),
    description TEXT,
    unit VARCHAR(80) NOT NULL,
    fiscal_year INTEGER,
    fiscal_period VARCHAR(20),
    form VARCHAR(20),
    filed_date DATE,
    period_start_date DATE,
    period_end_date DATE,
    accession_number VARCHAR(40),
    frame VARCHAR(80),
    value_numeric FLOAT,
    value_text TEXT,
    source_url TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_company_fact_key UNIQUE (fact_key)
);

CREATE INDEX ix_us_sec_company_fact_accession_number ON us_sec_company_fact (accession_number);

CREATE INDEX ix_us_sec_company_fact_cik ON us_sec_company_fact (cik);

CREATE UNIQUE INDEX ix_us_sec_company_fact_fact_key ON us_sec_company_fact (fact_key);

CREATE INDEX ix_us_sec_company_fact_filed_date ON us_sec_company_fact (filed_date);

CREATE INDEX ix_us_sec_company_fact_fiscal_period ON us_sec_company_fact (fiscal_period);

CREATE INDEX ix_us_sec_company_fact_fiscal_year ON us_sec_company_fact (fiscal_year);

CREATE INDEX ix_us_sec_company_fact_form ON us_sec_company_fact (form);

CREATE INDEX ix_us_sec_company_fact_frame ON us_sec_company_fact (frame);

CREATE INDEX ix_us_sec_company_fact_id ON us_sec_company_fact (id);

CREATE INDEX ix_us_sec_company_fact_period_end_date ON us_sec_company_fact (period_end_date);

CREATE INDEX ix_us_sec_company_fact_period_start_date ON us_sec_company_fact (period_start_date);

CREATE INDEX ix_us_sec_company_fact_symbol ON us_sec_company_fact (symbol);

CREATE INDEX ix_us_sec_company_fact_tag ON us_sec_company_fact (tag);

CREATE INDEX ix_us_sec_company_fact_taxonomy ON us_sec_company_fact (taxonomy);

CREATE INDEX ix_us_sec_company_fact_unit ON us_sec_company_fact (unit);

CREATE TABLE us_sec_dataset_release (
    id SERIAL NOT NULL,
    dataset_code VARCHAR(60) NOT NULL,
    period_key VARCHAR(40) NOT NULL,
    source_url TEXT NOT NULL,
    source_sha256 VARCHAR(64) NOT NULL,
    source_size_bytes BIGINT,
    published_at TIMESTAMP WITH TIME ZONE,
    checked_at TIMESTAMP WITH TIME ZONE,
    downloaded_at TIMESTAMP WITH TIME ZONE,
    schema_version VARCHAR(80),
    parser_version VARCHAR(80),
    status VARCHAR(30) NOT NULL,
    source_row_counts_json TEXT,
    persisted_row_counts_json TEXT,
    quarantined_row_counts_json TEXT,
    error_summary TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_dataset_release_identity UNIQUE (dataset_code, period_key, source_sha256)
);

CREATE INDEX ix_us_sec_dataset_release_checked_at ON us_sec_dataset_release (checked_at);

CREATE INDEX ix_us_sec_dataset_release_dataset_code ON us_sec_dataset_release (dataset_code);

CREATE INDEX ix_us_sec_dataset_release_id ON us_sec_dataset_release (id);

CREATE INDEX ix_us_sec_dataset_release_period_key ON us_sec_dataset_release (period_key);

CREATE INDEX ix_us_sec_dataset_release_published_at ON us_sec_dataset_release (published_at);

CREATE INDEX ix_us_sec_dataset_release_source_sha256 ON us_sec_dataset_release (source_sha256);

CREATE INDEX ix_us_sec_dataset_release_status ON us_sec_dataset_release (status);

CREATE TABLE us_sec_ownership_sync_state (
    id SERIAL NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    issuer_cik VARCHAR(20) NOT NULL,
    status VARCHAR(30) NOT NULL,
    latest_accession_number VARCHAR(40),
    latest_filing_date DATE,
    last_checked_at TIMESTAMP WITH TIME ZONE,
    last_success_at TIMESTAMP WITH TIME ZONE,
    fetched_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL,
    warning_json TEXT,
    source_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ownership_sync_state_symbol UNIQUE (symbol)
);

CREATE INDEX ix_us_sec_ownership_sync_state_id ON us_sec_ownership_sync_state (id);

CREATE INDEX ix_us_sec_ownership_sync_state_issuer_cik ON us_sec_ownership_sync_state (issuer_cik);

CREATE INDEX ix_us_sec_ownership_sync_state_last_checked_at ON us_sec_ownership_sync_state (last_checked_at);

CREATE INDEX ix_us_sec_ownership_sync_state_latest_accession_number ON us_sec_ownership_sync_state (latest_accession_number);

CREATE INDEX ix_us_sec_ownership_sync_state_latest_filing_date ON us_sec_ownership_sync_state (latest_filing_date);

CREATE INDEX ix_us_sec_ownership_sync_state_status ON us_sec_ownership_sync_state (status);

CREATE UNIQUE INDEX ix_us_sec_ownership_sync_state_symbol ON us_sec_ownership_sync_state (symbol);

CREATE TABLE us_sec_reporting_owner (
    id SERIAL NOT NULL,
    cik VARCHAR(20) NOT NULL,
    name VARCHAR(240) NOT NULL,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_reporting_owner_cik UNIQUE (cik)
);

CREATE UNIQUE INDEX ix_us_sec_reporting_owner_cik ON us_sec_reporting_owner (cik);

CREATE INDEX ix_us_sec_reporting_owner_id ON us_sec_reporting_owner (id);

CREATE INDEX ix_us_sec_reporting_owner_last_seen_at ON us_sec_reporting_owner (last_seen_at);

CREATE INDEX ix_us_sec_reporting_owner_name ON us_sec_reporting_owner (name);

CREATE TABLE us_security_identifier_map (
    id SERIAL NOT NULL,
    identifier_type VARCHAR(20) NOT NULL,
    identifier_value VARCHAR(80) NOT NULL,
    mapping_version VARCHAR(80) NOT NULL,
    figi VARCHAR(20),
    composite_figi VARCHAR(20),
    share_class_figi VARCHAR(20),
    symbol VARCHAR(32),
    issuer_cik VARCHAR(20),
    exchange_code VARCHAR(20),
    market_sector VARCHAR(40),
    security_type VARCHAR(80),
    security_type2 VARCHAR(80),
    mapping_source VARCHAR(40) NOT NULL,
    status VARCHAR(30) NOT NULL,
    confidence VARCHAR(20) NOT NULL,
    manual_override BOOLEAN NOT NULL,
    evidence_json TEXT,
    checked_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_security_identifier_map_version UNIQUE (identifier_type, identifier_value, mapping_version)
);

CREATE INDEX ix_us_security_identifier_map_checked_at ON us_security_identifier_map (checked_at);

CREATE INDEX ix_us_security_identifier_map_composite_figi ON us_security_identifier_map (composite_figi);

CREATE INDEX ix_us_security_identifier_map_confidence ON us_security_identifier_map (confidence);

CREATE INDEX ix_us_security_identifier_map_figi ON us_security_identifier_map (figi);

CREATE INDEX ix_us_security_identifier_map_id ON us_security_identifier_map (id);

CREATE INDEX ix_us_security_identifier_map_identifier_type ON us_security_identifier_map (identifier_type);

CREATE INDEX ix_us_security_identifier_map_identifier_value ON us_security_identifier_map (identifier_value);

CREATE INDEX ix_us_security_identifier_map_issuer_cik ON us_security_identifier_map (issuer_cik);

CREATE INDEX ix_us_security_identifier_map_manual_override ON us_security_identifier_map (manual_override);

CREATE INDEX ix_us_security_identifier_map_mapping_source ON us_security_identifier_map (mapping_source);

CREATE INDEX ix_us_security_identifier_map_mapping_version ON us_security_identifier_map (mapping_version);

CREATE INDEX ix_us_security_identifier_map_share_class_figi ON us_security_identifier_map (share_class_figi);

CREATE INDEX ix_us_security_identifier_map_status ON us_security_identifier_map (status);

CREATE INDEX ix_us_security_identifier_map_symbol ON us_security_identifier_map (symbol);

CREATE TABLE us_short_volume_daily (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    market_center VARCHAR(40) NOT NULL,
    short_volume NUMERIC(24, 6),
    short_exempt_volume NUMERIC(24, 6),
    total_volume NUMERIC(24, 6),
    short_ratio FLOAT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_short_volume_provider_symbol_date_market UNIQUE (provider, symbol, trade_date, market_center)
);

CREATE INDEX ix_us_short_volume_daily_id ON us_short_volume_daily (id);

CREATE INDEX ix_us_short_volume_daily_market_center ON us_short_volume_daily (market_center);

CREATE INDEX ix_us_short_volume_daily_provider ON us_short_volume_daily (provider);

CREATE INDEX ix_us_short_volume_daily_raw_payload_hash ON us_short_volume_daily (raw_payload_hash);

CREATE INDEX ix_us_short_volume_daily_symbol ON us_short_volume_daily (symbol);

CREATE INDEX ix_us_short_volume_daily_trade_date ON us_short_volume_daily (trade_date);

CREATE TABLE us_stock_master (
    id SERIAL NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    security_name VARCHAR(240),
    exchange VARCHAR(40),
    asset_type VARCHAR(40) NOT NULL,
    listing_source VARCHAR(40) NOT NULL,
    market_category VARCHAR(40),
    financial_status VARCHAR(40),
    cqs_symbol VARCHAR(32),
    nasdaq_symbol VARCHAR(32),
    cik VARCHAR(20),
    sec_company_name VARCHAR(240),
    is_etf BOOLEAN,
    is_test_issue BOOLEAN NOT NULL,
    round_lot_size INTEGER,
    is_active BOOLEAN NOT NULL,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_stock_master_symbol UNIQUE (symbol)
);

CREATE INDEX ix_us_stock_master_asset_type ON us_stock_master (asset_type);

CREATE INDEX ix_us_stock_master_cik ON us_stock_master (cik);

CREATE INDEX ix_us_stock_master_cqs_symbol ON us_stock_master (cqs_symbol);

CREATE INDEX ix_us_stock_master_exchange ON us_stock_master (exchange);

CREATE INDEX ix_us_stock_master_id ON us_stock_master (id);

CREATE INDEX ix_us_stock_master_is_active ON us_stock_master (is_active);

CREATE INDEX ix_us_stock_master_is_etf ON us_stock_master (is_etf);

CREATE INDEX ix_us_stock_master_is_test_issue ON us_stock_master (is_test_issue);

CREATE INDEX ix_us_stock_master_listing_source ON us_stock_master (listing_source);

CREATE INDEX ix_us_stock_master_nasdaq_symbol ON us_stock_master (nasdaq_symbol);

CREATE UNIQUE INDEX ix_us_stock_master_symbol ON us_stock_master (symbol);

CREATE TABLE us_watchlist_group (
    id SERIAL NOT NULL,
    parent_id INTEGER,
    group_name VARCHAR(120) NOT NULL,
    description TEXT,
    sort_order INTEGER NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(parent_id) REFERENCES us_watchlist_group (id)
);

CREATE INDEX ix_us_watchlist_group_group_name ON us_watchlist_group (group_name);

CREATE INDEX ix_us_watchlist_group_id ON us_watchlist_group (id);

CREATE INDEX ix_us_watchlist_group_is_active ON us_watchlist_group (is_active);

CREATE INDEX ix_us_watchlist_group_parent_id ON us_watchlist_group (parent_id);

CREATE INDEX ix_us_watchlist_group_sort_order ON us_watchlist_group (sort_order);

CREATE TABLE watchlist_group (
    id SERIAL NOT NULL,
    parent_id INTEGER,
    group_name VARCHAR(120) NOT NULL,
    description TEXT,
    sort_order INTEGER NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(parent_id) REFERENCES watchlist_group (id)
);

CREATE INDEX ix_watchlist_group_group_name ON watchlist_group (group_name);

CREATE INDEX ix_watchlist_group_id ON watchlist_group (id);

CREATE INDEX ix_watchlist_group_is_active ON watchlist_group (is_active);

CREATE INDEX ix_watchlist_group_parent_id ON watchlist_group (parent_id);

CREATE INDEX ix_watchlist_group_sort_order ON watchlist_group (sort_order);

CREATE TABLE ai_report (
    id SERIAL NOT NULL,
    report_type VARCHAR(80) NOT NULL,
    scope_type VARCHAR(50) NOT NULL,
    scope_id VARCHAR(120),
    strategy_profile VARCHAR(80) NOT NULL,
    title VARCHAR(240),
    as_of VARCHAR(120),
    status VARCHAR(30) NOT NULL,
    model_name VARCHAR(120),
    job_run_id INTEGER,
    summary_json TEXT,
    prompt_json TEXT,
    payload_json TEXT,
    missing_json TEXT,
    warnings_json TEXT,
    source_refs_json TEXT,
    memory_refs_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(job_run_id) REFERENCES job_run (id)
);

CREATE INDEX ix_ai_report_as_of ON ai_report (as_of);

CREATE INDEX ix_ai_report_id ON ai_report (id);

CREATE INDEX ix_ai_report_job_run_id ON ai_report (job_run_id);

CREATE INDEX ix_ai_report_report_type ON ai_report (report_type);

CREATE INDEX ix_ai_report_scope_id ON ai_report (scope_id);

CREATE INDEX ix_ai_report_scope_type ON ai_report (scope_type);

CREATE INDEX ix_ai_report_status ON ai_report (status);

CREATE INDEX ix_ai_report_strategy_profile ON ai_report (strategy_profile);

CREATE TABLE broker_branch_behavior_feature_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    branch_identity_key VARCHAR(96) NOT NULL,
    branch_code VARCHAR(20) NOT NULL,
    scope_type VARCHAR(20) NOT NULL,
    scope_id VARCHAR(64) NOT NULL,
    as_of_trade_date DATE NOT NULL,
    lookback_sessions INTEGER NOT NULL,
    methodology_version VARCHAR(80) NOT NULL,
    observation_count INTEGER NOT NULL,
    eligible_initial_count INTEGER NOT NULL,
    reobserved_count INTEGER NOT NULL,
    opposite_observed_count INTEGER NOT NULL,
    same_direction_observed_count INTEGER NOT NULL,
    censored_count INTEGER NOT NULL,
    session_count INTEGER NOT NULL,
    stock_count INTEGER NOT NULL,
    gross_visible_lots BIGINT NOT NULL,
    net_visible_lots BIGINT NOT NULL,
    reappearance_rate FLOAT,
    reappearance_interval_low FLOAT,
    reappearance_interval_high FLOAT,
    reverse_given_reappearance_rate FLOAT,
    reverse_interval_low FLOAT,
    reverse_interval_high FLOAT,
    same_direction_given_reappearance_rate FLOAT,
    same_direction_interval_low FLOAT,
    same_direction_interval_high FLOAT,
    censored_rate FLOAT,
    censored_interval_low FLOAT,
    censored_interval_high FLOAT,
    gross_netting_ratio FLOAT,
    observed_sequence_persistence FLOAT,
    max_stock_observation_share FLOAT,
    candidate_session_count INTEGER NOT NULL,
    high_coverage_session_count INTEGER NOT NULL,
    universe_count INTEGER NOT NULL,
    min_session_coverage_ratio FLOAT,
    coverage_status VARCHAR(40) NOT NULL,
    history_status VARCHAR(40) NOT NULL,
    calibration_status VARCHAR(40) NOT NULL,
    decision_usable BOOLEAN NOT NULL,
    source_as_of DATE,
    price_source_as_of DATE,
    derived_as_of DATE NOT NULL,
    computed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    input_fingerprint VARCHAR(64) NOT NULL,
    warnings_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_broker_branch_behavior_feature_identity UNIQUE (source_id, branch_identity_key, scope_type, scope_id, as_of_trade_date, lookback_sessions, methodology_version),
    CONSTRAINT ck_broker_branch_behavior_counts_non_negative CHECK (observation_count >= 0 AND eligible_initial_count >= 0 AND reobserved_count >= 0 AND opposite_observed_count >= 0 AND same_direction_observed_count >= 0 AND censored_count >= 0 AND session_count >= 0 AND stock_count >= 0),
    CONSTRAINT ck_broker_branch_behavior_eligible_partition CHECK (reobserved_count + censored_count = eligible_initial_count),
    CONSTRAINT ck_broker_branch_behavior_reobserved_partition CHECK (opposite_observed_count + same_direction_observed_count = reobserved_count),
    FOREIGN KEY(source_id) REFERENCES source_registry (id)
);

CREATE INDEX ix_broker_branch_behavior_feature_latest ON broker_branch_behavior_feature_snapshot (source_id, as_of_trade_date, history_status);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_as_of_trade_date ON broker_branch_behavior_feature_snapshot (as_of_trade_date);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_branch_identity_key ON broker_branch_behavior_feature_snapshot (branch_identity_key);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_derived_as_of ON broker_branch_behavior_feature_snapshot (derived_as_of);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_history_status ON broker_branch_behavior_feature_snapshot (history_status);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_id ON broker_branch_behavior_feature_snapshot (id);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_methodology_version ON broker_branch_behavior_feature_snapshot (methodology_version);

CREATE INDEX ix_broker_branch_behavior_feature_snapshot_source_id ON broker_branch_behavior_feature_snapshot (source_id);

CREATE TABLE cross_market_relation_evidence (
    id SERIAL NOT NULL,
    relation_id INTEGER NOT NULL,
    source_type VARCHAR(40) NOT NULL,
    source_grade VARCHAR(2) NOT NULL,
    source_label VARCHAR(240) NOT NULL,
    source_url TEXT NOT NULL,
    statement TEXT NOT NULL,
    published_at TIMESTAMP WITH TIME ZONE,
    verified_at TIMESTAMP WITH TIME ZONE NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    is_primary BOOLEAN NOT NULL,
    review_status VARCHAR(20) NOT NULL,
    supersedes_evidence_id INTEGER,
    created_by VARCHAR(160) NOT NULL,
    reviewed_by VARCHAR(160),
    reviewed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_cross_market_relation_evidence_content UNIQUE (relation_id, content_hash),
    CONSTRAINT ck_cross_market_relation_evidence_source_grade CHECK (source_grade IN ('A', 'B', 'C', 'D')),
    CONSTRAINT ck_cross_market_relation_evidence_review_status CHECK (review_status IN ('candidate', 'approved', 'rejected', 'revoked')),
    FOREIGN KEY(relation_id) REFERENCES cross_market_relation (id),
    FOREIGN KEY(supersedes_evidence_id) REFERENCES cross_market_relation_evidence (id)
);

CREATE INDEX ix_cross_market_relation_evidence_content_hash ON cross_market_relation_evidence (content_hash);

CREATE INDEX ix_cross_market_relation_evidence_id ON cross_market_relation_evidence (id);

CREATE INDEX ix_cross_market_relation_evidence_is_primary ON cross_market_relation_evidence (is_primary);

CREATE INDEX ix_cross_market_relation_evidence_primary ON cross_market_relation_evidence (relation_id, is_primary, review_status);

CREATE INDEX ix_cross_market_relation_evidence_relation_id ON cross_market_relation_evidence (relation_id);

CREATE INDEX ix_cross_market_relation_evidence_review_status ON cross_market_relation_evidence (review_status);

CREATE INDEX ix_cross_market_relation_evidence_source_grade ON cross_market_relation_evidence (source_grade);

CREATE INDEX ix_cross_market_relation_evidence_source_type ON cross_market_relation_evidence (source_type);

CREATE INDEX ix_cross_market_relation_evidence_supersedes_evidence_id ON cross_market_relation_evidence (supersedes_evidence_id);

CREATE INDEX ix_cross_market_relation_evidence_verified_at ON cross_market_relation_evidence (verified_at);

CREATE TABLE dispatch_delivery (
    id SERIAL NOT NULL,
    job_run_id INTEGER,
    recipient_group_id INTEGER,
    template_key VARCHAR(80) NOT NULL,
    scope_type VARCHAR(50) NOT NULL,
    scope_id VARCHAR(120),
    subject VARCHAR(240) NOT NULL,
    status VARCHAR(30) NOT NULL,
    recipient_count INTEGER NOT NULL,
    recipients_json TEXT,
    body_text TEXT,
    body_html TEXT,
    preview_json TEXT,
    request_json TEXT,
    result_json TEXT,
    error_message TEXT,
    message_id VARCHAR(240),
    sent_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(job_run_id) REFERENCES job_run (id),
    FOREIGN KEY(recipient_group_id) REFERENCES dispatch_recipient_group (id)
);

CREATE INDEX ix_dispatch_delivery_id ON dispatch_delivery (id);

CREATE INDEX ix_dispatch_delivery_job_run_id ON dispatch_delivery (job_run_id);

CREATE UNIQUE INDEX ix_dispatch_delivery_message_id ON dispatch_delivery (message_id);

CREATE INDEX ix_dispatch_delivery_recipient_group_id ON dispatch_delivery (recipient_group_id);

CREATE INDEX ix_dispatch_delivery_scope_id ON dispatch_delivery (scope_id);

CREATE INDEX ix_dispatch_delivery_scope_type ON dispatch_delivery (scope_type);

CREATE INDEX ix_dispatch_delivery_status ON dispatch_delivery (status);

CREATE INDEX ix_dispatch_delivery_template_key ON dispatch_delivery (template_key);

CREATE TABLE fetch_log (
    id SERIAL NOT NULL,
    source_id INTEGER,
    job_name VARCHAR(120) NOT NULL,
    status VARCHAR(50) NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    ended_at TIMESTAMP WITH TIME ZONE,
    duration_ms INTEGER,
    message TEXT,
    error_message TEXT,
    PRIMARY KEY (id),
    FOREIGN KEY(source_id) REFERENCES source_registry (id)
);

CREATE INDEX ix_fetch_log_id ON fetch_log (id);

CREATE INDEX ix_fetch_log_job_name ON fetch_log (job_name);

CREATE INDEX ix_fetch_log_source_id ON fetch_log (source_id);

CREATE INDEX ix_fetch_log_status ON fetch_log (status);

CREATE TABLE jp_watchlist_item (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    note TEXT,
    priority INTEGER NOT NULL,
    tags TEXT,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_watchlist_item_group_symbol UNIQUE (group_id, symbol),
    FOREIGN KEY(group_id) REFERENCES jp_watchlist_group (id)
);

CREATE INDEX ix_jp_watchlist_item_enabled ON jp_watchlist_item (enabled);

CREATE INDEX ix_jp_watchlist_item_group_id ON jp_watchlist_item (group_id);

CREATE INDEX ix_jp_watchlist_item_id ON jp_watchlist_item (id);

CREATE INDEX ix_jp_watchlist_item_priority ON jp_watchlist_item (priority);

CREATE INDEX ix_jp_watchlist_item_symbol ON jp_watchlist_item (symbol);

CREATE TABLE kr_watchlist_item (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    note TEXT,
    priority INTEGER NOT NULL,
    tags TEXT,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_watchlist_item_group_symbol UNIQUE (group_id, symbol),
    FOREIGN KEY(group_id) REFERENCES kr_watchlist_group (id)
);

CREATE INDEX ix_kr_watchlist_item_enabled ON kr_watchlist_item (enabled);

CREATE INDEX ix_kr_watchlist_item_group_id ON kr_watchlist_item (group_id);

CREATE INDEX ix_kr_watchlist_item_id ON kr_watchlist_item (id);

CREATE INDEX ix_kr_watchlist_item_priority ON kr_watchlist_item (priority);

CREATE INDEX ix_kr_watchlist_item_symbol ON kr_watchlist_item (symbol);

CREATE TABLE market_dataset_coverage_checkpoint (
    id SERIAL NOT NULL,
    checkpoint_version VARCHAR(64) NOT NULL,
    dataset_id VARCHAR(128) NOT NULL,
    market VARCHAR(16) NOT NULL,
    scope_kind VARCHAR(64) NOT NULL,
    scope_key VARCHAR(128) NOT NULL,
    expected_trade_date DATE NOT NULL,
    latest_data_date DATE,
    universe_source VARCHAR(128) NOT NULL,
    universe_hash VARCHAR(64) NOT NULL,
    universe_count INTEGER NOT NULL,
    current_count INTEGER NOT NULL,
    partial_count INTEGER NOT NULL,
    stale_count INTEGER NOT NULL,
    missing_count INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    repair_status VARCHAR(32) NOT NULL,
    repair_provider VARCHAR(80),
    cursor_symbol VARCHAR(64),
    attempted_count INTEGER NOT NULL,
    succeeded_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL,
    consecutive_error_count INTEGER NOT NULL,
    last_job_id INTEGER,
    last_attempt_at TIMESTAMP WITH TIME ZONE,
    last_success_at TIMESTAMP WITH TIME ZONE,
    next_retry_at TIMESTAMP WITH TIME ZONE,
    detail_json TEXT NOT NULL,
    checked_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_dataset_coverage_identity UNIQUE (dataset_id, scope_key, expected_trade_date, universe_hash),
    CONSTRAINT ck_market_dataset_coverage_non_negative CHECK (universe_count >= 0 AND current_count >= 0 AND partial_count >= 0 AND stale_count >= 0 AND missing_count >= 0),
    CONSTRAINT ck_market_dataset_coverage_partition CHECK (current_count + partial_count + stale_count + missing_count = universe_count),
    FOREIGN KEY(last_job_id) REFERENCES job_run (id)
);

CREATE INDEX ix_market_dataset_coverage_checkpoint_checked_at ON market_dataset_coverage_checkpoint (checked_at);

CREATE INDEX ix_market_dataset_coverage_checkpoint_dataset_id ON market_dataset_coverage_checkpoint (dataset_id);

CREATE INDEX ix_market_dataset_coverage_checkpoint_expected_trade_date ON market_dataset_coverage_checkpoint (expected_trade_date);

CREATE INDEX ix_market_dataset_coverage_checkpoint_id ON market_dataset_coverage_checkpoint (id);

CREATE INDEX ix_market_dataset_coverage_checkpoint_last_job_id ON market_dataset_coverage_checkpoint (last_job_id);

CREATE INDEX ix_market_dataset_coverage_checkpoint_latest_data_date ON market_dataset_coverage_checkpoint (latest_data_date);

CREATE INDEX ix_market_dataset_coverage_checkpoint_market ON market_dataset_coverage_checkpoint (market);

CREATE INDEX ix_market_dataset_coverage_checkpoint_next_retry_at ON market_dataset_coverage_checkpoint (next_retry_at);

CREATE INDEX ix_market_dataset_coverage_checkpoint_repair_provider ON market_dataset_coverage_checkpoint (repair_provider);

CREATE INDEX ix_market_dataset_coverage_checkpoint_repair_status ON market_dataset_coverage_checkpoint (repair_status);

CREATE INDEX ix_market_dataset_coverage_checkpoint_scope_key ON market_dataset_coverage_checkpoint (scope_key);

CREATE INDEX ix_market_dataset_coverage_checkpoint_scope_kind ON market_dataset_coverage_checkpoint (scope_kind);

CREATE INDEX ix_market_dataset_coverage_checkpoint_status ON market_dataset_coverage_checkpoint (status);

CREATE INDEX ix_market_dataset_coverage_checkpoint_universe_hash ON market_dataset_coverage_checkpoint (universe_hash);

CREATE INDEX ix_market_dataset_coverage_latest ON market_dataset_coverage_checkpoint (market, dataset_id, scope_key, expected_trade_date, checked_at);

CREATE TABLE market_intraday_bar (
    id SERIAL NOT NULL,
    source_id INTEGER,
    provider VARCHAR(60) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    market VARCHAR(20),
    canonical_market VARCHAR(20),
    venue VARCHAR(20),
    instrument_type VARCHAR(32),
    symbol VARCHAR(40),
    interval VARCHAR(10) NOT NULL,
    bar_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    trade_volume BIGINT,
    volume_status VARCHAR(32),
    trade_value BIGINT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_intraday_provider_stock_interval_time UNIQUE (provider, stock_id, interval, bar_time),
    FOREIGN KEY(source_id) REFERENCES source_registry (id)
);

CREATE INDEX ix_market_intraday_bar_bar_time ON market_intraday_bar (bar_time);

CREATE INDEX ix_market_intraday_bar_canonical_market ON market_intraday_bar (canonical_market);

CREATE INDEX ix_market_intraday_bar_id ON market_intraday_bar (id);

CREATE INDEX ix_market_intraday_bar_instrument_type ON market_intraday_bar (instrument_type);

CREATE INDEX ix_market_intraday_bar_interval ON market_intraday_bar (interval);

CREATE INDEX ix_market_intraday_bar_market ON market_intraday_bar (market);

CREATE INDEX ix_market_intraday_bar_provider ON market_intraday_bar (provider);

CREATE INDEX ix_market_intraday_bar_source ON market_intraday_bar (source);

CREATE INDEX ix_market_intraday_bar_source_id ON market_intraday_bar (source_id);

CREATE INDEX ix_market_intraday_bar_stock_id ON market_intraday_bar (stock_id);

CREATE INDEX ix_market_intraday_bar_stock_market_interval_time ON market_intraday_bar (stock_id, market, interval, bar_time, id);

CREATE INDEX ix_market_intraday_bar_symbol ON market_intraday_bar (symbol);

CREATE INDEX ix_market_intraday_bar_venue ON market_intraday_bar (venue);

CREATE UNIQUE INDEX uq_market_intraday_tw_canonical_candidate ON market_intraday_bar (source_id, canonical_market, venue, instrument_type, stock_id, interval, bar_time) WHERE canonical_market IS NOT NULL AND source_id IS NOT NULL;

CREATE TABLE radar_rule_evaluation (
    id SERIAL NOT NULL,
    feature_snapshot_id INTEGER NOT NULL,
    rule_version VARCHAR(80) NOT NULL,
    rule_config_hash VARCHAR(64) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    signal_trade_date DATE NOT NULL,
    direction INTEGER NOT NULL,
    direction_score FLOAT NOT NULL,
    evidence_score FLOAT NOT NULL,
    within_family_conflict_score FLOAT NOT NULL,
    cross_family_conflict_score FLOAT NOT NULL,
    timeframe_conflict_score FLOAT NOT NULL,
    conflict_score FLOAT NOT NULL,
    risk_score FLOAT NOT NULL,
    confidence_score FLOAT NOT NULL,
    priority_score FLOAT NOT NULL,
    context_alignment_score FLOAT NOT NULL,
    primary_bucket VARCHAR(80) NOT NULL,
    urgency VARCHAR(30) NOT NULL,
    evidence_grade VARCHAR(30) NOT NULL,
    instrument_regime VARCHAR(40) NOT NULL,
    market_regime VARCHAR(40),
    instrument_regime_clarity FLOAT NOT NULL,
    market_regime_clarity FLOAT,
    state_tags_json TEXT NOT NULL,
    risk_tags_json TEXT NOT NULL,
    family_scores_json TEXT NOT NULL,
    signal_contributions_json TEXT NOT NULL,
    context_json TEXT NOT NULL,
    limitations_json TEXT NOT NULL,
    raw_evaluation_json TEXT NOT NULL,
    decision_at TIMESTAMP WITH TIME ZONE NOT NULL,
    evaluated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_rule_evaluation_feature_rule_hash UNIQUE (feature_snapshot_id, rule_version, rule_config_hash),
    FOREIGN KEY(feature_snapshot_id) REFERENCES radar_feature_snapshot (id)
);

CREATE INDEX ix_radar_rule_evaluation_decision_at ON radar_rule_evaluation (decision_at);

CREATE INDEX ix_radar_rule_evaluation_direction ON radar_rule_evaluation (direction);

CREATE INDEX ix_radar_rule_evaluation_evaluated_at ON radar_rule_evaluation (evaluated_at);

CREATE INDEX ix_radar_rule_evaluation_evidence_grade ON radar_rule_evaluation (evidence_grade);

CREATE INDEX ix_radar_rule_evaluation_feature_snapshot_id ON radar_rule_evaluation (feature_snapshot_id);

CREATE INDEX ix_radar_rule_evaluation_id ON radar_rule_evaluation (id);

CREATE INDEX ix_radar_rule_evaluation_instrument_regime ON radar_rule_evaluation (instrument_regime);

CREATE INDEX ix_radar_rule_evaluation_market_regime ON radar_rule_evaluation (market_regime);

CREATE INDEX ix_radar_rule_evaluation_primary_bucket ON radar_rule_evaluation (primary_bucket);

CREATE INDEX ix_radar_rule_evaluation_rule_config_hash ON radar_rule_evaluation (rule_config_hash);

CREATE INDEX ix_radar_rule_evaluation_rule_version ON radar_rule_evaluation (rule_version);

CREATE INDEX ix_radar_rule_evaluation_signal_trade_date ON radar_rule_evaluation (signal_trade_date);

CREATE INDEX ix_radar_rule_evaluation_stock_id ON radar_rule_evaluation (stock_id);

CREATE INDEX ix_radar_rule_evaluation_urgency ON radar_rule_evaluation (urgency);

CREATE TABLE taiwan_etf_pcf_component (
    id SERIAL NOT NULL,
    snapshot_id INTEGER NOT NULL,
    source_section VARCHAR(40) NOT NULL,
    asset_type VARCHAR(40) NOT NULL,
    symbol VARCHAR(80) NOT NULL,
    name VARCHAR(320),
    name_en VARCHAR(480),
    contract_month VARCHAR(20),
    quantity NUMERIC(24, 6),
    weight_pct NUMERIC(14, 6),
    cash_in_lieu VARCHAR(20),
    minimum_creation BOOLEAN,
    order_index INTEGER NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_taiwan_etf_pcf_component_snapshot_order UNIQUE (snapshot_id, order_index),
    FOREIGN KEY(snapshot_id) REFERENCES taiwan_etf_pcf_snapshot (id) ON DELETE CASCADE
);

CREATE INDEX ix_taiwan_etf_pcf_component_asset_type ON taiwan_etf_pcf_component (asset_type);

CREATE INDEX ix_taiwan_etf_pcf_component_id ON taiwan_etf_pcf_component (id);

CREATE INDEX ix_taiwan_etf_pcf_component_snapshot_asset ON taiwan_etf_pcf_component (snapshot_id, asset_type);

CREATE INDEX ix_taiwan_etf_pcf_component_snapshot_id ON taiwan_etf_pcf_component (snapshot_id);

CREATE INDEX ix_taiwan_etf_pcf_component_source_section ON taiwan_etf_pcf_component (source_section);

CREATE INDEX ix_taiwan_etf_pcf_component_symbol ON taiwan_etf_pcf_component (symbol);

CREATE TABLE tw_fixed_research_result (
    basis DATE NOT NULL,
    stock_id VARCHAR(8) NOT NULL,
    position INTEGER NOT NULL,
    status VARCHAR(24) NOT NULL,
    attempts INTEGER NOT NULL,
    next_check TIMESTAMP WITHOUT TIME ZONE,
    summary_json TEXT,
    result_json TEXT,
    PRIMARY KEY (basis, stock_id),
    FOREIGN KEY(basis) REFERENCES tw_fixed_research_session (basis)
);

CREATE INDEX ix_tw_fixed_due ON tw_fixed_research_result (next_check, basis, stock_id);

CREATE INDEX ix_tw_fixed_symbol_basis ON tw_fixed_research_result (stock_id, basis);

CREATE TABLE us_fixed_research_result (
    basis DATE NOT NULL,
    stock_id VARCHAR(32) NOT NULL,
    position INTEGER NOT NULL,
    status VARCHAR(24) NOT NULL,
    attempts INTEGER NOT NULL,
    next_check TIMESTAMP WITHOUT TIME ZONE,
    summary_json TEXT,
    result_json TEXT,
    PRIMARY KEY (basis, stock_id),
    FOREIGN KEY(basis) REFERENCES us_fixed_research_session (basis)
);

CREATE INDEX ix_us_fixed_due ON us_fixed_research_result (status, next_check, basis, stock_id);

CREATE INDEX ix_us_fixed_symbol_basis ON us_fixed_research_result (stock_id, basis);

CREATE TABLE us_sec_13f_manager (
    id SERIAL NOT NULL,
    cik VARCHAR(20) NOT NULL,
    name VARCHAR(240) NOT NULL,
    form13f_file_number VARCHAR(30),
    address_json TEXT,
    first_seen_release_id INTEGER,
    last_seen_release_id INTEGER,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_13f_manager_cik UNIQUE (cik),
    FOREIGN KEY(first_seen_release_id) REFERENCES us_sec_dataset_release (id),
    FOREIGN KEY(last_seen_release_id) REFERENCES us_sec_dataset_release (id)
);

CREATE UNIQUE INDEX ix_us_sec_13f_manager_cik ON us_sec_13f_manager (cik);

CREATE INDEX ix_us_sec_13f_manager_first_seen_release_id ON us_sec_13f_manager (first_seen_release_id);

CREATE INDEX ix_us_sec_13f_manager_form13f_file_number ON us_sec_13f_manager (form13f_file_number);

CREATE INDEX ix_us_sec_13f_manager_id ON us_sec_13f_manager (id);

CREATE INDEX ix_us_sec_13f_manager_last_seen_release_id ON us_sec_13f_manager (last_seen_release_id);

CREATE INDEX ix_us_sec_13f_manager_name ON us_sec_13f_manager (name);

CREATE TABLE us_sec_13f_symbol_quarter (
    id SERIAL NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    issuer_cik VARCHAR(20),
    report_quarter VARCHAR(12) NOT NULL,
    report_period_end DATE NOT NULL,
    mapping_version VARCHAR(80) NOT NULL,
    source_release_id INTEGER NOT NULL,
    reporting_manager_count INTEGER NOT NULL,
    reported_row_count INTEGER NOT NULL,
    reported_long_shares_text TEXT,
    reported_long_value_usd_text TEXT,
    reported_put_value_usd_text TEXT,
    reported_call_value_usd_text TEXT,
    new_manager_count INTEGER,
    increased_manager_count INTEGER,
    reduced_manager_count INTEGER,
    exited_manager_count INTEGER,
    mapping_row_coverage FLOAT NOT NULL,
    mapping_value_coverage FLOAT NOT NULL,
    unresolved_row_count INTEGER NOT NULL,
    unresolved_value_usd_text TEXT,
    status VARCHAR(30) NOT NULL,
    limitations_json TEXT,
    top_managers_json TEXT,
    computed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_13f_symbol_quarter_projection UNIQUE (symbol, report_quarter, mapping_version, source_release_id),
    FOREIGN KEY(source_release_id) REFERENCES us_sec_dataset_release (id)
);

CREATE INDEX ix_us_sec_13f_symbol_quarter_computed_at ON us_sec_13f_symbol_quarter (computed_at);

CREATE INDEX ix_us_sec_13f_symbol_quarter_id ON us_sec_13f_symbol_quarter (id);

CREATE INDEX ix_us_sec_13f_symbol_quarter_issuer_cik ON us_sec_13f_symbol_quarter (issuer_cik);

CREATE INDEX ix_us_sec_13f_symbol_quarter_mapping_version ON us_sec_13f_symbol_quarter (mapping_version);

CREATE INDEX ix_us_sec_13f_symbol_quarter_report_period_end ON us_sec_13f_symbol_quarter (report_period_end);

CREATE INDEX ix_us_sec_13f_symbol_quarter_report_quarter ON us_sec_13f_symbol_quarter (report_quarter);

CREATE INDEX ix_us_sec_13f_symbol_quarter_source_release_id ON us_sec_13f_symbol_quarter (source_release_id);

CREATE INDEX ix_us_sec_13f_symbol_quarter_status ON us_sec_13f_symbol_quarter (status);

CREATE INDEX ix_us_sec_13f_symbol_quarter_symbol ON us_sec_13f_symbol_quarter (symbol);

CREATE TABLE us_sec_13f_warehouse_partition (
    id SERIAL NOT NULL,
    dataset_release_id INTEGER NOT NULL,
    period_key VARCHAR(40) NOT NULL,
    source_sha256 VARCHAR(64) NOT NULL,
    holdings_path TEXT NOT NULL,
    holdings_sha256 VARCHAR(64) NOT NULL,
    row_count BIGINT NOT NULL,
    file_size_bytes BIGINT NOT NULL,
    distinct_cusip_count INTEGER NOT NULL,
    total_reported_value_usd_text TEXT,
    status VARCHAR(30) NOT NULL,
    is_current BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_13f_warehouse_partition_release UNIQUE (dataset_release_id),
    FOREIGN KEY(dataset_release_id) REFERENCES us_sec_dataset_release (id)
);

CREATE UNIQUE INDEX ix_us_sec_13f_warehouse_partition_dataset_release_id ON us_sec_13f_warehouse_partition (dataset_release_id);

CREATE INDEX ix_us_sec_13f_warehouse_partition_holdings_sha256 ON us_sec_13f_warehouse_partition (holdings_sha256);

CREATE INDEX ix_us_sec_13f_warehouse_partition_id ON us_sec_13f_warehouse_partition (id);

CREATE INDEX ix_us_sec_13f_warehouse_partition_is_current ON us_sec_13f_warehouse_partition (is_current);

CREATE INDEX ix_us_sec_13f_warehouse_partition_period_key ON us_sec_13f_warehouse_partition (period_key);

CREATE INDEX ix_us_sec_13f_warehouse_partition_source_sha256 ON us_sec_13f_warehouse_partition (source_sha256);

CREATE INDEX ix_us_sec_13f_warehouse_partition_status ON us_sec_13f_warehouse_partition (status);

CREATE TABLE us_sec_ingestion_checkpoint (
    id SERIAL NOT NULL,
    dataset_release_id INTEGER NOT NULL,
    stage_code VARCHAR(60) NOT NULL,
    partition_key VARCHAR(120) NOT NULL,
    cursor_value TEXT,
    processed_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL,
    status VARCHAR(30) NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE,
    completed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ingestion_checkpoint_stage UNIQUE (dataset_release_id, stage_code, partition_key),
    FOREIGN KEY(dataset_release_id) REFERENCES us_sec_dataset_release (id)
);

CREATE INDEX ix_us_sec_ingestion_checkpoint_dataset_release_id ON us_sec_ingestion_checkpoint (dataset_release_id);

CREATE INDEX ix_us_sec_ingestion_checkpoint_id ON us_sec_ingestion_checkpoint (id);

CREATE INDEX ix_us_sec_ingestion_checkpoint_partition_key ON us_sec_ingestion_checkpoint (partition_key);

CREATE INDEX ix_us_sec_ingestion_checkpoint_stage_code ON us_sec_ingestion_checkpoint (stage_code);

CREATE INDEX ix_us_sec_ingestion_checkpoint_status ON us_sec_ingestion_checkpoint (status);

CREATE TABLE us_sec_ownership_filing (
    id SERIAL NOT NULL,
    dataset_release_id INTEGER,
    accession_number VARCHAR(40) NOT NULL,
    form_type VARCHAR(12) NOT NULL,
    schema_version VARCHAR(40),
    issuer_cik VARCHAR(20) NOT NULL,
    issuer_name VARCHAR(240) NOT NULL,
    issuer_trading_symbol VARCHAR(32),
    period_of_report DATE,
    original_submission_date DATE,
    filing_date DATE,
    accepted_at TIMESTAMP WITH TIME ZONE,
    is_amendment BOOLEAN NOT NULL,
    supersedes_accession_number VARCHAR(40),
    aff10b5_one BOOLEAN,
    remarks TEXT,
    source_url TEXT NOT NULL,
    source_sha256 VARCHAR(64) NOT NULL,
    parser_version VARCHAR(80) NOT NULL,
    issue_codes_json TEXT,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ownership_filing_accession UNIQUE (accession_number),
    FOREIGN KEY(dataset_release_id) REFERENCES us_sec_dataset_release (id)
);

CREATE INDEX ix_us_sec_ownership_filing_accepted_at ON us_sec_ownership_filing (accepted_at);

CREATE UNIQUE INDEX ix_us_sec_ownership_filing_accession_number ON us_sec_ownership_filing (accession_number);

CREATE INDEX ix_us_sec_ownership_filing_aff10b5_one ON us_sec_ownership_filing (aff10b5_one);

CREATE INDEX ix_us_sec_ownership_filing_dataset_release_id ON us_sec_ownership_filing (dataset_release_id);

CREATE INDEX ix_us_sec_ownership_filing_fetched_at ON us_sec_ownership_filing (fetched_at);

CREATE INDEX ix_us_sec_ownership_filing_filing_date ON us_sec_ownership_filing (filing_date);

CREATE INDEX ix_us_sec_ownership_filing_form_type ON us_sec_ownership_filing (form_type);

CREATE INDEX ix_us_sec_ownership_filing_id ON us_sec_ownership_filing (id);

CREATE INDEX ix_us_sec_ownership_filing_is_amendment ON us_sec_ownership_filing (is_amendment);

CREATE INDEX ix_us_sec_ownership_filing_issuer_cik ON us_sec_ownership_filing (issuer_cik);

CREATE INDEX ix_us_sec_ownership_filing_issuer_trading_symbol ON us_sec_ownership_filing (issuer_trading_symbol);

CREATE INDEX ix_us_sec_ownership_filing_period_of_report ON us_sec_ownership_filing (period_of_report);

CREATE INDEX ix_us_sec_ownership_filing_source_sha256 ON us_sec_ownership_filing (source_sha256);

CREATE INDEX ix_us_sec_ownership_filing_supersedes_accession_number ON us_sec_ownership_filing (supersedes_accession_number);

CREATE TABLE us_watchlist_item (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    note TEXT,
    priority INTEGER NOT NULL,
    tags TEXT,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_watchlist_item_group_symbol UNIQUE (group_id, symbol),
    FOREIGN KEY(group_id) REFERENCES us_watchlist_group (id)
);

CREATE INDEX ix_us_watchlist_item_enabled ON us_watchlist_item (enabled);

CREATE INDEX ix_us_watchlist_item_group_id ON us_watchlist_item (group_id);

CREATE INDEX ix_us_watchlist_item_id ON us_watchlist_item (id);

CREATE INDEX ix_us_watchlist_item_priority ON us_watchlist_item (priority);

CREATE INDEX ix_us_watchlist_item_symbol ON us_watchlist_item (symbol);

CREATE TABLE watchlist_item (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    note TEXT,
    priority INTEGER NOT NULL,
    tags TEXT,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_watchlist_item_group_stock UNIQUE (group_id, stock_id),
    FOREIGN KEY(group_id) REFERENCES watchlist_group (id)
);

CREATE INDEX ix_watchlist_item_enabled ON watchlist_item (enabled);

CREATE INDEX ix_watchlist_item_group_id ON watchlist_item (group_id);

CREATE INDEX ix_watchlist_item_id ON watchlist_item (id);

CREATE INDEX ix_watchlist_item_priority ON watchlist_item (priority);

CREATE INDEX ix_watchlist_item_stock_id ON watchlist_item (stock_id);

CREATE TABLE watchlist_radar_snapshot_run (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    include_children BOOLEAN NOT NULL,
    enabled_only BOOLEAN NOT NULL,
    mode VARCHAR(40) NOT NULL,
    max_results INTEGER NOT NULL,
    calculation_limit INTEGER NOT NULL,
    radar_rule_version VARCHAR(80) NOT NULL,
    snapshot_date DATE NOT NULL,
    trade_date DATE,
    target_trade_date DATE,
    is_current BOOLEAN NOT NULL,
    current_stock_count INTEGER NOT NULL,
    stale_stock_count INTEGER NOT NULL,
    requested_stock_count INTEGER NOT NULL,
    ranked_count INTEGER NOT NULL,
    matched_count INTEGER NOT NULL,
    radar_count INTEGER NOT NULL,
    no_data_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL,
    buckets_json TEXT NOT NULL,
    data_limitations_json TEXT NOT NULL,
    request_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_watchlist_radar_snapshot_scope UNIQUE (group_id, mode, snapshot_date, radar_rule_version, include_children, enabled_only),
    FOREIGN KEY(group_id) REFERENCES watchlist_group (id)
);

CREATE INDEX ix_watchlist_radar_snapshot_run_enabled_only ON watchlist_radar_snapshot_run (enabled_only);

CREATE INDEX ix_watchlist_radar_snapshot_run_group_id ON watchlist_radar_snapshot_run (group_id);

CREATE INDEX ix_watchlist_radar_snapshot_run_id ON watchlist_radar_snapshot_run (id);

CREATE INDEX ix_watchlist_radar_snapshot_run_include_children ON watchlist_radar_snapshot_run (include_children);

CREATE INDEX ix_watchlist_radar_snapshot_run_is_current ON watchlist_radar_snapshot_run (is_current);

CREATE INDEX ix_watchlist_radar_snapshot_run_mode ON watchlist_radar_snapshot_run (mode);

CREATE INDEX ix_watchlist_radar_snapshot_run_radar_rule_version ON watchlist_radar_snapshot_run (radar_rule_version);

CREATE INDEX ix_watchlist_radar_snapshot_run_snapshot_date ON watchlist_radar_snapshot_run (snapshot_date);

CREATE INDEX ix_watchlist_radar_snapshot_run_target_trade_date ON watchlist_radar_snapshot_run (target_trade_date);

CREATE INDEX ix_watchlist_radar_snapshot_run_trade_date ON watchlist_radar_snapshot_run (trade_date);

CREATE TABLE ai_tool_call (
    id SERIAL NOT NULL,
    report_id INTEGER,
    tool_name VARCHAR(140) NOT NULL,
    status VARCHAR(30) NOT NULL,
    source VARCHAR(80) NOT NULL,
    arguments_json TEXT,
    result_summary_json TEXT,
    error_message TEXT,
    started_at TIMESTAMP WITH TIME ZONE,
    ended_at TIMESTAMP WITH TIME ZONE,
    duration_ms INTEGER,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(report_id) REFERENCES ai_report (id)
);

CREATE INDEX ix_ai_tool_call_id ON ai_tool_call (id);

CREATE INDEX ix_ai_tool_call_report_id ON ai_tool_call (report_id);

CREATE INDEX ix_ai_tool_call_status ON ai_tool_call (status);

CREATE INDEX ix_ai_tool_call_tool_name ON ai_tool_call (tool_name);

CREATE TABLE dispatch_schedule (
    id SERIAL NOT NULL,
    recipient_group_id INTEGER,
    name VARCHAR(120) NOT NULL,
    description TEXT,
    enabled BOOLEAN NOT NULL,
    send_time VARCHAR(5) NOT NULL,
    day_of_week VARCHAR(80) NOT NULL,
    timezone VARCHAR(80) NOT NULL,
    template_key VARCHAR(80) NOT NULL,
    scope_type VARCHAR(50) NOT NULL,
    scope_id VARCHAR(120),
    request_json TEXT NOT NULL,
    next_run_at TIMESTAMP WITH TIME ZONE,
    calendar_mode VARCHAR(30) NOT NULL,
    catchup_mode VARCHAR(30) NOT NULL,
    misfire_policy VARCHAR(20) NOT NULL,
    misfire_grace_minutes INTEGER NOT NULL,
    max_retries INTEGER NOT NULL,
    retry_interval_seconds INTEGER NOT NULL,
    readiness_profile VARCHAR(40) NOT NULL,
    readiness_policy VARCHAR(30) NOT NULL,
    readiness_deadline_minutes INTEGER NOT NULL,
    readiness_retry_interval_seconds INTEGER NOT NULL,
    last_queued_at TIMESTAMP WITH TIME ZONE,
    last_sent_at TIMESTAMP WITH TIME ZONE,
    last_skipped_at TIMESTAMP WITH TIME ZONE,
    last_status VARCHAR(30) NOT NULL,
    archived_at TIMESTAMP WITH TIME ZONE,
    last_run_key VARCHAR(120),
    last_run_at TIMESTAMP WITH TIME ZONE,
    last_success_at TIMESTAMP WITH TIME ZONE,
    last_error_at TIMESTAMP WITH TIME ZONE,
    last_error_message TEXT,
    last_delivery_id INTEGER,
    last_job_run_id INTEGER,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(recipient_group_id) REFERENCES dispatch_recipient_group (id),
    FOREIGN KEY(last_delivery_id) REFERENCES dispatch_delivery (id),
    FOREIGN KEY(last_job_run_id) REFERENCES job_run (id)
);

CREATE INDEX ix_dispatch_schedule_archived_at ON dispatch_schedule (archived_at);

CREATE INDEX ix_dispatch_schedule_calendar_mode ON dispatch_schedule (calendar_mode);

CREATE INDEX ix_dispatch_schedule_catchup_mode ON dispatch_schedule (catchup_mode);

CREATE INDEX ix_dispatch_schedule_day_of_week ON dispatch_schedule (day_of_week);

CREATE INDEX ix_dispatch_schedule_enabled ON dispatch_schedule (enabled);

CREATE INDEX ix_dispatch_schedule_id ON dispatch_schedule (id);

CREATE INDEX ix_dispatch_schedule_last_delivery_id ON dispatch_schedule (last_delivery_id);

CREATE INDEX ix_dispatch_schedule_last_job_run_id ON dispatch_schedule (last_job_run_id);

CREATE INDEX ix_dispatch_schedule_last_run_key ON dispatch_schedule (last_run_key);

CREATE INDEX ix_dispatch_schedule_last_status ON dispatch_schedule (last_status);

CREATE INDEX ix_dispatch_schedule_misfire_policy ON dispatch_schedule (misfire_policy);

CREATE INDEX ix_dispatch_schedule_name ON dispatch_schedule (name);

CREATE INDEX ix_dispatch_schedule_next_run_at ON dispatch_schedule (next_run_at);

CREATE INDEX ix_dispatch_schedule_readiness_policy ON dispatch_schedule (readiness_policy);

CREATE INDEX ix_dispatch_schedule_readiness_profile ON dispatch_schedule (readiness_profile);

CREATE INDEX ix_dispatch_schedule_recipient_group_id ON dispatch_schedule (recipient_group_id);

CREATE INDEX ix_dispatch_schedule_scope_id ON dispatch_schedule (scope_id);

CREATE INDEX ix_dispatch_schedule_scope_type ON dispatch_schedule (scope_type);

CREATE INDEX ix_dispatch_schedule_send_time ON dispatch_schedule (send_time);

CREATE INDEX ix_dispatch_schedule_template_key ON dispatch_schedule (template_key);

CREATE INDEX ix_dispatch_schedule_timezone ON dispatch_schedule (timezone);

CREATE TABLE radar_signal_event (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    event_key VARCHAR(120) NOT NULL,
    family VARCHAR(40) NOT NULL,
    direction INTEGER NOT NULL,
    signal_type VARCHAR(30) NOT NULL,
    status VARCHAR(30) NOT NULL,
    rule_version VARCHAR(80) NOT NULL,
    rule_config_hash VARCHAR(64) NOT NULL,
    onset_feature_snapshot_id INTEGER NOT NULL,
    onset_evaluation_id INTEGER NOT NULL,
    latest_evaluation_id INTEGER NOT NULL,
    onset_trade_date DATE NOT NULL,
    last_active_trade_date DATE NOT NULL,
    last_observed_trade_date DATE NOT NULL,
    observation_status VARCHAR(30) NOT NULL,
    exit_trade_date DATE,
    persistence_trading_days INTEGER NOT NULL,
    retrigger_count INTEGER NOT NULL,
    alert_cooldown_until DATE,
    event_metadata_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_signal_event_identity UNIQUE (market, stock_id, event_key, direction, onset_trade_date, rule_version, rule_config_hash),
    FOREIGN KEY(onset_feature_snapshot_id) REFERENCES radar_feature_snapshot (id),
    FOREIGN KEY(onset_evaluation_id) REFERENCES radar_rule_evaluation (id),
    FOREIGN KEY(latest_evaluation_id) REFERENCES radar_rule_evaluation (id)
);

CREATE INDEX ix_radar_signal_event_direction ON radar_signal_event (direction);

CREATE INDEX ix_radar_signal_event_event_key ON radar_signal_event (event_key);

CREATE INDEX ix_radar_signal_event_exit_trade_date ON radar_signal_event (exit_trade_date);

CREATE INDEX ix_radar_signal_event_family ON radar_signal_event (family);

CREATE INDEX ix_radar_signal_event_id ON radar_signal_event (id);

CREATE INDEX ix_radar_signal_event_last_active_trade_date ON radar_signal_event (last_active_trade_date);

CREATE INDEX ix_radar_signal_event_last_observed_trade_date ON radar_signal_event (last_observed_trade_date);

CREATE INDEX ix_radar_signal_event_latest_evaluation_id ON radar_signal_event (latest_evaluation_id);

CREATE INDEX ix_radar_signal_event_market ON radar_signal_event (market);

CREATE INDEX ix_radar_signal_event_observation_status ON radar_signal_event (observation_status);

CREATE INDEX ix_radar_signal_event_onset_evaluation_id ON radar_signal_event (onset_evaluation_id);

CREATE INDEX ix_radar_signal_event_onset_feature_snapshot_id ON radar_signal_event (onset_feature_snapshot_id);

CREATE INDEX ix_radar_signal_event_onset_trade_date ON radar_signal_event (onset_trade_date);

CREATE INDEX ix_radar_signal_event_rule_config_hash ON radar_signal_event (rule_config_hash);

CREATE INDEX ix_radar_signal_event_rule_version ON radar_signal_event (rule_version);

CREATE INDEX ix_radar_signal_event_signal_type ON radar_signal_event (signal_type);

CREATE INDEX ix_radar_signal_event_status ON radar_signal_event (status);

CREATE INDEX ix_radar_signal_event_stock_id ON radar_signal_event (stock_id);

CREATE TABLE radar_universe_observation (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    mode VARCHAR(40) NOT NULL,
    snapshot_date DATE NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    observation_status VARCHAR(30) NOT NULL,
    selected BOOLEAN NOT NULL,
    evaluation_id INTEGER,
    source_rank INTEGER,
    reason TEXT,
    universe_scope VARCHAR(50) NOT NULL,
    rule_version VARCHAR(80) NOT NULL,
    rule_config_hash VARCHAR(64) NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_universe_observation_scope UNIQUE (group_id, mode, snapshot_date, stock_id, rule_version, rule_config_hash),
    FOREIGN KEY(group_id) REFERENCES watchlist_group (id),
    FOREIGN KEY(evaluation_id) REFERENCES radar_rule_evaluation (id)
);

CREATE INDEX ix_radar_universe_observation_evaluation_id ON radar_universe_observation (evaluation_id);

CREATE INDEX ix_radar_universe_observation_group_id ON radar_universe_observation (group_id);

CREATE INDEX ix_radar_universe_observation_id ON radar_universe_observation (id);

CREATE INDEX ix_radar_universe_observation_market ON radar_universe_observation (market);

CREATE INDEX ix_radar_universe_observation_mode ON radar_universe_observation (mode);

CREATE INDEX ix_radar_universe_observation_observation_status ON radar_universe_observation (observation_status);

CREATE INDEX ix_radar_universe_observation_observed_at ON radar_universe_observation (observed_at);

CREATE INDEX ix_radar_universe_observation_rule_config_hash ON radar_universe_observation (rule_config_hash);

CREATE INDEX ix_radar_universe_observation_rule_version ON radar_universe_observation (rule_version);

CREATE INDEX ix_radar_universe_observation_selected ON radar_universe_observation (selected);

CREATE INDEX ix_radar_universe_observation_snapshot_date ON radar_universe_observation (snapshot_date);

CREATE INDEX ix_radar_universe_observation_stock_id ON radar_universe_observation (stock_id);

CREATE INDEX ix_radar_universe_observation_universe_scope ON radar_universe_observation (universe_scope);

CREATE TABLE raw_fetch_result (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    fetch_log_id INTEGER,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    url TEXT,
    method VARCHAR(20) NOT NULL,
    status_code INTEGER,
    content_type VARCHAR(120),
    content_hash VARCHAR(128),
    raw_text TEXT,
    raw_file_path TEXT,
    parser_version VARCHAR(50),
    error_message TEXT,
    PRIMARY KEY (id),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(fetch_log_id) REFERENCES fetch_log (id)
);

CREATE INDEX ix_raw_fetch_result_content_hash ON raw_fetch_result (content_hash);

CREATE INDEX ix_raw_fetch_result_fetch_log_id ON raw_fetch_result (fetch_log_id);

CREATE INDEX ix_raw_fetch_result_id ON raw_fetch_result (id);

CREATE INDEX ix_raw_fetch_result_source_id ON raw_fetch_result (source_id);

CREATE TABLE us_intraday_observation_state (
    bar_id INTEGER NOT NULL,
    observed_fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    observed_content_hash VARCHAR(128) NOT NULL,
    PRIMARY KEY (bar_id),
    FOREIGN KEY(bar_id) REFERENCES market_intraday_bar (id) ON DELETE CASCADE
);

CREATE TABLE us_sec_13f_filing (
    id SERIAL NOT NULL,
    dataset_release_id INTEGER NOT NULL,
    manager_id INTEGER NOT NULL,
    accession_number VARCHAR(40) NOT NULL,
    submission_type VARCHAR(12) NOT NULL,
    filing_date DATE NOT NULL,
    period_of_report DATE NOT NULL,
    report_calendar_or_quarter DATE,
    is_amendment BOOLEAN NOT NULL,
    amendment_number INTEGER,
    amendment_type VARCHAR(40),
    report_type VARCHAR(80),
    form13f_file_number VARCHAR(30),
    other_included_managers_count INTEGER,
    table_entry_total INTEGER,
    table_value_total_raw_text TEXT,
    table_value_unit VARCHAR(30),
    table_value_total_usd_text TEXT,
    is_confidential_omitted BOOLEAN,
    is_notice_only BOOLEAN NOT NULL,
    effective_status VARCHAR(30) NOT NULL,
    supersedes_accession_number VARCHAR(40),
    source_url TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_13f_filing_release_accession UNIQUE (dataset_release_id, accession_number),
    FOREIGN KEY(dataset_release_id) REFERENCES us_sec_dataset_release (id),
    FOREIGN KEY(manager_id) REFERENCES us_sec_13f_manager (id)
);

CREATE INDEX ix_us_sec_13f_filing_accession_number ON us_sec_13f_filing (accession_number);

CREATE INDEX ix_us_sec_13f_filing_dataset_release_id ON us_sec_13f_filing (dataset_release_id);

CREATE INDEX ix_us_sec_13f_filing_effective_status ON us_sec_13f_filing (effective_status);

CREATE INDEX ix_us_sec_13f_filing_filing_date ON us_sec_13f_filing (filing_date);

CREATE INDEX ix_us_sec_13f_filing_form13f_file_number ON us_sec_13f_filing (form13f_file_number);

CREATE INDEX ix_us_sec_13f_filing_id ON us_sec_13f_filing (id);

CREATE INDEX ix_us_sec_13f_filing_is_amendment ON us_sec_13f_filing (is_amendment);

CREATE INDEX ix_us_sec_13f_filing_is_confidential_omitted ON us_sec_13f_filing (is_confidential_omitted);

CREATE INDEX ix_us_sec_13f_filing_is_notice_only ON us_sec_13f_filing (is_notice_only);

CREATE INDEX ix_us_sec_13f_filing_manager_id ON us_sec_13f_filing (manager_id);

CREATE INDEX ix_us_sec_13f_filing_period_of_report ON us_sec_13f_filing (period_of_report);

CREATE INDEX ix_us_sec_13f_filing_report_calendar_or_quarter ON us_sec_13f_filing (report_calendar_or_quarter);

CREATE INDEX ix_us_sec_13f_filing_report_type ON us_sec_13f_filing (report_type);

CREATE INDEX ix_us_sec_13f_filing_submission_type ON us_sec_13f_filing (submission_type);

CREATE INDEX ix_us_sec_13f_filing_supersedes_accession_number ON us_sec_13f_filing (supersedes_accession_number);

CREATE TABLE us_sec_filing_reporting_owner (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    reporting_owner_id INTEGER NOT NULL,
    is_director BOOLEAN NOT NULL,
    is_officer BOOLEAN NOT NULL,
    is_ten_percent_owner BOOLEAN NOT NULL,
    is_other BOOLEAN NOT NULL,
    officer_title VARCHAR(240),
    other_text TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_filing_reporting_owner_link UNIQUE (filing_id, reporting_owner_id),
    FOREIGN KEY(filing_id) REFERENCES us_sec_ownership_filing (id),
    FOREIGN KEY(reporting_owner_id) REFERENCES us_sec_reporting_owner (id)
);

CREATE INDEX ix_us_sec_filing_reporting_owner_filing_id ON us_sec_filing_reporting_owner (filing_id);

CREATE INDEX ix_us_sec_filing_reporting_owner_id ON us_sec_filing_reporting_owner (id);

CREATE INDEX ix_us_sec_filing_reporting_owner_is_director ON us_sec_filing_reporting_owner (is_director);

CREATE INDEX ix_us_sec_filing_reporting_owner_is_officer ON us_sec_filing_reporting_owner (is_officer);

CREATE INDEX ix_us_sec_filing_reporting_owner_is_other ON us_sec_filing_reporting_owner (is_other);

CREATE INDEX ix_us_sec_filing_reporting_owner_is_ten_percent_owner ON us_sec_filing_reporting_owner (is_ten_percent_owner);

CREATE INDEX ix_us_sec_filing_reporting_owner_reporting_owner_id ON us_sec_filing_reporting_owner (reporting_owner_id);

CREATE TABLE us_sec_ownership_footnote (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    footnote_id VARCHAR(40) NOT NULL,
    footnote_text TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ownership_footnote_identity UNIQUE (filing_id, footnote_id),
    FOREIGN KEY(filing_id) REFERENCES us_sec_ownership_filing (id)
);

CREATE INDEX ix_us_sec_ownership_footnote_filing_id ON us_sec_ownership_footnote (filing_id);

CREATE INDEX ix_us_sec_ownership_footnote_footnote_id ON us_sec_ownership_footnote (footnote_id);

CREATE INDEX ix_us_sec_ownership_footnote_id ON us_sec_ownership_footnote (id);

CREATE TABLE us_sec_ownership_position (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    row_sequence INTEGER NOT NULL,
    table_type VARCHAR(30) NOT NULL,
    security_title VARCHAR(320),
    post_transaction_shares_text TEXT,
    direct_indirect_code VARCHAR(4),
    nature_of_ownership TEXT,
    conversion_exercise_price_text TEXT,
    exercise_date DATE,
    expiration_date DATE,
    underlying_security_title VARCHAR(320),
    underlying_shares_text TEXT,
    footnote_ids_json TEXT,
    issue_codes_json TEXT,
    raw_row_hash VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ownership_position_row UNIQUE (filing_id, row_sequence),
    FOREIGN KEY(filing_id) REFERENCES us_sec_ownership_filing (id)
);

CREATE INDEX ix_us_sec_ownership_position_direct_indirect_code ON us_sec_ownership_position (direct_indirect_code);

CREATE INDEX ix_us_sec_ownership_position_filing_id ON us_sec_ownership_position (filing_id);

CREATE INDEX ix_us_sec_ownership_position_id ON us_sec_ownership_position (id);

CREATE INDEX ix_us_sec_ownership_position_raw_row_hash ON us_sec_ownership_position (raw_row_hash);

CREATE INDEX ix_us_sec_ownership_position_security_title ON us_sec_ownership_position (security_title);

CREATE INDEX ix_us_sec_ownership_position_table_type ON us_sec_ownership_position (table_type);

CREATE TABLE us_sec_ownership_transaction (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    row_sequence INTEGER NOT NULL,
    table_type VARCHAR(30) NOT NULL,
    security_title VARCHAR(320),
    transaction_date DATE,
    deemed_execution_date DATE,
    transaction_form_type VARCHAR(12),
    transaction_code VARCHAR(8),
    equity_swap_involved BOOLEAN,
    acquired_disposed_code VARCHAR(4),
    shares_text TEXT,
    price_per_share_text TEXT,
    post_transaction_shares_text TEXT,
    direct_indirect_code VARCHAR(4),
    nature_of_ownership TEXT,
    conversion_exercise_price_text TEXT,
    exercise_date DATE,
    expiration_date DATE,
    underlying_security_title VARCHAR(320),
    underlying_shares_text TEXT,
    footnote_ids_json TEXT,
    issue_codes_json TEXT,
    raw_row_hash VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_ownership_transaction_row UNIQUE (filing_id, row_sequence),
    FOREIGN KEY(filing_id) REFERENCES us_sec_ownership_filing (id)
);

CREATE INDEX ix_us_sec_ownership_transaction_acquired_disposed_code ON us_sec_ownership_transaction (acquired_disposed_code);

CREATE INDEX ix_us_sec_ownership_transaction_direct_indirect_code ON us_sec_ownership_transaction (direct_indirect_code);

CREATE INDEX ix_us_sec_ownership_transaction_filing_id ON us_sec_ownership_transaction (filing_id);

CREATE INDEX ix_us_sec_ownership_transaction_id ON us_sec_ownership_transaction (id);

CREATE INDEX ix_us_sec_ownership_transaction_raw_row_hash ON us_sec_ownership_transaction (raw_row_hash);

CREATE INDEX ix_us_sec_ownership_transaction_security_title ON us_sec_ownership_transaction (security_title);

CREATE INDEX ix_us_sec_ownership_transaction_table_type ON us_sec_ownership_transaction (table_type);

CREATE INDEX ix_us_sec_ownership_transaction_transaction_code ON us_sec_ownership_transaction (transaction_code);

CREATE INDEX ix_us_sec_ownership_transaction_transaction_date ON us_sec_ownership_transaction (transaction_date);

CREATE TABLE watchlist_radar_snapshot_item (
    id SERIAL NOT NULL,
    snapshot_run_id INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    source_rank INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    bucket VARCHAR(80) NOT NULL,
    bucket_label VARCHAR(120) NOT NULL,
    urgency VARCHAR(40) NOT NULL,
    priority_score FLOAT NOT NULL,
    technical_evidence_score FLOAT NOT NULL,
    technical_score FLOAT NOT NULL,
    technical_grade VARCHAR(40) NOT NULL,
    direction VARCHAR(40) NOT NULL,
    signal_trade_date DATE,
    close_price FLOAT,
    volume BIGINT,
    change_pct FLOAT,
    previous_close FLOAT,
    limit_status VARCHAR(40),
    action_label TEXT,
    reason TEXT,
    signal_keys_json TEXT NOT NULL,
    matched_signal_keys_json TEXT NOT NULL,
    context_signals_json TEXT NOT NULL,
    factor_scores_json TEXT NOT NULL,
    price_levels_json TEXT NOT NULL,
    raw_item_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_watchlist_radar_snapshot_item_rank UNIQUE (snapshot_run_id, rank, stock_id, bucket),
    FOREIGN KEY(snapshot_run_id) REFERENCES watchlist_radar_snapshot_run (id)
);

CREATE INDEX ix_watchlist_radar_snapshot_item_bucket ON watchlist_radar_snapshot_item (bucket);

CREATE INDEX ix_watchlist_radar_snapshot_item_direction ON watchlist_radar_snapshot_item (direction);

CREATE INDEX ix_watchlist_radar_snapshot_item_id ON watchlist_radar_snapshot_item (id);

CREATE INDEX ix_watchlist_radar_snapshot_item_rank ON watchlist_radar_snapshot_item (rank);

CREATE INDEX ix_watchlist_radar_snapshot_item_signal_trade_date ON watchlist_radar_snapshot_item (signal_trade_date);

CREATE INDEX ix_watchlist_radar_snapshot_item_snapshot_run_id ON watchlist_radar_snapshot_item (snapshot_run_id);

CREATE INDEX ix_watchlist_radar_snapshot_item_stock_id ON watchlist_radar_snapshot_item (stock_id);

CREATE INDEX ix_watchlist_radar_snapshot_item_technical_grade ON watchlist_radar_snapshot_item (technical_grade);

CREATE INDEX ix_watchlist_radar_snapshot_item_urgency ON watchlist_radar_snapshot_item (urgency);

CREATE TABLE broker_branch_snapshot_quality (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    expected_trade_date DATE NOT NULL,
    provider_trade_date DATE,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    coverage_mode VARCHAR(32) NOT NULL,
    buy_rank_limit INTEGER,
    sell_rank_limit INTEGER,
    observed_branch_count INTEGER NOT NULL,
    absence_semantics VARCHAR(40) NOT NULL,
    coverage_status VARCHAR(32) NOT NULL,
    fetch_status VARCHAR(40) NOT NULL,
    source_contract_version VARCHAR(80) NOT NULL,
    includes_block_trades BOOLEAN,
    warnings_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_broker_branch_snapshot_quality_selected_state UNIQUE (source_id, stock_id, expected_trade_date),
    CONSTRAINT ck_broker_branch_snapshot_quality_observed_non_negative CHECK (observed_branch_count >= 0),
    CONSTRAINT ck_broker_branch_snapshot_quality_buy_rank_positive CHECK (buy_rank_limit IS NULL OR buy_rank_limit > 0),
    CONSTRAINT ck_broker_branch_snapshot_quality_sell_rank_positive CHECK (sell_rank_limit IS NULL OR sell_rank_limit > 0),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_broker_branch_snapshot_quality_absence_semantics ON broker_branch_snapshot_quality (absence_semantics);

CREATE INDEX ix_broker_branch_snapshot_quality_coverage_mode ON broker_branch_snapshot_quality (coverage_mode);

CREATE INDEX ix_broker_branch_snapshot_quality_coverage_status ON broker_branch_snapshot_quality (coverage_status);

CREATE INDEX ix_broker_branch_snapshot_quality_date_status ON broker_branch_snapshot_quality (expected_trade_date, coverage_status);

CREATE INDEX ix_broker_branch_snapshot_quality_expected_trade_date ON broker_branch_snapshot_quality (expected_trade_date);

CREATE INDEX ix_broker_branch_snapshot_quality_fetch_status ON broker_branch_snapshot_quality (fetch_status);

CREATE INDEX ix_broker_branch_snapshot_quality_fetched_at ON broker_branch_snapshot_quality (fetched_at);

CREATE INDEX ix_broker_branch_snapshot_quality_id ON broker_branch_snapshot_quality (id);

CREATE INDEX ix_broker_branch_snapshot_quality_provider_trade_date ON broker_branch_snapshot_quality (provider_trade_date);

CREATE INDEX ix_broker_branch_snapshot_quality_raw_result_id ON broker_branch_snapshot_quality (raw_result_id);

CREATE INDEX ix_broker_branch_snapshot_quality_source_contract_version ON broker_branch_snapshot_quality (source_contract_version);

CREATE INDEX ix_broker_branch_snapshot_quality_source_id ON broker_branch_snapshot_quality (source_id);

CREATE INDEX ix_broker_branch_snapshot_quality_stock_id ON broker_branch_snapshot_quality (stock_id);

CREATE TABLE broker_branch_trade_daily (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    branch_code VARCHAR(20) NOT NULL,
    branch_name VARCHAR(160) NOT NULL,
    buy_lots BIGINT,
    sell_lots BIGINT,
    net_lots BIGINT,
    buy_avg_price FLOAT,
    sell_avg_price FLOAT,
    buy_rank INTEGER,
    sell_rank INTEGER,
    source_label VARCHAR(120),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_broker_branch_source_stock_date_branch UNIQUE (source_id, stock_id, trade_date, branch_code),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_broker_branch_trade_daily_branch_code ON broker_branch_trade_daily (branch_code);

CREATE INDEX ix_broker_branch_trade_daily_branch_name ON broker_branch_trade_daily (branch_name);

CREATE INDEX ix_broker_branch_trade_daily_id ON broker_branch_trade_daily (id);

CREATE INDEX ix_broker_branch_trade_daily_raw_result_id ON broker_branch_trade_daily (raw_result_id);

CREATE INDEX ix_broker_branch_trade_daily_source_id ON broker_branch_trade_daily (source_id);

CREATE INDEX ix_broker_branch_trade_daily_stock_id ON broker_branch_trade_daily (stock_id);

CREATE INDEX ix_broker_branch_trade_daily_trade_date ON broker_branch_trade_daily (trade_date);

CREATE TABLE data_quality_check (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    fetch_log_id INTEGER,
    raw_result_id INTEGER,
    status VARCHAR(30) NOT NULL,
    check_name VARCHAR(120) NOT NULL,
    message TEXT NOT NULL,
    row_count INTEGER,
    is_duplicate BOOLEAN NOT NULL,
    detail_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(fetch_log_id) REFERENCES fetch_log (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_data_quality_check_check_name ON data_quality_check (check_name);

CREATE INDEX ix_data_quality_check_fetch_log_id ON data_quality_check (fetch_log_id);

CREATE INDEX ix_data_quality_check_id ON data_quality_check (id);

CREATE INDEX ix_data_quality_check_raw_result_id ON data_quality_check (raw_result_id);

CREATE INDEX ix_data_quality_check_source_id ON data_quality_check (source_id);

CREATE INDEX ix_data_quality_check_status ON data_quality_check (status);

CREATE TABLE dispatch_schedule_run (
    id SERIAL NOT NULL,
    run_token VARCHAR(36) NOT NULL,
    schedule_id INTEGER NOT NULL,
    retry_of_run_id INTEGER,
    trigger_type VARCHAR(20) NOT NULL,
    scheduled_for TIMESTAMP WITH TIME ZONE NOT NULL,
    scheduled_slot_key VARCHAR(80),
    status VARCHAR(30) NOT NULL,
    schedule_snapshot_json TEXT NOT NULL,
    readiness_json TEXT,
    readiness_check_count INTEGER NOT NULL,
    delivery_attempt_count INTEGER NOT NULL,
    max_delivery_attempts INTEGER NOT NULL,
    next_action_at TIMESTAMP WITH TIME ZONE,
    retryable BOOLEAN NOT NULL,
    error_code VARCHAR(80),
    error_message TEXT,
    delivery_id INTEGER,
    job_run_id INTEGER,
    claimed_at TIMESTAMP WITH TIME ZONE,
    queued_at TIMESTAMP WITH TIME ZONE,
    sending_at TIMESTAMP WITH TIME ZONE,
    sent_at TIMESTAMP WITH TIME ZONE,
    skipped_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_dispatch_schedule_run_scheduled_slot UNIQUE (schedule_id, scheduled_slot_key),
    FOREIGN KEY(schedule_id) REFERENCES dispatch_schedule (id),
    FOREIGN KEY(retry_of_run_id) REFERENCES dispatch_schedule_run (id),
    FOREIGN KEY(delivery_id) REFERENCES dispatch_delivery (id),
    FOREIGN KEY(job_run_id) REFERENCES job_run (id)
);

CREATE INDEX ix_dispatch_schedule_run_action_due ON dispatch_schedule_run (status, next_action_at);

CREATE UNIQUE INDEX ix_dispatch_schedule_run_delivery_id ON dispatch_schedule_run (delivery_id);

CREATE INDEX ix_dispatch_schedule_run_error_code ON dispatch_schedule_run (error_code);

CREATE INDEX ix_dispatch_schedule_run_id ON dispatch_schedule_run (id);

CREATE INDEX ix_dispatch_schedule_run_job_run_id ON dispatch_schedule_run (job_run_id);

CREATE INDEX ix_dispatch_schedule_run_next_action_at ON dispatch_schedule_run (next_action_at);

CREATE INDEX ix_dispatch_schedule_run_retry_of_run_id ON dispatch_schedule_run (retry_of_run_id);

CREATE INDEX ix_dispatch_schedule_run_retryable ON dispatch_schedule_run (retryable);

CREATE UNIQUE INDEX ix_dispatch_schedule_run_run_token ON dispatch_schedule_run (run_token);

CREATE INDEX ix_dispatch_schedule_run_schedule_id ON dispatch_schedule_run (schedule_id);

CREATE INDEX ix_dispatch_schedule_run_scheduled_for ON dispatch_schedule_run (scheduled_for);

CREATE INDEX ix_dispatch_schedule_run_scheduled_slot_key ON dispatch_schedule_run (scheduled_slot_key);

CREATE INDEX ix_dispatch_schedule_run_status ON dispatch_schedule_run (status);

CREATE INDEX ix_dispatch_schedule_run_trigger_type ON dispatch_schedule_run (trigger_type);

CREATE TABLE financial_metric_quarterly (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    report_date DATE,
    released_at DATE,
    filed_at DATE,
    fiscal_year INTEGER NOT NULL,
    quarter INTEGER NOT NULL,
    period VARCHAR(12) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    market VARCHAR(50),
    revenue FLOAT,
    gross_profit FLOAT,
    operating_income FLOAT,
    net_income FLOAT,
    net_income_attributable_parent FLOAT,
    eps FLOAT,
    total_assets FLOAT,
    total_equity FLOAT,
    parent_equity FLOAT,
    book_value_per_share FLOAT,
    roe FLOAT,
    roa FLOAT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_financial_metric_source_stock_year_quarter UNIQUE (source_id, stock_id, fiscal_year, quarter),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_financial_metric_quarterly_filed_at ON financial_metric_quarterly (filed_at);

CREATE INDEX ix_financial_metric_quarterly_fiscal_year ON financial_metric_quarterly (fiscal_year);

CREATE INDEX ix_financial_metric_quarterly_id ON financial_metric_quarterly (id);

CREATE INDEX ix_financial_metric_quarterly_market ON financial_metric_quarterly (market);

CREATE INDEX ix_financial_metric_quarterly_period ON financial_metric_quarterly (period);

CREATE INDEX ix_financial_metric_quarterly_quarter ON financial_metric_quarterly (quarter);

CREATE INDEX ix_financial_metric_quarterly_raw_result_id ON financial_metric_quarterly (raw_result_id);

CREATE INDEX ix_financial_metric_quarterly_released_at ON financial_metric_quarterly (released_at);

CREATE INDEX ix_financial_metric_quarterly_report_date ON financial_metric_quarterly (report_date);

CREATE INDEX ix_financial_metric_quarterly_source_id ON financial_metric_quarterly (source_id);

CREATE INDEX ix_financial_metric_quarterly_stock_id ON financial_metric_quarterly (stock_id);

CREATE TABLE institutional_trade_daily (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    foreign_investor_buy BIGINT,
    foreign_investor_sell BIGINT,
    foreign_investor_net BIGINT,
    foreign_dealer_buy BIGINT,
    foreign_dealer_sell BIGINT,
    foreign_dealer_net BIGINT,
    investment_trust_buy BIGINT,
    investment_trust_sell BIGINT,
    investment_trust_net BIGINT,
    dealer_self_buy BIGINT,
    dealer_self_sell BIGINT,
    dealer_self_net BIGINT,
    dealer_hedge_buy BIGINT,
    dealer_hedge_sell BIGINT,
    dealer_hedge_net BIGINT,
    dealer_buy BIGINT,
    dealer_sell BIGINT,
    dealer_net BIGINT,
    total_institutional_net BIGINT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_institutional_trade_source_stock_date UNIQUE (source_id, stock_id, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_institutional_trade_daily_id ON institutional_trade_daily (id);

CREATE INDEX ix_institutional_trade_daily_raw_result_id ON institutional_trade_daily (raw_result_id);

CREATE INDEX ix_institutional_trade_daily_source_id ON institutional_trade_daily (source_id);

CREATE INDEX ix_institutional_trade_daily_stock_id ON institutional_trade_daily (stock_id);

CREATE INDEX ix_institutional_trade_daily_trade_date ON institutional_trade_daily (trade_date);

CREATE TABLE jp_bar_evidence (
    id SERIAL NOT NULL,
    observation_id VARCHAR(128) NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    instrument_type VARCHAR(24) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    interval VARCHAR(16) NOT NULL,
    trade_date DATE NOT NULL,
    start_at TIMESTAMP WITH TIME ZONE NOT NULL,
    end_at TIMESTAMP WITH TIME ZONE NOT NULL,
    price_basis VARCHAR(24) NOT NULL,
    available_at TIMESTAMP WITH TIME ZONE NOT NULL,
    raw_result_id INTEGER NOT NULL,
    observation_json TEXT NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_jp_bar_evidence_observation UNIQUE (observation_id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_jp_bar_evidence_read ON jp_bar_evidence (symbol, venue, interval, trade_date, available_at);

CREATE TABLE kr_bar_evidence (
    id SERIAL NOT NULL,
    observation_id VARCHAR(128) NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    venue VARCHAR(32) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    interval VARCHAR(16) NOT NULL,
    trade_date DATE NOT NULL,
    available_at TIMESTAMP WITH TIME ZONE NOT NULL,
    raw_result_id INTEGER NOT NULL,
    observation_json TEXT NOT NULL,
    observation_hash VARCHAR(64) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_kr_bar_evidence_observation UNIQUE (observation_id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_kr_bar_evidence_read ON kr_bar_evidence (symbol, venue, interval, trade_date, available_at);

CREATE TABLE margin_trading_daily (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    margin_buy BIGINT,
    margin_sell BIGINT,
    margin_cash_repayment BIGINT,
    margin_previous_balance BIGINT,
    margin_today_balance BIGINT,
    margin_next_limit BIGINT,
    short_covering BIGINT,
    short_sale BIGINT,
    short_stock_repayment BIGINT,
    short_previous_balance BIGINT,
    short_today_balance BIGINT,
    short_next_limit BIGINT,
    "offset" BIGINT,
    note TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_margin_trading_source_stock_date UNIQUE (source_id, stock_id, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_margin_trading_daily_id ON margin_trading_daily (id);

CREATE INDEX ix_margin_trading_daily_raw_result_id ON margin_trading_daily (raw_result_id);

CREATE INDEX ix_margin_trading_daily_source_id ON margin_trading_daily (source_id);

CREATE INDEX ix_margin_trading_daily_stock_id ON margin_trading_daily (stock_id);

CREATE INDEX ix_margin_trading_daily_trade_date ON margin_trading_daily (trade_date);

CREATE TABLE market_daily_price (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    trade_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    canonical_market VARCHAR(20),
    venue VARCHAR(20),
    instrument_type VARCHAR(32),
    trade_volume BIGINT,
    trade_value BIGINT,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    price_change FLOAT,
    transaction_count BIGINT,
    authority VARCHAR(32),
    finalization VARCHAR(32),
    official BOOLEAN,
    release_status VARCHAR(32),
    reconciliation_status VARCHAR(32),
    derivation_kind VARCHAR(96),
    aggregation_version VARCHAR(96),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_daily_source_stock_date UNIQUE (source_id, stock_id, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_market_daily_price_authority ON market_daily_price (authority);

CREATE INDEX ix_market_daily_price_canonical_market ON market_daily_price (canonical_market);

CREATE INDEX ix_market_daily_price_finalization ON market_daily_price (finalization);

CREATE INDEX ix_market_daily_price_id ON market_daily_price (id);

CREATE INDEX ix_market_daily_price_instrument_type ON market_daily_price (instrument_type);

CREATE INDEX ix_market_daily_price_official ON market_daily_price (official);

CREATE INDEX ix_market_daily_price_raw_result_id ON market_daily_price (raw_result_id);

CREATE INDEX ix_market_daily_price_reconciliation_status ON market_daily_price (reconciliation_status);

CREATE INDEX ix_market_daily_price_release_status ON market_daily_price (release_status);

CREATE INDEX ix_market_daily_price_source_id ON market_daily_price (source_id);

CREATE INDEX ix_market_daily_price_stock_id ON market_daily_price (stock_id);

CREATE INDEX ix_market_daily_price_trade_date ON market_daily_price (trade_date);

CREATE INDEX ix_market_daily_price_venue ON market_daily_price (venue);

CREATE INDEX ix_market_daily_stock_date_read ON market_daily_price (stock_id, trade_date);

CREATE INDEX ix_market_daily_tw_contribution_read ON market_daily_price (trade_date, venue, instrument_type, stock_id, source_id);

CREATE UNIQUE INDEX uq_market_daily_tw_canonical_candidate ON market_daily_price (source_id, canonical_market, venue, instrument_type, stock_id, trade_date) WHERE canonical_market IS NOT NULL;

CREATE TABLE market_index_daily_stat (
    id SERIAL NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    market VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    source_id INTEGER,
    raw_result_id INTEGER,
    trade_volume BIGINT,
    trade_value BIGINT,
    transaction_count BIGINT,
    close_value FLOAT,
    price_change FLOAT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_index_daily_stat_index_date UNIQUE (index_id, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_market_index_daily_stat_id ON market_index_daily_stat (id);

CREATE INDEX ix_market_index_daily_stat_index_id ON market_index_daily_stat (index_id);

CREATE INDEX ix_market_index_daily_stat_market ON market_index_daily_stat (market);

CREATE INDEX ix_market_index_daily_stat_raw_result_id ON market_index_daily_stat (raw_result_id);

CREATE INDEX ix_market_index_daily_stat_source ON market_index_daily_stat (source);

CREATE INDEX ix_market_index_daily_stat_source_id ON market_index_daily_stat (source_id);

CREATE INDEX ix_market_index_daily_stat_trade_date ON market_index_daily_stat (trade_date);

CREATE TABLE market_intraday_bar_lineage (
    id SERIAL NOT NULL,
    bar_id INTEGER NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    provider VARCHAR(60) NOT NULL,
    source VARCHAR(120) NOT NULL,
    authority VARCHAR(30) NOT NULL,
    raw_contract_version VARCHAR(128) NOT NULL,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    finalization VARCHAR(30) NOT NULL,
    source_interval VARCHAR(16) NOT NULL,
    provider_timeframe VARCHAR(32),
    calculation_version VARCHAR(64),
    component_raw_result_ids_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_intraday_bar_lineage_bar_id UNIQUE (bar_id),
    FOREIGN KEY(bar_id) REFERENCES market_intraday_bar (id) ON DELETE CASCADE,
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_market_intraday_bar_lineage_bar_id ON market_intraday_bar_lineage (bar_id);

CREATE INDEX ix_market_intraday_bar_lineage_event_at ON market_intraday_bar_lineage (event_at);

CREATE INDEX ix_market_intraday_bar_lineage_fetched_at ON market_intraday_bar_lineage (fetched_at);

CREATE INDEX ix_market_intraday_bar_lineage_id ON market_intraday_bar_lineage (id);

CREATE INDEX ix_market_intraday_bar_lineage_provider ON market_intraday_bar_lineage (provider);

CREATE INDEX ix_market_intraday_bar_lineage_raw_result_id ON market_intraday_bar_lineage (raw_result_id);

CREATE INDEX ix_market_intraday_bar_lineage_source ON market_intraday_bar_lineage (source);

CREATE INDEX ix_market_intraday_bar_lineage_source_id ON market_intraday_bar_lineage (source_id);

CREATE TABLE monthly_revenue (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    report_date DATE,
    period DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    market VARCHAR(50),
    industry VARCHAR(120),
    monthly_revenue BIGINT,
    previous_month_revenue BIGINT,
    previous_year_month_revenue BIGINT,
    month_over_month_pct FLOAT,
    year_over_year_pct FLOAT,
    cumulative_revenue BIGINT,
    previous_year_cumulative_revenue BIGINT,
    cumulative_year_over_year_pct FLOAT,
    note TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_monthly_revenue_source_stock_period UNIQUE (source_id, stock_id, period),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_monthly_revenue_id ON monthly_revenue (id);

CREATE INDEX ix_monthly_revenue_industry ON monthly_revenue (industry);

CREATE INDEX ix_monthly_revenue_market ON monthly_revenue (market);

CREATE INDEX ix_monthly_revenue_period ON monthly_revenue (period);

CREATE INDEX ix_monthly_revenue_raw_result_id ON monthly_revenue (raw_result_id);

CREATE INDEX ix_monthly_revenue_report_date ON monthly_revenue (report_date);

CREATE INDEX ix_monthly_revenue_source_id ON monthly_revenue (source_id);

CREATE INDEX ix_monthly_revenue_stock_id ON monthly_revenue (stock_id);

CREATE TABLE provider_event (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    provider VARCHAR(80) NOT NULL,
    resource VARCHAR(120) NOT NULL,
    target VARCHAR(160) NOT NULL,
    status VARCHAR(40) NOT NULL,
    severity VARCHAR(30) NOT NULL,
    event_type VARCHAR(60) NOT NULL,
    event_time TIMESTAMP WITH TIME ZONE NOT NULL,
    observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    http_status_code INTEGER,
    rate_limited BOOLEAN NOT NULL,
    retry_after_seconds INTEGER,
    duration_ms INTEGER,
    source_url TEXT,
    message TEXT,
    error_message TEXT,
    detail_json TEXT,
    job_run_id INTEGER,
    fetch_log_id INTEGER,
    raw_result_id INTEGER,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(job_run_id) REFERENCES job_run (id),
    FOREIGN KEY(fetch_log_id) REFERENCES fetch_log (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_provider_event_event_time ON provider_event (event_time);

CREATE INDEX ix_provider_event_event_type ON provider_event (event_type);

CREATE INDEX ix_provider_event_fetch_log_id ON provider_event (fetch_log_id);

CREATE INDEX ix_provider_event_http_status_code ON provider_event (http_status_code);

CREATE INDEX ix_provider_event_id ON provider_event (id);

CREATE INDEX ix_provider_event_job_run_id ON provider_event (job_run_id);

CREATE INDEX ix_provider_event_market ON provider_event (market);

CREATE INDEX ix_provider_event_market_resource_provider_target_time ON provider_event (market, resource, provider, target, event_time, id);

CREATE INDEX ix_provider_event_market_resource_target_time ON provider_event (market, resource, target, event_time, id);

CREATE INDEX ix_provider_event_observed_at ON provider_event (observed_at);

CREATE INDEX ix_provider_event_provider ON provider_event (provider);

CREATE INDEX ix_provider_event_rate_limited ON provider_event (rate_limited);

CREATE INDEX ix_provider_event_raw_result_id ON provider_event (raw_result_id);

CREATE INDEX ix_provider_event_resource ON provider_event (resource);

CREATE INDEX ix_provider_event_severity ON provider_event (severity);

CREATE INDEX ix_provider_event_status ON provider_event (status);

CREATE INDEX ix_provider_event_target ON provider_event (target);

CREATE TABLE radar_evaluation_event_link (
    id SERIAL NOT NULL,
    evaluation_id INTEGER NOT NULL,
    signal_event_id INTEGER NOT NULL,
    relation VARCHAR(30) NOT NULL,
    contribution_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_evaluation_event_link UNIQUE (evaluation_id, signal_event_id),
    FOREIGN KEY(evaluation_id) REFERENCES radar_rule_evaluation (id),
    FOREIGN KEY(signal_event_id) REFERENCES radar_signal_event (id)
);

CREATE INDEX ix_radar_evaluation_event_link_evaluation_id ON radar_evaluation_event_link (evaluation_id);

CREATE INDEX ix_radar_evaluation_event_link_id ON radar_evaluation_event_link (id);

CREATE INDEX ix_radar_evaluation_event_link_relation ON radar_evaluation_event_link (relation);

CREATE INDEX ix_radar_evaluation_event_link_signal_event_id ON radar_evaluation_event_link (signal_event_id);

CREATE TABLE radar_outcome_path (
    id SERIAL NOT NULL,
    evaluation_id INTEGER NOT NULL,
    signal_event_id INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    signal_trade_date DATE NOT NULL,
    horizon_trading_days INTEGER NOT NULL,
    horizon_end_trade_date DATE,
    outcome_contract_version VARCHAR(80) NOT NULL,
    outcome_config_hash VARCHAR(64) NOT NULL,
    status VARCHAR(30) NOT NULL,
    summary_state VARCHAR(40) NOT NULL,
    direction INTEGER NOT NULL,
    reference_direction INTEGER NOT NULL,
    reference_price FLOAT,
    reference_price_type VARCHAR(40) NOT NULL,
    entry_proxy_price FLOAT,
    entry_proxy_price_type VARCHAR(40),
    entry_proxy_trade_date DATE,
    signal_atr FLOAT,
    path_open_price FLOAT,
    path_high_price FLOAT,
    path_low_price FLOAT,
    path_close_price FLOAT,
    path_volume BIGINT,
    signal_open_gap_pct FLOAT,
    signal_close_return_pct FLOAT,
    signal_mfe_pct FLOAT,
    signal_mae_pct FLOAT,
    entry_close_return_pct FLOAT,
    entry_mfe_pct FLOAT,
    entry_mae_pct FLOAT,
    close_r FLOAT,
    mfe_r FLOAT,
    mae_r FLOAT,
    intraday_triggered BOOLEAN NOT NULL,
    close_confirmed BOOLEAN NOT NULL,
    adverse_triggered BOOLEAN NOT NULL,
    reversed BOOLEAN NOT NULL,
    whipsaw BOOLEAN NOT NULL,
    invalidated BOOLEAN NOT NULL,
    return_basis VARCHAR(40) NOT NULL,
    corporate_action_status VARCHAR(30) NOT NULL,
    corporate_actions_json TEXT NOT NULL,
    outcome_source VARCHAR(80),
    outcome_quality VARCHAR(30) NOT NULL,
    path_order_quality VARCHAR(30) NOT NULL,
    tradability_status VARCHAR(30) NOT NULL,
    limitations_json TEXT NOT NULL,
    raw_path_json TEXT NOT NULL,
    evaluated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_outcome_path_evaluation_contract_horizon UNIQUE (evaluation_id, outcome_contract_version, outcome_config_hash, horizon_trading_days),
    FOREIGN KEY(evaluation_id) REFERENCES radar_rule_evaluation (id),
    FOREIGN KEY(signal_event_id) REFERENCES radar_signal_event (id)
);

CREATE INDEX ix_radar_outcome_path_adverse_triggered ON radar_outcome_path (adverse_triggered);

CREATE INDEX ix_radar_outcome_path_close_confirmed ON radar_outcome_path (close_confirmed);

CREATE INDEX ix_radar_outcome_path_corporate_action_status ON radar_outcome_path (corporate_action_status);

CREATE INDEX ix_radar_outcome_path_direction ON radar_outcome_path (direction);

CREATE INDEX ix_radar_outcome_path_evaluated_at ON radar_outcome_path (evaluated_at);

CREATE INDEX ix_radar_outcome_path_evaluation_id ON radar_outcome_path (evaluation_id);

CREATE INDEX ix_radar_outcome_path_horizon_end_trade_date ON radar_outcome_path (horizon_end_trade_date);

CREATE INDEX ix_radar_outcome_path_horizon_trading_days ON radar_outcome_path (horizon_trading_days);

CREATE INDEX ix_radar_outcome_path_id ON radar_outcome_path (id);

CREATE INDEX ix_radar_outcome_path_intraday_triggered ON radar_outcome_path (intraday_triggered);

CREATE INDEX ix_radar_outcome_path_invalidated ON radar_outcome_path (invalidated);

CREATE INDEX ix_radar_outcome_path_outcome_config_hash ON radar_outcome_path (outcome_config_hash);

CREATE INDEX ix_radar_outcome_path_outcome_contract_version ON radar_outcome_path (outcome_contract_version);

CREATE INDEX ix_radar_outcome_path_outcome_quality ON radar_outcome_path (outcome_quality);

CREATE INDEX ix_radar_outcome_path_outcome_source ON radar_outcome_path (outcome_source);

CREATE INDEX ix_radar_outcome_path_path_order_quality ON radar_outcome_path (path_order_quality);

CREATE INDEX ix_radar_outcome_path_reference_direction ON radar_outcome_path (reference_direction);

CREATE INDEX ix_radar_outcome_path_return_basis ON radar_outcome_path (return_basis);

CREATE INDEX ix_radar_outcome_path_reversed ON radar_outcome_path (reversed);

CREATE INDEX ix_radar_outcome_path_signal_event_id ON radar_outcome_path (signal_event_id);

CREATE INDEX ix_radar_outcome_path_signal_trade_date ON radar_outcome_path (signal_trade_date);

CREATE INDEX ix_radar_outcome_path_status ON radar_outcome_path (status);

CREATE INDEX ix_radar_outcome_path_stock_id ON radar_outcome_path (stock_id);

CREATE INDEX ix_radar_outcome_path_summary_state ON radar_outcome_path (summary_state);

CREATE INDEX ix_radar_outcome_path_tradability_status ON radar_outcome_path (tradability_status);

CREATE INDEX ix_radar_outcome_path_whipsaw ON radar_outcome_path (whipsaw);

CREATE TABLE radar_watchlist_projection (
    id SERIAL NOT NULL,
    evaluation_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    snapshot_run_id INTEGER,
    snapshot_item_id INTEGER,
    mode VARCHAR(40) NOT NULL,
    snapshot_date DATE NOT NULL,
    rank INTEGER NOT NULL,
    rank_percentile FLOAT,
    selected BOOLEAN NOT NULL,
    projection_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_watchlist_projection_scope UNIQUE (evaluation_id, group_id, mode, snapshot_date),
    FOREIGN KEY(evaluation_id) REFERENCES radar_rule_evaluation (id),
    FOREIGN KEY(group_id) REFERENCES watchlist_group (id),
    FOREIGN KEY(snapshot_run_id) REFERENCES watchlist_radar_snapshot_run (id),
    FOREIGN KEY(snapshot_item_id) REFERENCES watchlist_radar_snapshot_item (id)
);

CREATE INDEX ix_radar_watchlist_projection_evaluation_id ON radar_watchlist_projection (evaluation_id);

CREATE INDEX ix_radar_watchlist_projection_group_id ON radar_watchlist_projection (group_id);

CREATE INDEX ix_radar_watchlist_projection_id ON radar_watchlist_projection (id);

CREATE INDEX ix_radar_watchlist_projection_mode ON radar_watchlist_projection (mode);

CREATE INDEX ix_radar_watchlist_projection_rank ON radar_watchlist_projection (rank);

CREATE INDEX ix_radar_watchlist_projection_selected ON radar_watchlist_projection (selected);

CREATE INDEX ix_radar_watchlist_projection_snapshot_date ON radar_watchlist_projection (snapshot_date);

CREATE INDEX ix_radar_watchlist_projection_snapshot_item_id ON radar_watchlist_projection (snapshot_item_id);

CREATE INDEX ix_radar_watchlist_projection_snapshot_run_id ON radar_watchlist_projection (snapshot_run_id);

CREATE TABLE shareholding_distribution_weekly (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    data_date DATE NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    holding_level VARCHAR(20) NOT NULL,
    holding_level_order INTEGER,
    holder_count BIGINT,
    share_count BIGINT,
    share_ratio FLOAT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_shareholding_source_stock_date_level UNIQUE (source_id, stock_id, data_date, holding_level),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_shareholding_distribution_weekly_data_date ON shareholding_distribution_weekly (data_date);

CREATE INDEX ix_shareholding_distribution_weekly_holding_level ON shareholding_distribution_weekly (holding_level);

CREATE INDEX ix_shareholding_distribution_weekly_id ON shareholding_distribution_weekly (id);

CREATE INDEX ix_shareholding_distribution_weekly_raw_result_id ON shareholding_distribution_weekly (raw_result_id);

CREATE INDEX ix_shareholding_distribution_weekly_source_id ON shareholding_distribution_weekly (source_id);

CREATE INDEX ix_shareholding_distribution_weekly_stock_id ON shareholding_distribution_weekly (stock_id);

CREATE TABLE stock_profile (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    report_date DATE,
    stock_id VARCHAR(20) NOT NULL,
    company_name VARCHAR(160),
    short_name VARCHAR(120),
    market VARCHAR(50) NOT NULL,
    industry VARCHAR(120),
    listed_date DATE,
    established_date DATE,
    paid_in_capital BIGINT,
    issued_shares BIGINT,
    private_placement_shares BIGINT,
    preferred_shares BIGINT,
    chairman VARCHAR(120),
    general_manager VARCHAR(120),
    spokesman VARCHAR(120),
    spokesman_title VARCHAR(120),
    phone VARCHAR(80),
    address TEXT,
    website TEXT,
    email VARCHAR(160),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_stock_profile_stock_id UNIQUE (stock_id),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_stock_profile_id ON stock_profile (id);

CREATE INDEX ix_stock_profile_industry ON stock_profile (industry);

CREATE INDEX ix_stock_profile_market ON stock_profile (market);

CREATE INDEX ix_stock_profile_raw_result_id ON stock_profile (raw_result_id);

CREATE INDEX ix_stock_profile_report_date ON stock_profile (report_date);

CREATE INDEX ix_stock_profile_short_name ON stock_profile (short_name);

CREATE INDEX ix_stock_profile_source_id ON stock_profile (source_id);

CREATE UNIQUE INDEX ix_stock_profile_stock_id ON stock_profile (stock_id);

CREATE TABLE taiwan_current_breadth_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(80) NOT NULL,
    source VARCHAR(120) NOT NULL,
    authority VARCHAR(40) NOT NULL,
    raw_contract_version VARCHAR(96) NOT NULL,
    venue VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    session VARCHAR(40) NOT NULL,
    scope VARCHAR(64) NOT NULL,
    universe_source VARCHAR(192) NOT NULL,
    universe_count INTEGER NOT NULL,
    advance_count INTEGER NOT NULL,
    decline_count INTEGER NOT NULL,
    unchanged_count INTEGER NOT NULL,
    received_unclassified_count INTEGER NOT NULL,
    not_received_count INTEGER NOT NULL,
    price_states_json TEXT,
    limits_json TEXT,
    classification_diagnostics_json TEXT,
    trade_value BIGINT,
    currency VARCHAR(3),
    observation_state VARCHAR(24) NOT NULL,
    price_semantics VARCHAR(64) NOT NULL,
    official BOOLEAN NOT NULL,
    provisional BOOLEAN NOT NULL,
    decision_usable BOOLEAN NOT NULL,
    limitations_json TEXT,
    auction_observation_json TEXT,
    acquisition_diagnostics_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_current_breadth_provider_source_event UNIQUE (provider, source, venue, event_at),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_current_breadth_snapshot_authority ON taiwan_current_breadth_snapshot (authority);

CREATE INDEX ix_taiwan_current_breadth_snapshot_event_at ON taiwan_current_breadth_snapshot (event_at);

CREATE INDEX ix_taiwan_current_breadth_snapshot_fetched_at ON taiwan_current_breadth_snapshot (fetched_at);

CREATE INDEX ix_taiwan_current_breadth_snapshot_id ON taiwan_current_breadth_snapshot (id);

CREATE INDEX ix_taiwan_current_breadth_snapshot_observation_state ON taiwan_current_breadth_snapshot (observation_state);

CREATE INDEX ix_taiwan_current_breadth_snapshot_provider ON taiwan_current_breadth_snapshot (provider);

CREATE INDEX ix_taiwan_current_breadth_snapshot_raw_result_id ON taiwan_current_breadth_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_current_breadth_snapshot_received_at ON taiwan_current_breadth_snapshot (received_at);

CREATE INDEX ix_taiwan_current_breadth_snapshot_scope ON taiwan_current_breadth_snapshot (scope);

CREATE INDEX ix_taiwan_current_breadth_snapshot_session ON taiwan_current_breadth_snapshot (session);

CREATE INDEX ix_taiwan_current_breadth_snapshot_source ON taiwan_current_breadth_snapshot (source);

CREATE INDEX ix_taiwan_current_breadth_snapshot_source_id ON taiwan_current_breadth_snapshot (source_id);

CREATE INDEX ix_taiwan_current_breadth_snapshot_trade_date ON taiwan_current_breadth_snapshot (trade_date);

CREATE INDEX ix_taiwan_current_breadth_snapshot_venue ON taiwan_current_breadth_snapshot (venue);

CREATE INDEX ix_tw_current_breadth_scope_provider_latest ON taiwan_current_breadth_snapshot (venue, provider, event_at DESC, id DESC, trade_date);

CREATE TABLE taiwan_current_index_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(80) NOT NULL,
    source VARCHAR(120) NOT NULL,
    authority VARCHAR(40) NOT NULL,
    raw_contract_version VARCHAR(96) NOT NULL,
    index_id VARCHAR(20) NOT NULL,
    venue VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    session VARCHAR(40) NOT NULL,
    close_value FLOAT NOT NULL,
    price_change FLOAT NOT NULL,
    previous_close_reference_json TEXT,
    trade_volume BIGINT,
    trade_volume_unit VARCHAR(24),
    trade_value BIGINT,
    currency VARCHAR(3),
    transaction_count BIGINT,
    observation_state VARCHAR(24) NOT NULL,
    value_semantics VARCHAR(64) NOT NULL,
    finalization VARCHAR(24) NOT NULL,
    official BOOLEAN NOT NULL,
    provisional BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_current_index_provider_source_event UNIQUE (provider, source, index_id, event_at),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_current_index_snapshot_authority ON taiwan_current_index_snapshot (authority);

CREATE INDEX ix_taiwan_current_index_snapshot_event_at ON taiwan_current_index_snapshot (event_at);

CREATE INDEX ix_taiwan_current_index_snapshot_fetched_at ON taiwan_current_index_snapshot (fetched_at);

CREATE INDEX ix_taiwan_current_index_snapshot_finalization ON taiwan_current_index_snapshot (finalization);

CREATE INDEX ix_taiwan_current_index_snapshot_id ON taiwan_current_index_snapshot (id);

CREATE INDEX ix_taiwan_current_index_snapshot_index_id ON taiwan_current_index_snapshot (index_id);

CREATE INDEX ix_taiwan_current_index_snapshot_observation_state ON taiwan_current_index_snapshot (observation_state);

CREATE INDEX ix_taiwan_current_index_snapshot_provider ON taiwan_current_index_snapshot (provider);

CREATE INDEX ix_taiwan_current_index_snapshot_raw_result_id ON taiwan_current_index_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_current_index_snapshot_received_at ON taiwan_current_index_snapshot (received_at);

CREATE INDEX ix_taiwan_current_index_snapshot_session ON taiwan_current_index_snapshot (session);

CREATE INDEX ix_taiwan_current_index_snapshot_source ON taiwan_current_index_snapshot (source);

CREATE INDEX ix_taiwan_current_index_snapshot_source_id ON taiwan_current_index_snapshot (source_id);

CREATE INDEX ix_taiwan_current_index_snapshot_trade_date ON taiwan_current_index_snapshot (trade_date);

CREATE INDEX ix_taiwan_current_index_snapshot_venue ON taiwan_current_index_snapshot (venue);

CREATE INDEX ix_tw_current_index_scope_provider_latest ON taiwan_current_index_snapshot (index_id, provider, event_at DESC, id DESC, trade_date);

CREATE TABLE taiwan_issued_shares_daily (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    issued_shares BIGINT NOT NULL,
    authority VARCHAR(32) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_issued_shares_market_stock_date UNIQUE (market, stock_id, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_issued_shares_daily_authority ON taiwan_issued_shares_daily (authority);

CREATE INDEX ix_taiwan_issued_shares_daily_id ON taiwan_issued_shares_daily (id);

CREATE INDEX ix_taiwan_issued_shares_daily_market ON taiwan_issued_shares_daily (market);

CREATE INDEX ix_taiwan_issued_shares_daily_raw_result_id ON taiwan_issued_shares_daily (raw_result_id);

CREATE INDEX ix_taiwan_issued_shares_daily_source_id ON taiwan_issued_shares_daily (source_id);

CREATE INDEX ix_taiwan_issued_shares_daily_stock_id ON taiwan_issued_shares_daily (stock_id);

CREATE INDEX ix_taiwan_issued_shares_daily_trade_date ON taiwan_issued_shares_daily (trade_date);

CREATE INDEX ix_tw_issued_shares_market_date_stock ON taiwan_issued_shares_daily (market, trade_date, stock_id);

CREATE TABLE taiwan_market_index_directory_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(80) NOT NULL,
    source VARCHAR(120) NOT NULL,
    authority VARCHAR(40) NOT NULL,
    raw_contract_version VARCHAR(96) NOT NULL,
    market VARCHAR(20) NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    content_hash VARCHAR(128) NOT NULL,
    item_count INTEGER NOT NULL,
    observation_state VARCHAR(24) NOT NULL,
    limitations_json TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_authority ON taiwan_market_index_directory_snapshot (authority);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_content_hash ON taiwan_market_index_directory_snapshot (content_hash);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_fetched_at ON taiwan_market_index_directory_snapshot (fetched_at);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_id ON taiwan_market_index_directory_snapshot (id);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_market ON taiwan_market_index_directory_snapshot (market);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_observation_state ON taiwan_market_index_directory_snapshot (observation_state);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_provider ON taiwan_market_index_directory_snapshot (provider);

CREATE UNIQUE INDEX ix_taiwan_market_index_directory_snapshot_raw_result_id ON taiwan_market_index_directory_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_source ON taiwan_market_index_directory_snapshot (source);

CREATE INDEX ix_taiwan_market_index_directory_snapshot_source_id ON taiwan_market_index_directory_snapshot (source_id);

CREATE TABLE taiwan_published_breadth_snapshot (
    id SERIAL NOT NULL,
    venue VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    raw_result_id INTEGER NOT NULL,
    payload_json TEXT,
    error_code VARCHAR(120),
    PRIMARY KEY (id),
    UNIQUE (raw_result_id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_tw_published_breadth_date ON taiwan_published_breadth_snapshot (venue, trade_date, raw_result_id);

CREATE TABLE taiwan_stock_auction_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(60) NOT NULL,
    source VARCHAR(120) NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    trade_date DATE NOT NULL,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    market_session VARCHAR(40) NOT NULL,
    observation_state VARCHAR(30) NOT NULL,
    auction_type VARCHAR(30) NOT NULL,
    indicative_price NUMERIC(24, 8),
    indicative_quantity_value NUMERIC(28, 8),
    indicative_quantity_unit VARCHAR(30),
    indicative_original_value NUMERIC(28, 8),
    indicative_original_unit VARCHAR(30),
    indicative_scale NUMERIC(28, 8),
    best_bid_price NUMERIC(24, 8),
    best_bid_level INTEGER,
    best_bid_quantity_value NUMERIC(28, 8),
    best_bid_quantity_unit VARCHAR(30),
    best_bid_price_state VARCHAR(30),
    best_ask_price NUMERIC(24, 8),
    best_ask_level INTEGER,
    best_ask_quantity_value NUMERIC(28, 8),
    best_ask_quantity_unit VARCHAR(30),
    best_ask_price_state VARCHAR(30),
    provisional BOOLEAN NOT NULL,
    raw_contract_version VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_stock_auction_provider_stock_time_type UNIQUE (provider, stock_id, event_at, auction_type),
    CONSTRAINT ck_tw_stock_auction_provisional CHECK (provisional = true),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_stock_auction_snapshot_auction_type ON taiwan_stock_auction_snapshot (auction_type);

CREATE INDEX ix_taiwan_stock_auction_snapshot_event_at ON taiwan_stock_auction_snapshot (event_at);

CREATE INDEX ix_taiwan_stock_auction_snapshot_fetched_at ON taiwan_stock_auction_snapshot (fetched_at);

CREATE INDEX ix_taiwan_stock_auction_snapshot_id ON taiwan_stock_auction_snapshot (id);

CREATE INDEX ix_taiwan_stock_auction_snapshot_market ON taiwan_stock_auction_snapshot (market);

CREATE INDEX ix_taiwan_stock_auction_snapshot_market_session ON taiwan_stock_auction_snapshot (market_session);

CREATE INDEX ix_taiwan_stock_auction_snapshot_provider ON taiwan_stock_auction_snapshot (provider);

CREATE INDEX ix_taiwan_stock_auction_snapshot_raw_result_id ON taiwan_stock_auction_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_stock_auction_snapshot_received_at ON taiwan_stock_auction_snapshot (received_at);

CREATE INDEX ix_taiwan_stock_auction_snapshot_source ON taiwan_stock_auction_snapshot (source);

CREATE INDEX ix_taiwan_stock_auction_snapshot_source_id ON taiwan_stock_auction_snapshot (source_id);

CREATE INDEX ix_taiwan_stock_auction_snapshot_stock_id ON taiwan_stock_auction_snapshot (stock_id);

CREATE INDEX ix_taiwan_stock_auction_snapshot_trade_date ON taiwan_stock_auction_snapshot (trade_date);

CREATE TABLE taiwan_stock_depth_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(60) NOT NULL,
    source VARCHAR(120) NOT NULL,
    market VARCHAR(20) NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    market_session VARCHAR(40) NOT NULL,
    observation_state VARCHAR(30) NOT NULL,
    depth_capability VARCHAR(30) NOT NULL,
    raw_contract_version VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_stock_depth_provider_stock_time UNIQUE (provider, stock_id, event_at),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_stock_depth_snapshot_event_at ON taiwan_stock_depth_snapshot (event_at);

CREATE INDEX ix_taiwan_stock_depth_snapshot_fetched_at ON taiwan_stock_depth_snapshot (fetched_at);

CREATE INDEX ix_taiwan_stock_depth_snapshot_id ON taiwan_stock_depth_snapshot (id);

CREATE INDEX ix_taiwan_stock_depth_snapshot_market ON taiwan_stock_depth_snapshot (market);

CREATE INDEX ix_taiwan_stock_depth_snapshot_market_session ON taiwan_stock_depth_snapshot (market_session);

CREATE INDEX ix_taiwan_stock_depth_snapshot_provider ON taiwan_stock_depth_snapshot (provider);

CREATE INDEX ix_taiwan_stock_depth_snapshot_raw_result_id ON taiwan_stock_depth_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_stock_depth_snapshot_received_at ON taiwan_stock_depth_snapshot (received_at);

CREATE INDEX ix_taiwan_stock_depth_snapshot_source ON taiwan_stock_depth_snapshot (source);

CREATE INDEX ix_taiwan_stock_depth_snapshot_source_id ON taiwan_stock_depth_snapshot (source_id);

CREATE INDEX ix_taiwan_stock_depth_snapshot_stock_id ON taiwan_stock_depth_snapshot (stock_id);

CREATE TABLE taiwan_stock_quote_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER,
    raw_result_id INTEGER,
    provider VARCHAR(60) NOT NULL,
    market VARCHAR(20),
    stock_id VARCHAR(20) NOT NULL,
    stock_name VARCHAR(120),
    exchange_channel VARCHAR(40),
    session_phase VARCHAR(40) NOT NULL,
    trade_date DATE,
    quote_time TIMESTAMP WITH TIME ZONE NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    last_price FLOAT,
    previous_close FLOAT,
    change FLOAT,
    change_pct FLOAT,
    total_volume_lots BIGINT,
    last_trade_volume_lots BIGINT,
    best_bid_price FLOAT,
    best_bid_size_lots BIGINT,
    best_ask_price FLOAT,
    best_ask_size_lots BIGINT,
    bid_total_size_lots BIGINT,
    ask_total_size_lots BIGINT,
    spread FLOAT,
    spread_pct FLOAT,
    bid_levels_json TEXT,
    ask_levels_json TEXT,
    source VARCHAR(120) NOT NULL,
    source_url TEXT,
    raw_payload_json TEXT,
    received_at TIMESTAMP WITH TIME ZONE,
    observation_state VARCHAR(30),
    market_session VARCHAR(40),
    trade_state VARCHAR(40),
    raw_contract_version VARCHAR(64),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_stock_quote_provider_stock_time UNIQUE (provider, stock_id, quote_time),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_taiwan_stock_quote_snapshot_exchange_channel ON taiwan_stock_quote_snapshot (exchange_channel);

CREATE INDEX ix_taiwan_stock_quote_snapshot_fetched_at ON taiwan_stock_quote_snapshot (fetched_at);

CREATE INDEX ix_taiwan_stock_quote_snapshot_id ON taiwan_stock_quote_snapshot (id);

CREATE INDEX ix_taiwan_stock_quote_snapshot_market ON taiwan_stock_quote_snapshot (market);

CREATE INDEX ix_taiwan_stock_quote_snapshot_provider ON taiwan_stock_quote_snapshot (provider);

CREATE INDEX ix_taiwan_stock_quote_snapshot_quote_time ON taiwan_stock_quote_snapshot (quote_time);

CREATE INDEX ix_taiwan_stock_quote_snapshot_raw_result_id ON taiwan_stock_quote_snapshot (raw_result_id);

CREATE INDEX ix_taiwan_stock_quote_snapshot_received_at ON taiwan_stock_quote_snapshot (received_at);

CREATE INDEX ix_taiwan_stock_quote_snapshot_session_phase ON taiwan_stock_quote_snapshot (session_phase);

CREATE INDEX ix_taiwan_stock_quote_snapshot_source ON taiwan_stock_quote_snapshot (source);

CREATE INDEX ix_taiwan_stock_quote_snapshot_source_id ON taiwan_stock_quote_snapshot (source_id);

CREATE INDEX ix_taiwan_stock_quote_snapshot_stock_id ON taiwan_stock_quote_snapshot (stock_id);

CREATE INDEX ix_taiwan_stock_quote_snapshot_trade_date ON taiwan_stock_quote_snapshot (trade_date);

CREATE TABLE tw_financial_basis_assessment (
    id SERIAL NOT NULL,
    raw_result_id INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    normalization_mode VARCHAR(30) NOT NULL,
    assessment_type VARCHAR(60) NOT NULL,
    outcome VARCHAR(20) NOT NULL,
    effective_date DATE NOT NULL,
    issue_code VARCHAR(120) NOT NULL,
    rationale TEXT NOT NULL,
    resolution_requirements_json TEXT NOT NULL,
    evidence_package_hash VARCHAR(64) NOT NULL,
    evidence_json TEXT NOT NULL,
    known_at TIMESTAMP WITH TIME ZONE NOT NULL,
    reviewed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    reviewed_by VARCHAR(160) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_basis_assessment_evidence UNIQUE (stock_id, normalization_mode, assessment_type, evidence_package_hash),
    CONSTRAINT ck_tw_financial_basis_assessment_mode CHECK (normalization_mode IN ('current_comparable', 'as_reported_as_of')),
    CONSTRAINT ck_tw_financial_basis_assessment_outcome CHECK (outcome IN ('blocked', 'resolved', 'revoked')),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_tw_financial_basis_assessment_active ON tw_financial_basis_assessment (stock_id, normalization_mode, assessment_type, reviewed_at);

CREATE INDEX ix_tw_financial_basis_assessment_assessment_type ON tw_financial_basis_assessment (assessment_type);

CREATE INDEX ix_tw_financial_basis_assessment_effective_date ON tw_financial_basis_assessment (effective_date);

CREATE INDEX ix_tw_financial_basis_assessment_evidence_package_hash ON tw_financial_basis_assessment (evidence_package_hash);

CREATE INDEX ix_tw_financial_basis_assessment_id ON tw_financial_basis_assessment (id);

CREATE INDEX ix_tw_financial_basis_assessment_issue_code ON tw_financial_basis_assessment (issue_code);

CREATE INDEX ix_tw_financial_basis_assessment_known_at ON tw_financial_basis_assessment (known_at);

CREATE INDEX ix_tw_financial_basis_assessment_normalization_mode ON tw_financial_basis_assessment (normalization_mode);

CREATE INDEX ix_tw_financial_basis_assessment_outcome ON tw_financial_basis_assessment (outcome);

CREATE INDEX ix_tw_financial_basis_assessment_raw_result_id ON tw_financial_basis_assessment (raw_result_id);

CREATE INDEX ix_tw_financial_basis_assessment_reviewed_at ON tw_financial_basis_assessment (reviewed_at);

CREATE INDEX ix_tw_financial_basis_assessment_stock_id ON tw_financial_basis_assessment (stock_id);

CREATE TABLE tw_financial_corporate_action (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    action_type VARCHAR(40) NOT NULL,
    announced_at TIMESTAMP WITH TIME ZONE,
    record_date DATE,
    effective_date DATE NOT NULL,
    old_share_basis NUMERIC(24, 10),
    new_share_basis NUMERIC(24, 10),
    adjustment_ratio NUMERIC(24, 10),
    adjustment_purpose VARCHAR(40) NOT NULL,
    source_document_id VARCHAR(160) NOT NULL,
    source_document_url TEXT,
    content_hash VARCHAR(128),
    status VARCHAR(30) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_corporate_action_source_identity UNIQUE (source_id, stock_id, action_type, effective_date, adjustment_purpose, source_document_id),
    CONSTRAINT ck_tw_financial_corporate_action_purpose CHECK (adjustment_purpose IN ('price_series', 'per_share_financials', 'shares_outstanding', 'informational_only')),
    CONSTRAINT ck_tw_financial_corporate_action_status CHECK (status IN ('confirmed', 'unverified', 'disputed', 'revoked')),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_tw_financial_corporate_action_action_type ON tw_financial_corporate_action (action_type);

CREATE INDEX ix_tw_financial_corporate_action_adjustment_purpose ON tw_financial_corporate_action (adjustment_purpose);

CREATE INDEX ix_tw_financial_corporate_action_announced_at ON tw_financial_corporate_action (announced_at);

CREATE INDEX ix_tw_financial_corporate_action_content_hash ON tw_financial_corporate_action (content_hash);

CREATE INDEX ix_tw_financial_corporate_action_effective_date ON tw_financial_corporate_action (effective_date);

CREATE INDEX ix_tw_financial_corporate_action_id ON tw_financial_corporate_action (id);

CREATE INDEX ix_tw_financial_corporate_action_raw_result_id ON tw_financial_corporate_action (raw_result_id);

CREATE INDEX ix_tw_financial_corporate_action_record_date ON tw_financial_corporate_action (record_date);

CREATE INDEX ix_tw_financial_corporate_action_source_id ON tw_financial_corporate_action (source_id);

CREATE INDEX ix_tw_financial_corporate_action_status ON tw_financial_corporate_action (status);

CREATE INDEX ix_tw_financial_corporate_action_stock_effective ON tw_financial_corporate_action (stock_id, effective_date);

CREATE INDEX ix_tw_financial_corporate_action_stock_id ON tw_financial_corporate_action (stock_id);

CREATE TABLE tw_financial_filing (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    supersedes_filing_id INTEGER,
    stock_id VARCHAR(20) NOT NULL,
    source_document_id VARCHAR(160) NOT NULL,
    source_document_url TEXT,
    content_hash VARCHAR(128) NOT NULL,
    filing_kind VARCHAR(40) NOT NULL,
    fiscal_year INTEGER NOT NULL,
    fiscal_quarter INTEGER,
    period_end DATE NOT NULL,
    announced_at TIMESTAMP WITH TIME ZONE,
    filed_at TIMESTAMP WITH TIME ZONE,
    provider_generated_at TIMESTAMP WITH TIME ZONE,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    known_at TIMESTAMP WITH TIME ZONE,
    parser_version VARCHAR(80) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_filing_source_document_version UNIQUE (source_id, stock_id, source_document_id, content_hash),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id),
    FOREIGN KEY(supersedes_filing_id) REFERENCES tw_financial_filing (id)
);

CREATE INDEX ix_tw_financial_filing_announced_at ON tw_financial_filing (announced_at);

CREATE INDEX ix_tw_financial_filing_content_hash ON tw_financial_filing (content_hash);

CREATE INDEX ix_tw_financial_filing_fetched_at ON tw_financial_filing (fetched_at);

CREATE INDEX ix_tw_financial_filing_filed_at ON tw_financial_filing (filed_at);

CREATE INDEX ix_tw_financial_filing_filing_kind ON tw_financial_filing (filing_kind);

CREATE INDEX ix_tw_financial_filing_fiscal_quarter ON tw_financial_filing (fiscal_quarter);

CREATE INDEX ix_tw_financial_filing_fiscal_year ON tw_financial_filing (fiscal_year);

CREATE INDEX ix_tw_financial_filing_id ON tw_financial_filing (id);

CREATE INDEX ix_tw_financial_filing_known_at ON tw_financial_filing (known_at);

CREATE INDEX ix_tw_financial_filing_parser_version ON tw_financial_filing (parser_version);

CREATE INDEX ix_tw_financial_filing_period_end ON tw_financial_filing (period_end);

CREATE INDEX ix_tw_financial_filing_provider_generated_at ON tw_financial_filing (provider_generated_at);

CREATE INDEX ix_tw_financial_filing_raw_result_id ON tw_financial_filing (raw_result_id);

CREATE INDEX ix_tw_financial_filing_source_id ON tw_financial_filing (source_id);

CREATE INDEX ix_tw_financial_filing_stock_id ON tw_financial_filing (stock_id);

CREATE INDEX ix_tw_financial_filing_stock_period_known ON tw_financial_filing (stock_id, period_end, known_at);

CREATE INDEX ix_tw_financial_filing_supersedes_filing_id ON tw_financial_filing (supersedes_filing_id);

CREATE TABLE us_daily_price (
    id SERIAL NOT NULL,
    provider VARCHAR(40) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    currency VARCHAR(10) NOT NULL,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    close_price FLOAT,
    adjusted_close FLOAT,
    trade_volume BIGINT,
    dividend_amount FLOAT,
    split_coefficient FLOAT,
    source_url TEXT,
    raw_payload_hash VARCHAR(128),
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    trade_volume_decimal VARCHAR(64),
    source_id INTEGER,
    raw_result_id INTEGER,
    authority VARCHAR(32),
    raw_contract_version VARCHAR(96),
    event_at TIMESTAMP WITH TIME ZONE,
    finalization VARCHAR(32),
    price_basis VARCHAR(32),
    volume_unit VARCHAR(32),
    volume_status VARCHAR(32),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_daily_price_provider_symbol_date UNIQUE (provider, symbol, trade_date),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_us_daily_price_currency ON us_daily_price (currency);

CREATE INDEX ix_us_daily_price_id ON us_daily_price (id);

CREATE INDEX ix_us_daily_price_provider ON us_daily_price (provider);

CREATE INDEX ix_us_daily_price_raw_payload_hash ON us_daily_price (raw_payload_hash);

CREATE INDEX ix_us_daily_price_raw_result_id ON us_daily_price (raw_result_id);

CREATE INDEX ix_us_daily_price_source_id ON us_daily_price (source_id);

CREATE INDEX ix_us_daily_price_symbol ON us_daily_price (symbol);

CREATE INDEX ix_us_daily_price_trade_date ON us_daily_price (trade_date);

CREATE TABLE us_quote_snapshot (
    id SERIAL NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    provider VARCHAR(40) NOT NULL,
    source VARCHAR(128) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    venue VARCHAR(40) NOT NULL,
    instrument_type VARCHAR(24) NOT NULL,
    trade_date DATE,
    event_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITH TIME ZONE NOT NULL,
    currency VARCHAR(10),
    observation_state VARCHAR(32) NOT NULL,
    trade_state VARCHAR(32) NOT NULL,
    last_trade_price FLOAT,
    last_trade_quantity BIGINT,
    cumulative_quantity BIGINT,
    open_price FLOAT,
    high_price FLOAT,
    low_price FLOAT,
    previous_close FLOAT,
    provider_timeframe VARCHAR(32),
    authority VARCHAR(32) NOT NULL,
    raw_contract_version VARCHAR(96) NOT NULL,
    raw_payload_hash VARCHAR(128) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_quote_snapshot_provider_symbol_event UNIQUE (provider, symbol, event_at),
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_us_quote_snapshot_event_at ON us_quote_snapshot (event_at);

CREATE INDEX ix_us_quote_snapshot_fetched_at ON us_quote_snapshot (fetched_at);

CREATE INDEX ix_us_quote_snapshot_id ON us_quote_snapshot (id);

CREATE INDEX ix_us_quote_snapshot_provider ON us_quote_snapshot (provider);

CREATE INDEX ix_us_quote_snapshot_raw_payload_hash ON us_quote_snapshot (raw_payload_hash);

CREATE INDEX ix_us_quote_snapshot_raw_result_id ON us_quote_snapshot (raw_result_id);

CREATE INDEX ix_us_quote_snapshot_source ON us_quote_snapshot (source);

CREATE INDEX ix_us_quote_snapshot_source_id ON us_quote_snapshot (source_id);

CREATE INDEX ix_us_quote_snapshot_symbol ON us_quote_snapshot (symbol);

CREATE INDEX ix_us_quote_snapshot_symbol_event ON us_quote_snapshot (symbol, event_at, id);

CREATE INDEX ix_us_quote_snapshot_trade_date ON us_quote_snapshot (trade_date);

CREATE INDEX ix_us_quote_snapshot_venue ON us_quote_snapshot (venue);

CREATE TABLE us_sec_13f_other_manager (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    source_row_sequence INTEGER NOT NULL,
    sequence_number INTEGER NOT NULL,
    cik VARCHAR(20),
    form13f_file_number VARCHAR(30),
    name VARCHAR(240) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_us_sec_13f_other_manager_source_row UNIQUE (filing_id, source_row_sequence),
    FOREIGN KEY(filing_id) REFERENCES us_sec_13f_filing (id)
);

CREATE INDEX ix_us_sec_13f_other_manager_cik ON us_sec_13f_other_manager (cik);

CREATE INDEX ix_us_sec_13f_other_manager_filing_id ON us_sec_13f_other_manager (filing_id);

CREATE INDEX ix_us_sec_13f_other_manager_id ON us_sec_13f_other_manager (id);

CREATE INDEX ix_us_sec_13f_other_manager_name ON us_sec_13f_other_manager (name);

CREATE TABLE watchlist_radar_outcome (
    id SERIAL NOT NULL,
    snapshot_run_id INTEGER NOT NULL,
    snapshot_item_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    bucket VARCHAR(80) NOT NULL,
    snapshot_date DATE NOT NULL,
    outcome_trade_date DATE,
    status VARCHAR(40) NOT NULL,
    reason TEXT NOT NULL,
    signal_close_price FLOAT,
    outcome_open_price FLOAT,
    outcome_high_price FLOAT,
    outcome_low_price FLOAT,
    outcome_close_price FLOAT,
    outcome_volume BIGINT,
    open_gap_pct FLOAT,
    close_return_pct FLOAT,
    max_favorable_pct FLOAT,
    max_adverse_pct FLOAT,
    intraday_range_pct FLOAT,
    volume_change_pct FLOAT,
    evaluated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_watchlist_radar_outcome_item UNIQUE (snapshot_item_id),
    FOREIGN KEY(snapshot_run_id) REFERENCES watchlist_radar_snapshot_run (id),
    FOREIGN KEY(snapshot_item_id) REFERENCES watchlist_radar_snapshot_item (id)
);

CREATE INDEX ix_watchlist_radar_outcome_bucket ON watchlist_radar_outcome (bucket);

CREATE INDEX ix_watchlist_radar_outcome_evaluated_at ON watchlist_radar_outcome (evaluated_at);

CREATE INDEX ix_watchlist_radar_outcome_group_id ON watchlist_radar_outcome (group_id);

CREATE INDEX ix_watchlist_radar_outcome_id ON watchlist_radar_outcome (id);

CREATE INDEX ix_watchlist_radar_outcome_outcome_trade_date ON watchlist_radar_outcome (outcome_trade_date);

CREATE INDEX ix_watchlist_radar_outcome_snapshot_date ON watchlist_radar_outcome (snapshot_date);

CREATE INDEX ix_watchlist_radar_outcome_snapshot_item_id ON watchlist_radar_outcome (snapshot_item_id);

CREATE INDEX ix_watchlist_radar_outcome_snapshot_run_id ON watchlist_radar_outcome (snapshot_run_id);

CREATE INDEX ix_watchlist_radar_outcome_status ON watchlist_radar_outcome (status);

CREATE INDEX ix_watchlist_radar_outcome_stock_id ON watchlist_radar_outcome (stock_id);

CREATE TABLE market_daily_price_lineage (
    id SERIAL NOT NULL,
    daily_price_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    evidence_kind VARCHAR(48) NOT NULL,
    source_interval VARCHAR(16) NOT NULL,
    materialization_version VARCHAR(96),
    component_raw_result_ids_json TEXT,
    component_content_hashes_json TEXT,
    lineage_digest VARCHAR(128),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_daily_price_lineage_daily_price_id UNIQUE (daily_price_id),
    FOREIGN KEY(daily_price_id) REFERENCES market_daily_price (id) ON DELETE CASCADE,
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_market_daily_price_lineage_daily_price_id ON market_daily_price_lineage (daily_price_id);

CREATE INDEX ix_market_daily_price_lineage_evidence_kind ON market_daily_price_lineage (evidence_kind);

CREATE INDEX ix_market_daily_price_lineage_id ON market_daily_price_lineage (id);

CREATE INDEX ix_market_daily_price_lineage_lineage_digest ON market_daily_price_lineage (lineage_digest);

CREATE INDEX ix_market_daily_price_lineage_raw_result_id ON market_daily_price_lineage (raw_result_id);

CREATE TABLE market_daily_price_reconciliation (
    id SERIAL NOT NULL,
    daily_price_id INTEGER NOT NULL,
    source_id INTEGER NOT NULL,
    raw_result_id INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    candidate_close FLOAT,
    official_close FLOAT,
    detail_json TEXT NOT NULL,
    checked_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_market_daily_reconciliation_evidence UNIQUE (daily_price_id, source_id, raw_result_id),
    FOREIGN KEY(daily_price_id) REFERENCES market_daily_price (id) ON DELETE CASCADE,
    FOREIGN KEY(source_id) REFERENCES source_registry (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_market_daily_price_reconciliation_checked_at ON market_daily_price_reconciliation (checked_at);

CREATE INDEX ix_market_daily_price_reconciliation_daily_price_id ON market_daily_price_reconciliation (daily_price_id);

CREATE INDEX ix_market_daily_price_reconciliation_id ON market_daily_price_reconciliation (id);

CREATE INDEX ix_market_daily_price_reconciliation_raw_result_id ON market_daily_price_reconciliation (raw_result_id);

CREATE INDEX ix_market_daily_price_reconciliation_source_id ON market_daily_price_reconciliation (source_id);

CREATE INDEX ix_market_daily_reconciliation_evidence_status ON market_daily_price_reconciliation (status);

CREATE TABLE radar_outcome_event_link (
    id SERIAL NOT NULL,
    outcome_path_id INTEGER NOT NULL,
    signal_event_id INTEGER NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_radar_outcome_event_link UNIQUE (outcome_path_id, signal_event_id),
    FOREIGN KEY(outcome_path_id) REFERENCES radar_outcome_path (id),
    FOREIGN KEY(signal_event_id) REFERENCES radar_signal_event (id)
);

CREATE INDEX ix_radar_outcome_event_link_id ON radar_outcome_event_link (id);

CREATE INDEX ix_radar_outcome_event_link_outcome_path_id ON radar_outcome_event_link (outcome_path_id);

CREATE INDEX ix_radar_outcome_event_link_signal_event_id ON radar_outcome_event_link (signal_event_id);

CREATE TABLE source_health_snapshot (
    id SERIAL NOT NULL,
    market VARCHAR(20) NOT NULL,
    resource VARCHAR(120) NOT NULL,
    target VARCHAR(160) NOT NULL,
    provider VARCHAR(80) NOT NULL,
    status VARCHAR(40) NOT NULL,
    ok BOOLEAN NOT NULL,
    row_count INTEGER NOT NULL,
    required BOOLEAN NOT NULL,
    data_quality VARCHAR(60) NOT NULL,
    latest_data_date DATE,
    latest_data_key VARCHAR(120),
    latest_observed_at TIMESTAMP WITH TIME ZONE,
    expected_data_date DATE,
    freshness_lag_days INTEGER,
    release_status VARCHAR(60),
    reason TEXT,
    latest_event_id INTEGER,
    latest_event_at TIMESTAMP WITH TIME ZONE,
    latest_event_status VARCHAR(40),
    latest_event_severity VARCHAR(30),
    latest_event_message TEXT,
    recent_event_count INTEGER NOT NULL,
    recent_error_count INTEGER NOT NULL,
    consecutive_error_count INTEGER NOT NULL,
    snapshot_json TEXT,
    checked_at TIMESTAMP WITH TIME ZONE NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_source_health_market_resource_target_provider UNIQUE (market, resource, target, provider),
    FOREIGN KEY(latest_event_id) REFERENCES provider_event (id)
);

CREATE INDEX ix_source_health_snapshot_checked_at ON source_health_snapshot (checked_at);

CREATE INDEX ix_source_health_snapshot_data_quality ON source_health_snapshot (data_quality);

CREATE INDEX ix_source_health_snapshot_expected_data_date ON source_health_snapshot (expected_data_date);

CREATE INDEX ix_source_health_snapshot_id ON source_health_snapshot (id);

CREATE INDEX ix_source_health_snapshot_latest_data_date ON source_health_snapshot (latest_data_date);

CREATE INDEX ix_source_health_snapshot_latest_data_key ON source_health_snapshot (latest_data_key);

CREATE INDEX ix_source_health_snapshot_latest_event_at ON source_health_snapshot (latest_event_at);

CREATE INDEX ix_source_health_snapshot_latest_event_id ON source_health_snapshot (latest_event_id);

CREATE INDEX ix_source_health_snapshot_latest_event_severity ON source_health_snapshot (latest_event_severity);

CREATE INDEX ix_source_health_snapshot_latest_event_status ON source_health_snapshot (latest_event_status);

CREATE INDEX ix_source_health_snapshot_latest_observed_at ON source_health_snapshot (latest_observed_at);

CREATE INDEX ix_source_health_snapshot_market ON source_health_snapshot (market);

CREATE INDEX ix_source_health_snapshot_ok ON source_health_snapshot (ok);

CREATE INDEX ix_source_health_snapshot_provider ON source_health_snapshot (provider);

CREATE INDEX ix_source_health_snapshot_release_status ON source_health_snapshot (release_status);

CREATE INDEX ix_source_health_snapshot_required ON source_health_snapshot (required);

CREATE INDEX ix_source_health_snapshot_resource ON source_health_snapshot (resource);

CREATE INDEX ix_source_health_snapshot_status ON source_health_snapshot (status);

CREATE INDEX ix_source_health_snapshot_target ON source_health_snapshot (target);

CREATE TABLE taiwan_market_index_directory_item (
    id SERIAL NOT NULL,
    snapshot_id INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    market VARCHAR(20) NOT NULL,
    name VARCHAR(160) NOT NULL,
    close_value FLOAT,
    price_change FLOAT,
    change_pct FLOAT,
    trade_date DATE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_market_index_directory_snapshot_rank UNIQUE (snapshot_id, rank),
    CONSTRAINT uq_tw_market_index_directory_snapshot_name UNIQUE (snapshot_id, name),
    FOREIGN KEY(snapshot_id) REFERENCES taiwan_market_index_directory_snapshot (id)
);

CREATE INDEX ix_taiwan_market_index_directory_item_id ON taiwan_market_index_directory_item (id);

CREATE INDEX ix_taiwan_market_index_directory_item_market ON taiwan_market_index_directory_item (market);

CREATE INDEX ix_taiwan_market_index_directory_item_name ON taiwan_market_index_directory_item (name);

CREATE INDEX ix_taiwan_market_index_directory_item_snapshot_id ON taiwan_market_index_directory_item (snapshot_id);

CREATE INDEX ix_taiwan_market_index_directory_item_trade_date ON taiwan_market_index_directory_item (trade_date);

CREATE TABLE taiwan_stock_depth_level (
    id SERIAL NOT NULL,
    snapshot_id INTEGER NOT NULL,
    side VARCHAR(4) NOT NULL,
    level INTEGER NOT NULL,
    price NUMERIC(24, 8),
    quantity_value NUMERIC(28, 8),
    quantity_unit VARCHAR(30),
    original_value NUMERIC(28, 8),
    original_unit VARCHAR(30),
    scale NUMERIC(28, 8),
    price_state VARCHAR(30) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_stock_depth_level_identity UNIQUE (snapshot_id, side, level),
    CONSTRAINT ck_tw_stock_depth_level_side CHECK (side IN ('bid', 'ask')),
    CONSTRAINT ck_tw_stock_depth_level_rank CHECK (level >= 1 AND level <= 20),
    FOREIGN KEY(snapshot_id) REFERENCES taiwan_stock_depth_snapshot (id) ON DELETE CASCADE
);

CREATE INDEX ix_taiwan_stock_depth_level_id ON taiwan_stock_depth_level (id);

CREATE INDEX ix_taiwan_stock_depth_level_side ON taiwan_stock_depth_level (side);

CREATE INDEX ix_taiwan_stock_depth_level_snapshot_id ON taiwan_stock_depth_level (snapshot_id);

CREATE TABLE tw_financial_parse_run (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    raw_result_id INTEGER,
    parser_version VARCHAR(80) NOT NULL,
    parsed_at TIMESTAMP WITH TIME ZONE NOT NULL,
    parse_status VARCHAR(20) NOT NULL,
    review_status VARCHAR(20) NOT NULL,
    output_hash VARCHAR(64),
    fact_count INTEGER NOT NULL,
    diagnostics_json TEXT NOT NULL,
    reviewed_at TIMESTAMP WITH TIME ZONE,
    reviewed_by VARCHAR(160),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_parse_run_output UNIQUE (filing_id, parser_version, output_hash),
    CONSTRAINT ck_tw_financial_parse_run_status CHECK (parse_status IN ('succeeded', 'failed')),
    CONSTRAINT ck_tw_financial_parse_run_review_status CHECK (review_status IN ('pending', 'approved', 'rejected', 'revoked')),
    CONSTRAINT ck_tw_financial_parse_run_success_hash CHECK (parse_status != 'succeeded' OR output_hash IS NOT NULL),
    FOREIGN KEY(filing_id) REFERENCES tw_financial_filing (id),
    FOREIGN KEY(raw_result_id) REFERENCES raw_fetch_result (id)
);

CREATE INDEX ix_tw_financial_parse_run_canonical_selection ON tw_financial_parse_run (filing_id, parse_status, review_status, id);

CREATE INDEX ix_tw_financial_parse_run_filing_id ON tw_financial_parse_run (filing_id);

CREATE INDEX ix_tw_financial_parse_run_id ON tw_financial_parse_run (id);

CREATE INDEX ix_tw_financial_parse_run_output_hash ON tw_financial_parse_run (output_hash);

CREATE INDEX ix_tw_financial_parse_run_parse_status ON tw_financial_parse_run (parse_status);

CREATE INDEX ix_tw_financial_parse_run_parsed_at ON tw_financial_parse_run (parsed_at);

CREATE INDEX ix_tw_financial_parse_run_parser_version ON tw_financial_parse_run (parser_version);

CREATE INDEX ix_tw_financial_parse_run_raw_result_id ON tw_financial_parse_run (raw_result_id);

CREATE INDEX ix_tw_financial_parse_run_review_status ON tw_financial_parse_run (review_status);

CREATE INDEX ix_tw_financial_parse_run_reviewed_at ON tw_financial_parse_run (reviewed_at);

CREATE TABLE tw_financial_parse_run_review (
    id SERIAL NOT NULL,
    parse_run_id INTEGER NOT NULL,
    decision VARCHAR(20) NOT NULL,
    decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
    decided_by VARCHAR(160) NOT NULL,
    output_hash_snapshot VARCHAR(64),
    reason TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_tw_financial_parse_run_review_decision CHECK (decision IN ('approved', 'rejected', 'revoked')),
    FOREIGN KEY(parse_run_id) REFERENCES tw_financial_parse_run (id)
);

CREATE INDEX ix_tw_financial_parse_run_review_as_of ON tw_financial_parse_run_review (parse_run_id, decided_at, id);

CREATE INDEX ix_tw_financial_parse_run_review_decided_at ON tw_financial_parse_run_review (decided_at);

CREATE INDEX ix_tw_financial_parse_run_review_decision ON tw_financial_parse_run_review (decision);

CREATE INDEX ix_tw_financial_parse_run_review_id ON tw_financial_parse_run_review (id);

CREATE INDEX ix_tw_financial_parse_run_review_output_hash_snapshot ON tw_financial_parse_run_review (output_hash_snapshot);

CREATE INDEX ix_tw_financial_parse_run_review_parse_run_id ON tw_financial_parse_run_review (parse_run_id);

CREATE TABLE tw_financial_statement_fact (
    id SERIAL NOT NULL,
    filing_id INTEGER NOT NULL,
    parse_run_id INTEGER NOT NULL,
    stock_id VARCHAR(20) NOT NULL,
    fact_key VARCHAR(180) NOT NULL,
    metric_code VARCHAR(100) NOT NULL,
    source_label VARCHAR(240) NOT NULL,
    source_value NUMERIC(30, 10) NOT NULL,
    source_value_text VARCHAR(120),
    source_unit VARCHAR(40) NOT NULL,
    unit_inference_source TEXT,
    currency VARCHAR(10),
    statement_type VARCHAR(30) NOT NULL,
    period_kind VARCHAR(20) NOT NULL,
    period_scope VARCHAR(40) NOT NULL,
    period_start DATE,
    period_end DATE NOT NULL,
    months_covered INTEGER,
    fiscal_year INTEGER NOT NULL,
    fiscal_quarter INTEGER,
    consolidation_scope VARCHAR(40) NOT NULL,
    attribution_scope VARCHAR(60) NOT NULL,
    eps_kind VARCHAR(20) NOT NULL,
    presentation_role VARCHAR(30) NOT NULL,
    source_share_basis_id VARCHAR(160),
    source_restated BOOLEAN,
    source_restated_status VARCHAR(30) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_statement_fact_parse_run_key UNIQUE (parse_run_id, fact_key),
    CONSTRAINT ck_tw_financial_statement_fact_period_kind CHECK (period_kind IN ('duration', 'instant')),
    CONSTRAINT ck_tw_financial_statement_fact_presentation_role CHECK (presentation_role IN ('current_period', 'comparative_period')),
    CONSTRAINT ck_tw_financial_statement_fact_eps_kind CHECK (eps_kind IN ('basic', 'diluted', 'not_applicable')),
    CONSTRAINT ck_tw_financial_statement_fact_restatement CHECK (source_restated_status IN ('confirmed', 'not_restated', 'unknown')),
    FOREIGN KEY(filing_id) REFERENCES tw_financial_filing (id),
    FOREIGN KEY(parse_run_id) REFERENCES tw_financial_parse_run (id)
);

CREATE INDEX ix_tw_financial_statement_fact_attribution_scope ON tw_financial_statement_fact (attribution_scope);

CREATE INDEX ix_tw_financial_statement_fact_consolidation_scope ON tw_financial_statement_fact (consolidation_scope);

CREATE INDEX ix_tw_financial_statement_fact_currency ON tw_financial_statement_fact (currency);

CREATE INDEX ix_tw_financial_statement_fact_eps_kind ON tw_financial_statement_fact (eps_kind);

CREATE INDEX ix_tw_financial_statement_fact_filing_id ON tw_financial_statement_fact (filing_id);

CREATE INDEX ix_tw_financial_statement_fact_fiscal_quarter ON tw_financial_statement_fact (fiscal_quarter);

CREATE INDEX ix_tw_financial_statement_fact_fiscal_year ON tw_financial_statement_fact (fiscal_year);

CREATE INDEX ix_tw_financial_statement_fact_id ON tw_financial_statement_fact (id);

CREATE INDEX ix_tw_financial_statement_fact_metric_code ON tw_financial_statement_fact (metric_code);

CREATE INDEX ix_tw_financial_statement_fact_parse_run_id ON tw_financial_statement_fact (parse_run_id);

CREATE INDEX ix_tw_financial_statement_fact_period_end ON tw_financial_statement_fact (period_end);

CREATE INDEX ix_tw_financial_statement_fact_period_kind ON tw_financial_statement_fact (period_kind);

CREATE INDEX ix_tw_financial_statement_fact_period_scope ON tw_financial_statement_fact (period_scope);

CREATE INDEX ix_tw_financial_statement_fact_period_start ON tw_financial_statement_fact (period_start);

CREATE INDEX ix_tw_financial_statement_fact_presentation_role ON tw_financial_statement_fact (presentation_role);

CREATE INDEX ix_tw_financial_statement_fact_source_restated_status ON tw_financial_statement_fact (source_restated_status);

CREATE INDEX ix_tw_financial_statement_fact_source_share_basis_id ON tw_financial_statement_fact (source_share_basis_id);

CREATE INDEX ix_tw_financial_statement_fact_source_unit ON tw_financial_statement_fact (source_unit);

CREATE INDEX ix_tw_financial_statement_fact_statement_type ON tw_financial_statement_fact (statement_type);

CREATE INDEX ix_tw_financial_statement_fact_stock_id ON tw_financial_statement_fact (stock_id);

CREATE INDEX ix_tw_financial_statement_fact_stock_metric_period ON tw_financial_statement_fact (stock_id, metric_code, period_end);

CREATE TABLE tw_financial_normalized_fact (
    id SERIAL NOT NULL,
    source_fact_id INTEGER NOT NULL,
    comparison_basis_id VARCHAR(160) NOT NULL,
    normalization_mode VARCHAR(30) NOT NULL,
    normalized_value NUMERIC(30, 10),
    normalized_unit VARCHAR(40),
    adjustment_factor NUMERIC(24, 10),
    normalization_status VARCHAR(30) NOT NULL,
    normalization_version VARCHAR(80) NOT NULL,
    derived_at TIMESTAMP WITH TIME ZONE NOT NULL,
    decision_usable BOOLEAN NOT NULL,
    issue_codes_json TEXT NOT NULL,
    lineage_json TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tw_financial_normalized_fact_version UNIQUE (source_fact_id, comparison_basis_id, normalization_version, normalization_mode),
    CONSTRAINT ck_tw_financial_normalized_fact_status CHECK (normalization_status IN ('normalized', 'unchanged', 'blocked', 'disputed', 'not_applicable')),
    CONSTRAINT ck_tw_financial_normalized_fact_mode CHECK (normalization_mode IN ('current_comparable', 'as_reported_as_of')),
    FOREIGN KEY(source_fact_id) REFERENCES tw_financial_statement_fact (id)
);

CREATE INDEX ix_tw_financial_normalized_fact_basis_status ON tw_financial_normalized_fact (comparison_basis_id, normalization_status);

CREATE INDEX ix_tw_financial_normalized_fact_comparison_basis_id ON tw_financial_normalized_fact (comparison_basis_id);

CREATE INDEX ix_tw_financial_normalized_fact_decision_usable ON tw_financial_normalized_fact (decision_usable);

CREATE INDEX ix_tw_financial_normalized_fact_derived_at ON tw_financial_normalized_fact (derived_at);

CREATE INDEX ix_tw_financial_normalized_fact_id ON tw_financial_normalized_fact (id);

CREATE INDEX ix_tw_financial_normalized_fact_normalization_mode ON tw_financial_normalized_fact (normalization_mode);

CREATE INDEX ix_tw_financial_normalized_fact_normalization_status ON tw_financial_normalized_fact (normalization_status);

CREATE INDEX ix_tw_financial_normalized_fact_normalization_version ON tw_financial_normalized_fact (normalization_version);

CREATE INDEX ix_tw_financial_normalized_fact_normalized_unit ON tw_financial_normalized_fact (normalized_unit);

CREATE INDEX ix_tw_financial_normalized_fact_source_fact_id ON tw_financial_normalized_fact (source_fact_id);

CREATE TABLE research_candidate_pending_revision (
    id VARCHAR(64) NOT NULL,
    revision INTEGER NOT NULL,
    candidate_id VARCHAR(64) NOT NULL,
    recorded_at VARCHAR(40) NOT NULL,
    payload TEXT NOT NULL,
    digest VARCHAR(64) NOT NULL,
    PRIMARY KEY (id, revision),
    CONSTRAINT uq_research_candidate_pending_revision_revision UNIQUE (id, revision)
);

CREATE INDEX ix_research_candidate_pending_revision_candidate_id ON research_candidate_pending_revision (candidate_id);

CREATE TABLE research_candidate_revision (
    id VARCHAR(64) NOT NULL,
    revision INTEGER NOT NULL,
    candidate_id VARCHAR(64) NOT NULL,
    recorded_at VARCHAR(40) NOT NULL,
    payload TEXT NOT NULL,
    digest VARCHAR(64) NOT NULL,
    PRIMARY KEY (id, revision),
    CONSTRAINT uq_research_candidate_revision_revision UNIQUE (id, revision)
);

CREATE INDEX ix_research_candidate_revision_candidate_id ON research_candidate_revision (candidate_id);

CREATE TABLE research_proposal_active_retirement (
    revision_id VARCHAR NOT NULL,
    retired_at VARCHAR NOT NULL,
    expires_at VARCHAR NOT NULL,
    policy VARCHAR NOT NULL,
    PRIMARY KEY (revision_id)
);

CREATE TABLE research_proposal_list_revision (
    revision_id VARCHAR NOT NULL,
    creation_id VARCHAR NOT NULL,
    revision INTEGER NOT NULL,
    recorded_at VARCHAR NOT NULL,
    market VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    origin VARCHAR,
    fields TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    source_id VARCHAR,
    source_hash VARCHAR,
    managed_until VARCHAR,
    mid_swing INTEGER NOT NULL,
    PRIMARY KEY (revision_id)
);

CREATE UNIQUE INDEX ix_research_list_creation_revision ON research_proposal_list_revision (creation_id, revision);

CREATE INDEX ix_research_list_market_symbol ON research_proposal_list_revision (market, symbol, creation_id);

CREATE INDEX ix_research_list_observation_source ON research_proposal_list_revision (source_id, source_hash);

CREATE TABLE research_proposal_retention_cursor (
    id SERIAL NOT NULL,
    after_id VARCHAR NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE research_trade_proposal_version (
    revision_id VARCHAR(36) NOT NULL,
    creation_id VARCHAR(36) NOT NULL,
    revision INTEGER NOT NULL,
    supersedes VARCHAR(36),
    recorded_at VARCHAR(32) NOT NULL,
    effective_at VARCHAR(32) NOT NULL,
    payload_json TEXT NOT NULL,
    payload_hash VARCHAR(64) NOT NULL,
    writer_format INTEGER,
    PRIMARY KEY (revision_id),
    CONSTRAINT uq_research_proposal_revision UNIQUE (creation_id, revision),
    UNIQUE (supersedes)
);

CREATE TABLE research_journal_permit (
    operation TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    PRIMARY KEY (revision_id)
);

CREATE TABLE research_proposal_expired (
    creation_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (creation_id)
);

CREATE TABLE research_retention_dirty (
    generation BIGSERIAL NOT NULL,
    owner TEXT NOT NULL,
    source_key TEXT NOT NULL,
    PRIMARY KEY (generation),
    UNIQUE (owner, source_key)
);

CREATE TABLE research_retention_ref (
    owner TEXT NOT NULL,
    source_key TEXT NOT NULL,
    token TEXT NOT NULL,
    PRIMARY KEY (owner, source_key, token)
);

CREATE INDEX ix_retention_reference ON research_retention_ref (token, owner, source_key);

CREATE TABLE research_screen_backlog (
    id INTEGER NOT NULL,
    phase TEXT NOT NULL,
    purged BIGINT DEFAULT '0' NOT NULL,
    payload_bytes BIGINT DEFAULT '0' NOT NULL,
    encoded BIGINT DEFAULT '0' NOT NULL,
    saved_bytes BIGINT DEFAULT '0' NOT NULL,
    exceptions BIGINT DEFAULT '0' NOT NULL,
    prefer_due INTEGER DEFAULT '1' NOT NULL,
    format_used INTEGER DEFAULT '0' NOT NULL,
    PRIMARY KEY (id),
    CHECK (id = 1)
);

CREATE TABLE research_screen_due (
    creation_id TEXT NOT NULL,
    check_at TEXT NOT NULL,
    PRIMARY KEY (creation_id)
);

CREATE INDEX ix_screen_due_at ON research_screen_due (check_at, creation_id);

CREATE TABLE research_screen_predecessor (
    revision_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (revision_id)
);

CREATE INDEX ix_screen_predecessor ON research_screen_predecessor (source_id);
