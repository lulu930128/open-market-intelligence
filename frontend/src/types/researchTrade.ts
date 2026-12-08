export type Direction = "long" | "short" | "both";
export type ResearchMarket = "TW" | "US";
export type Money = string | number;
export type ResearchCategory = "LEFT_LONG" | "LEFT_SHORT" | "RIGHT_LONG" | "RIGHT_SHORT" |
  "CONSOLIDATION_LONG" | "CONSOLIDATION_SHORT" | "CONSOLIDATION_UNDECIDED";
export type ScreeningSignal = {
  policy: "tw.screening.three_families.v1" | "tw.screening.three_families.v2" | "tw.screening.research_directions.v3"; family: "reversal" | "volume" | "range" | "trend";
  research_category?: ResearchCategory | null;
  event_subtype?: "accumulation_launch" | null;
  event_history?: EventHistory | null;
  reversal_evidence?: ReversalEvidence | null;
  price_research?: PriceResearch | null;
  right_trend?: RightTrendEvidence | null;
  consolidation?: ConsolidationEvidence | null;
  market_structure?: MarketStructure | null;
  settings_revision: string; event_id: string; direction: -1 | 0 | 1;
  state: "watching" | "near_trigger" | "triggered" | "confirmed" | "retest_held" | "invalidated" | "expired";
  label: string; basis_date: string; anchor_start: string; anchor_end: string; trigger_date: string | null;
  rank_value: number; metrics: Record<string, number | string | null>;
  reason_codes: string[]; counter_evidence: string[]; plan_ready: boolean;
};
export type SwingAnchor = { kind: "high" | "low"; pivot_date: string; confirmed_date: string; price: number; scale: string };
export type MarketStructure = { structure_id: string; start: string; end: string; upper: number; lower: number; method: string;
  price_basis: string; basis_revision: string | null; related_event_ids: string[]; sample_group_id: string | null;
  relationship: string | null; limitations: string[] };
export type ConsolidationEvidence = { version: "tw.consolidation.v1"; patterns: ("BOX" | "COIL" | "CONTRACTION")[];
  background: "uptrend_pause" | "downtrend_pause" | "neutral" | "unknown"; phase: string; observed_breakout_direction: -1 | 0 | 1;
  conditions: Record<string, "pass" | "fail" | "unknown">; measurements: Record<string, number | null>; quality_reasons: string[];
  transitions: { date: string; phase: string; observed_direction: -1 | 0 | 1; close: number; reference_atr: number;
    rvol: number | null; close_fraction: number | null; reason_codes: string[] }[];
  research_entry_modes: ("breakout" | "retest")[]; plan_eligibility: "observation_only" | "requires_price_research"; limitations: string[] };
export type RightTrendEvidence = {
  version: "tw.right_preparation.v1"; phase: string; proximity_status: string; proximity_fraction: number | null;
  upper: number; lower: number; trigger: number; range_start: string; range_end: string; range_method: string;
  structure_labels: string[]; conditions: Record<string, "pass" | "fail" | "unknown">;
  measurements: Record<string, number | null>; anchors: SwingAnchor[];
  fibonacci: { status: string; low: SwingAnchor | null; high: SwingAnchor | null; retracements: Record<string, number>;
    extensions: Record<string, number>; aligned_zone_ids: Record<string, string[]>; alignment_status: string; reason_codes: string[] };
  price_basis: string; basis_revision: string | null; technical_revision: string | null;
  invalidation_reasons: string[]; limitations: string[];
};
export type ReversalReaction = {
  status: string; first_touch_date?: string | null; completed_sessions?: number | null; reference_atr?: number | null;
  reference_price?: number | null; mfe_atr?: number | null; latest_response_atr?: number | null;
  touch_count?: number | null; retest_count?: number | null; latest_rvol?: number | null; range_ratio?: number | null;
  close_breach_date?: string | null; checkpoints?: Record<string, string>; reason_codes: string[]; action: "review_only";
};
export type ReversalEvidence = {
  version: string; atr_current: number | null; atr_prior: number | null; atr_median: number | null;
  atr_baseline: number | null; atr_baseline_kind: "prior" | "median"; atr_expansion_ratio: number | null; atr_pct: number | null;
  distributions: { sessions: number; status: string; current_return_pct: number | null; sample_count: number;
    sample_start: string | null; sample_end: string | null; mean_pct: number | null; standard_deviation_pct: number | null;
    percentile: number | null; z_score: number | null; lower_quantile_pct: number | null; upper_quantile_pct: number | null; reason_codes: string[] }[];
  conditions: Record<string, "pass" | "fail" | "unknown">; candle: Record<string, number | null>;
  benchmark: Record<string, number | boolean | null>; reaction: ReversalReaction | null;
  price_basis: string; basis_revision: string | null; limitations: string[];
};
export type PriceResearch = {
  version: string; status: "available" | "data_unknown"; basis_revision: string | null; reason_codes: string[]; limitations: string[];
  scenarios: { scenario_id: "S1" | "S2" | "R1" | "R2"; entry_mode?: "breakout" | "retest" | "continuation" | null; zone_id: string; evidence_ids: string[];
    lower_bound: number; upper_bound: number; entry: number; invalidation: number; stop: number; stop_buffer_atr: number;
    risk_per_share: number; targets: number[]; target_zone_ids: string[]; target_gross_rr: number[];
    theoretical_weighted_gross_rr: number | null; invalidated: boolean; qualification: string;
    suggested_shares: number | null; gross_risk_twd: number | null; reason_codes: string[]; obstacles: string[] }[];
};
export type EventOutcome = { sessions: number; status: "complete" | "immature" | "missing"; end_date: string | null;
  reference_close?: number | null; end_close?: number | null; maximum_high?: number | null; minimum_low?: number | null;
  close_return_pct: number | null; mfe_pct: number | null; mae_pct: number | null;
  below_breakout: boolean | null; below_launch: boolean | null; giveback: boolean | null };
export type EventHistory = { version: string; status: "available" | "insufficient_samples" | "data_blocked" | "not_triggered";
  as_of: string; from_date: string | null; input_bar_count: number; evaluated_count: number; matching_count: number;
  requested_bar_count?: number; events_included?: boolean;
  excluded_overlap_count: number; excluded_input_count: number; price_basis: string; basis_revision: string | null;
  technical_revision: string | null; warnings: string[]; limitations: string[];
  horizons: { sessions: number; sample_count: number; immature_count: number; missing_count: number; sufficient: boolean;
    mean_return_pct: number | null; median_return_pct: number | null; mean_mfe_pct: number | null; mean_mae_pct: number | null;
    breakout_sample_count: number; below_breakout_rate: number | null; below_launch_rate: number | null; giveback_rate: number | null }[];
  events: { event_date: string; similarity: number; feature_distances: Record<string, number>;
    features: Record<string, number>; outcomes: EventOutcome[] }[] };
export type ResearchStrategy = {
  screening?: ScreeningSignal;
  management?: { version: 2; entry_atr: number; close_invalidation_level: number | null;
    after_first_target: "original" | "breakeven"; trailing_atr: number | null; time_exit_sessions: number | null };
  version: string; direction: 1 | -1; mode: "aggressive" | "confirmed";
  entry_rule: "next_open" | "at_or_above" | "at_or_below";
  entry_price: number; stop_price: number; targets: { price: number; fraction: number }[];
  shares: number; thesis: string; counter_evidence: string[];
  paper_eligibility: string; qualification_refs: string[];
};
export type SetupEvaluation = {
  status: string; gross_risk?: Money; net_stop_loss?: Money | null;
  setup?: { entry: Money; stop: Money; targets: Money[]; quantity: number };
  target_scenarios?: { gross_rr: Money; net_rr: Money | null }[];
  missing_costs?: string[]; reason_codes?: string[]; limitations?: string[];
};
export type ResearchProposal = {
  contract_version: "research.trade_proposal.v1";
  market: ResearchMarket;
  creation_id: string; revision_id: string; revision: number; supersedes: string | null;
  symbol: string; strategy: ResearchStrategy; costs: { version: string; [key: string]: unknown };
  recorded_at: string; effective_at: string; change_reason: string; evidence_hash: string;
  initial_risk_amount: number; calendar_verified: boolean; planned_trade_dates: string[];
  mid_swing?: { profile: "mid_swing"; holding_sessions: 20 | 40; entry_validity_sessions: number;
    holding_clock: "simulated_fill_inclusive"; stop_policy: string };
  evidence: { as_of_trade_date: string; cutoff: string; price_basis: string;
    items: { source_ref: string; source_available_at: string; received_at: string;
      data_revision: string; snapshot_json: string }[] };
};
export type ProposalRead = {
  program_analysis_supported?: boolean;
  program_analysis?: { id: number; status: string; result?: { price_research?: PriceResearch | null } | null } | null;
  workflow_origin?: "USER_NOMINATION" | "AI_NOMINATION" | "PROGRAM_NOMINATION" | "OMI_SCREEN";
  currency?: "TWD" | "USD"; promotion_supported?: boolean;
  status: string; proposal: ResearchProposal | ObservationProposal; setup_evaluation: SetupEvaluation | null;
  valid_from_date: string | null; valid_until_date: string | null;
  eligibility: Record<string, unknown> | null;
};
export type ObservationProposal = Omit<ResearchProposal, "contract_version" | "strategy" | "initial_risk_amount"> & {
  contract_version: "research.observation.v1";
  strategy: { version: "tw.research.observation.v2" | "us.research.observation.v1"; direction: 1 | -1 | 0; thesis: string;
    screening?: ScreeningSignal;
    paper_eligibility: "ineligible"; qualification_refs: string[] };
  initial_risk_amount: null;
};
export type ObservationAssessment = {
  signed_score: number | null; minimum_score: number | null; settings_revision: string;
  missing: string[]; decision_usable: boolean; qualified_directions: string[];
  components: { timeframe: string; factor: string; value: number | null; weight: number; contribution: number | null }[];
};
export type ProposalList = { event_subtype_filter_supported?: boolean; as_of: string; items: ProposalRead[]; limit: number; offset: number; has_more: boolean };
export type ResearchSummary = {
  creation_id?: string;
  issues?: { code: string; scope: "current" | "basis" | "provenance"; message: string }[];
  revision_id: string; checked_at: string; basis_date: string; why: string; position: string;
  next_condition: string; limitations: string[]; href: string; state: string;
  quote: { label?: string; trade_at?: string; source?: string; source_label?: string | null; delayed?: boolean };
  price_map?: { scope?: string; zones: string[]; revision: string; published_at: string } | null;
};

export type ProposalSummary = {
  research_summary?: ResearchSummary | null;
  creation_id: string; revision_id: string; revision: number; market: ResearchMarket; symbol: string;
  stock_name: string | null; direction: "long" | "short" | "neutral"; status: "proposed" | "scheduled";
  screening?: ScreeningSignal | null;
  workflow_origin: "USER_NOMINATION" | "AI_NOMINATION" | "PROGRAM_NOMINATION" | "OMI_SCREEN" | null;
  as_of_trade_date: string; cutoff: string; recorded_at: string; effective_at: string;
  assessment_status: string | null; reason_codes: string[]; evidence_hash: string;
};
export type ProposalSummaryList = {
  right_preparation_supported?: boolean;
  event_subtype_filter_supported?: boolean;
  projection: "research.proposal_list.summary.v1"; evidence_included: false; execution_ready: false;
  as_of: string; items: ProposalSummary[]; limit: number; offset: number; has_more: boolean;
};
export type StockProposalGroup = {
  market: ResearchMarket; symbol: string; stock_name: string | null; scenarios: ProposalSummary[];
  empty_reason?: "no_saved_research" | "no_matching_scenarios" | "data_blocked" | "research_state_unknown" | null;
  fixed_basis?: string | null;
  fixed_status?: string | null;
};
export type StockProposalGroupList = Omit<ProposalSummaryList, "projection" | "items"> & {
  projection: "research.proposal_list.stock_grouped_summary.v1"; items: StockProposalGroup[];
  watchlist?: "fixed" | null;
};
export type RevisionList = { creation_id: string; as_of: string; revisions: ProposalRead[] };
export type ProposalPromotion = {
  creation_id: string; revision_id: string; status: "PROMOTED" | "DATA_BLOCKED";
  reason_codes: string[]; warnings: string[]; execution_ready: false;
  candidate: { id: string; revision: number; digest: string; lifecycle: string;
    created: boolean; validation_reasons: string[] } | null;
};
export type NominationResult = {
  status: string; nomination_origin: string; coverage: Record<string, unknown>;
  scenarios: { stock_id: string; direction: string; status: string; reason_codes: string[];
    proposal: ProposalRead | null }[];
};
export type ResearchMonitor = {
  research_summary?: ResearchSummary | null;
  left_reaction?: ReversalReaction;
  research_hypothesis_warning?: boolean;
  creation_id: string; revision_id: string; status: string; checked_at: string;
  valid_from_date: string; valid_until_date: string; reason_codes: string[];
  price_condition: string; confirmation: string; confirmation_basis: string;
  setup_evaluation: SetupEvaluation | null; eligibility: Record<string, unknown> | null;
  quote: { trade_date?: string; quote_time?: string; received_at?: string; source?: string;
    price_semantics?: string; trade_state?: string; freshness?: { status?: string };
    evidence?: { value: Money | null; source_at: string; revision: string } | null };
  observation_id: string; limitations: string[]; execution_ready: false;
};
export type NominationSnapshot = {
  research_warnings?: string[];
  observation?: ObservationAssessment;
  price_maps?: Record<string, { payload: { zones?: { tier_label: string; lower_bound: number; upper_bound: number }[] } }>;
  identity?: { market: ResearchMarket; symbol?: string; venue?: string; stock_id?: string; stock_name?: string | null };
  price_map?: { payload?: { stock_id?: string; stock_name?: string | null } };
  request?: { nomination_origin?: string; horizon_sessions?: number; strategy_profile?: "daily" | "mid_swing" | "multi_strategy" | "observation" };
  screening_setup?: { weighted_gross_rr: string; limitations: string[];
    quality?: { stop_distance_atr: number; target_distances_atr: number[]; target_rr: number[];
      average_turnover_twd: number; first_target_then_original_stop_gross_pnl: number;
      intervening_obstacles: { lower_bound: number; upper_bound: number; labels?: string[] }[];
      net_qualification: string; market_context: string; portfolio_exposure: string };
    risk: { exit_shares: number[]; gross_stop_risk_twd: string; risk_budget_twd: string } };
  mid_swing?: { limitations: string[]; target_timeframes: string[]; risk: { risk_budget_twd: string;
    gross_stop_risk_twd: string; exit_shares: number[]; exit_lots: string[]; limitations: string[] } };
  assessment?: { status?: string; reason_codes?: string[] };
  selected_zones?: { lower_bound: number; upper_bound: number; zone_id: string }[];
  discovery?: { scope?: string; membership_count?: number; sample_only?: boolean; research_sample_only?: boolean;
    coverage?: { quality_status?: string } };
};
export type ProposalDeletion = { creation_id: string; revision_id: string; deleted_at: string; status: "deleted" };
