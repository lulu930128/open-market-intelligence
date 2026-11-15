export type Direction = "long" | "short" | "both";
export type ResearchMarket = "TW" | "US";
export type Money = string | number;
export type ScreeningSignal = {
  policy: "tw.screening.three_families.v1" | "tw.screening.three_families.v2"; family: "reversal" | "volume" | "range";
  settings_revision: string; event_id: string; direction: -1 | 0 | 1;
  state: "watching" | "triggered" | "confirmed" | "retest_held" | "invalidated" | "expired";
  label: string; basis_date: string; anchor_start: string; anchor_end: string; trigger_date: string | null;
  rank_value: number; metrics: Record<string, number | string | null>;
  reason_codes: string[]; counter_evidence: string[]; plan_ready: boolean;
};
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
  workflow_origin?: "USER_NOMINATION" | "AI_NOMINATION" | "PROGRAM_NOMINATION" | "OMI_SCREEN";
  currency?: "TWD" | "USD"; promotion_supported?: boolean;
  status: string; proposal: ResearchProposal | ObservationProposal; setup_evaluation: SetupEvaluation | null;
  valid_from_date: string | null; valid_until_date: string | null;
  eligibility: Record<string, unknown> | null;
};
export type ObservationProposal = Omit<ResearchProposal, "contract_version" | "strategy" | "initial_risk_amount"> & {
  contract_version: "research.observation.v1";
  strategy: { version: "tw.research.observation.v1" | "tw.research.observation.v2" | "us.research.observation.v1"; direction: 1 | -1 | 0; thesis: string;
    screening?: ScreeningSignal;
    paper_eligibility: "ineligible"; qualification_refs: string[] };
  initial_risk_amount: null;
};
export type ObservationAssessment = {
  signed_score: number | null; minimum_score: number | null; settings_revision: string;
  missing: string[]; decision_usable: boolean; qualified_directions: string[];
  components: { timeframe: string; factor: string; value: number | null; weight: number; contribution: number | null }[];
};
export type ProposalList = { as_of: string; items: ProposalRead[]; limit: number; offset: number; has_more: boolean };
export type ProposalSummary = {
  creation_id: string; revision_id: string; revision: number; market: ResearchMarket; symbol: string;
  stock_name: string | null; direction: "long" | "short" | "neutral"; status: "proposed" | "scheduled";
  screening?: ScreeningSignal | null;
  workflow_origin: "USER_NOMINATION" | "AI_NOMINATION" | "PROGRAM_NOMINATION" | "OMI_SCREEN" | null;
  as_of_trade_date: string; cutoff: string; recorded_at: string; effective_at: string;
  assessment_status: string | null; reason_codes: string[]; evidence_hash: string;
};
export type ProposalSummaryList = {
  projection: "research.proposal_list.summary.v1"; evidence_included: false; execution_ready: false;
  as_of: string; items: ProposalSummary[]; limit: number; offset: number; has_more: boolean;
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
