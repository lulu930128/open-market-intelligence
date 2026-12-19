"""Versioned TW screening inputs and frozen observations; no IO or trade authority."""
from datetime import date
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.research.screening_consolidation_contract import ConsolidationSettings, ConsolidationEvidence
from app.research.screening_structures import MarketStructure

ScreeningFamily = Literal["reversal", "volume", "range", "trend"]
ScreeningSubtype = Literal["volume_anomaly", "accumulation_launch"]
ResearchCategory = Literal["LEFT_LONG", "LEFT_SHORT", "RIGHT_LONG", "RIGHT_SHORT",
    "CONSOLIDATION_LONG", "CONSOLIDATION_SHORT", "CONSOLIDATION_UNDECIDED"]
SCREENING_POLICY = "tw.screening.three_families.v1"
QUALITY_POLICY = "tw.screening.three_families.v2"
DIRECTION_POLICY = "tw.screening.research_directions.v3"
QUALITY_POLICIES = (QUALITY_POLICY, DIRECTION_POLICY)
# Fixed research retains the user's cash-market selection limits as context.
FIXED_SELECTION_LIMITS = frozenset({"SHORT_PRICE_CAP", "LIQUIDITY_BELOW_MINIMUM"})
SHORT_PRICE_ADVISORY = "金額過大不宜作空"
RESEARCH_CATEGORIES = {
    ("reversal", 1): "LEFT_LONG", ("reversal", -1): "LEFT_SHORT",
    ("trend", 1): "RIGHT_LONG", ("trend", -1): "RIGHT_SHORT",
    ("range", 1): "CONSOLIDATION_LONG", ("range", -1): "CONSOLIDATION_SHORT",
    ("range", 0): "CONSOLIDATION_UNDECIDED",
}


def current_screening_observation(version):
    """Frozen provenance determines command support; historical reads stay intact."""
    if version.market != "TW" or version.contract_version != "research.observation.v1":
        return False
    signal = version.strategy.screening
    if signal is None or signal.policy != DIRECTION_POLICY:
        return False
    for item in version.evidence.items:
        snapshot = json.loads(item.snapshot_json)
        node = snapshot
        for key in ("observation", "settings", "screening"):
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get("version") == 4:
            return True
    from app.research.screening_frozen_settings import observation_policy
    try:
        observation_policy(version)
        return True
    except (ValueError, TypeError, KeyError):
        return False


class ScreeningInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class StructureProximitySettings(ScreeningInput):
    enabled: bool = True
    structure_distance_atr: float = Field(default=1, gt=0, le=5)


class VolumeSettings(ScreeningInput):
    enabled: bool = True
    lookback: int = Field(default=20, ge=5, le=120, strict=True)
    minimum_rvol: float = Field(default=2, gt=1, le=20)
    strong_close_fraction: float = Field(default=0.7, gt=0.5, lt=1)


class RangeSettings(ScreeningInput):
    enabled: bool = True
    lookback: int = Field(default=20, ge=10, le=120, strict=True)
    minimum_touches: int = Field(default=2, ge=2, le=10, strict=True)
    touch_spacing: int = Field(default=3, ge=1, le=20, strict=True)
    edge_tolerance_atr: float = Field(default=0.5, gt=0, le=2)
    minimum_width_atr: float = Field(default=2, gt=0, le=10)
    maximum_width_atr: float = Field(default=12, gt=0, le=50)
    breakout_margin_atr: float = Field(default=0.2, ge=0, le=3)
    followup_sessions: int = Field(default=10, ge=1, le=40, strict=True)
    maximum_age_sessions: int = Field(default=60, ge=5, le=120, strict=True)

    @model_validator(mode="after")
    def coherent_window(self):
        if self.minimum_width_atr >= self.maximum_width_atr:
            raise ValueError("RANGE_WIDTH_BOUNDS_REVERSED")
        if 1 + (self.minimum_touches - 1) * self.touch_spacing > self.lookback:
            raise ValueError("RANGE_TOUCHES_EXCEED_WINDOW")
        return self


class ScreeningPlanSettings(ScreeningInput):
    minimum_weighted_gross_rr: float = Field(default=1.5, ge=0, le=10)
    risk_budget_twd: float = Field(default=10000, gt=0, le=10000000)
    lot_size: Literal[1, 1000] = 1000
    max_notional_twd: float = Field(default=1000000, gt=0, le=100000000)
    holding_sessions: Literal[20, 40] = 20
    entry_validity_sessions: int = Field(default=5, ge=1, le=20, strict=True)


class FamilyPlanQuality(ScreeningInput):
    stop_buffer_atr: float = Field(default=1, gt=0, le=5)
    minimum_stop_atr: float = Field(default=1, gt=0, le=10)
    maximum_stop_atr: float = Field(default=4, gt=0, le=20)
    minimum_target_atr: float = Field(default=1.5, gt=0, le=20)
    minimum_first_target_rr: float = Field(default=1, gt=0, le=10)
    first_target_fraction: float = Field(default=0.5, gt=0, lt=1)
    maximum_chase_atr: float = Field(default=1, gt=0, le=10)

    @model_validator(mode="after")
    def ordered_distances(self):
        if self.minimum_stop_atr > self.maximum_stop_atr:
            raise ValueError("SCREENING_STOP_BOUNDS_REVERSED")
        return self


class ScreeningQualitySettings(ScreeningInput):
    version: Literal[2] = 2
    reversal_entry_mode: Literal["structure_probe", "reclaim"] = "structure_probe"
    structure_maximum_age_sessions: int = Field(default=60, ge=5, le=120, strict=True)
    reclaim_margin_atr: float = Field(default=0.2, ge=0, le=3)
    structure_break_margin_atr: float = Field(default=0.2, ge=0, le=3)
    volume_entry_mode: Literal["breakout", "retest"] = "breakout"
    volume_followup_sessions: int = Field(default=10, ge=1, le=40, strict=True)
    volume_breakout_margin_atr: float = Field(default=0.2, ge=0, le=3)
    range_minimum_alternations: int = Field(default=3, ge=2, le=20, strict=True)
    reversal_plan: FamilyPlanQuality = Field(default_factory=FamilyPlanQuality)
    volume_plan: FamilyPlanQuality = Field(default_factory=FamilyPlanQuality)
    range_plan: FamilyPlanQuality = Field(default_factory=FamilyPlanQuality)
    after_first_target: Literal["original", "breakeven"] = "breakeven"
    trailing_atr: float | None = Field(default=2.5, gt=0, le=10)
    time_exit_sessions: int | None = Field(default=None, ge=1, le=40, strict=True)
    maximum_turnover_participation: float = Field(default=0.05, gt=0, le=0.2)
    liquidity_lookback: int = Field(default=20, ge=5, le=120, strict=True)


class ScreeningManagement(ScreeningInput):
    version: Literal[2] = 2
    entry_atr: float = Field(gt=0)
    close_invalidation_level: float | None = Field(default=None, gt=0)
    after_first_target: Literal["original", "breakeven"] = "breakeven"
    trailing_atr: float | None = Field(default=None, gt=0, le=10)
    time_exit_sessions: int | None = Field(default=None, ge=1, le=40, strict=True)
    close_invalidation_action: Literal["warning_only"] | None = Field(default=None, exclude_if=lambda value: value is None)


class LeftReversalSettings(ScreeningInput):
    version: Literal[1] = 1
    atr_baseline: Literal["prior", "median"] = "prior"
    median_atr_sessions: int = Field(default=20, ge=5, le=60, strict=True)
    history_sessions: int = Field(default=252, ge=60, le=350, strict=True)
    minimum_samples: int = Field(default=60, ge=20, le=252, strict=True)
    tail_probability: float = Field(default=0.05, gt=0, le=0.25)
    touch_tolerance_atr: float = Field(default=0.25, ge=0, le=1)
    rebound_atr: float = Field(default=0.5, gt=0, le=5)
    pressure_rvol: float = Field(default=1.5, gt=1, le=10)
    maximum_followup_sessions: int = Field(default=40, ge=10, le=120, strict=True)

    @model_validator(mode="after")
    def sufficient_window(self):
        if self.minimum_samples > self.history_sessions:
            raise ValueError("LEFT_HISTORY_SHORTER_THAN_MINIMUM_SAMPLES")
        return self


class ReturnDistribution(ScreeningInput):
    sessions: Literal[3, 5, 10, 20]
    status: Literal["available", "data_unknown"]
    current_return_pct: float | None = None
    sample_count: int = 0
    excluded_sample_count: int = 0
    sample_start: date | None = None
    sample_end: date | None = None
    mean_pct: float | None = None
    standard_deviation_pct: float | None = None
    percentile: float | None = None
    z_score: float | None = None
    lower_quantile_pct: float | None = None
    upper_quantile_pct: float | None = None
    reason_codes: tuple[str, ...] = ()


class ReversalReaction(ScreeningInput):
    status: Literal["not_touched", "tracking", "rebounded", "stalled", "invalidated", "expired", "data_unknown"]
    first_touch_date: date | None = None
    completed_sessions: int | None = None
    reference_atr: float | None = None
    reference_price: float | None = None
    mfe_atr: float | None = None
    latest_response_atr: float | None = None
    touch_count: int | None = None
    retest_count: int | None = None
    latest_rvol: float | None = None
    range_ratio: float | None = None
    close_breach_date: date | None = None
    checkpoints: dict[str, str] = Field(default_factory=dict)
    reason_codes: tuple[str, ...] = ()
    action: Literal["review_only"] = "review_only"


class ReversalEvidence(ScreeningInput):
    version: Literal["tw.left_reversal.v1"] = "tw.left_reversal.v1"
    atr_current: float | None = None
    atr_prior: float | None = None
    atr_median: float | None = None
    atr_baseline: float | None = None
    atr_baseline_kind: Literal["prior", "median"]
    atr_expansion_ratio: float | None = None
    atr_pct: float | None = None
    distributions: tuple[ReturnDistribution, ...] = ()
    conditions: dict[str, Literal["pass", "fail", "unknown"]] = Field(default_factory=dict)
    candle: dict[str, float | None] = Field(default_factory=dict)
    benchmark: dict[str, float | bool | None] = Field(default_factory=dict)
    reaction: ReversalReaction | None = None
    price_basis: str = "unknown"
    basis_revision: str | None = None
    limitations: tuple[str, ...] = ("OVERLAPPING_RETURN_WINDOWS_ARE_NOT_INDEPENDENT_TRADES", "RESEARCH_ONLY")


class PriceResearchScenario(ScreeningInput):
    scenario_id: Literal["S1", "S2", "R1", "R2"]
    zone_id: str
    evidence_ids: tuple[str, ...]
    lower_bound: float
    upper_bound: float
    entry: float
    invalidation: float
    stop: float
    stop_buffer_atr: float
    risk_per_share: float
    targets: tuple[float, ...]
    target_zone_ids: tuple[str, ...]
    target_gross_rr: tuple[float, ...]
    theoretical_weighted_gross_rr: float | None = None
    invalidated: bool
    qualification: Literal["qualified_geometry", "watching", "data_unknown"]
    suggested_shares: int | None = None
    gross_risk_twd: float | None = None
    reason_codes: tuple[str, ...]
    obstacles: tuple[str, ...] = ()
    entry_mode: Literal["breakout", "retest", "continuation"] | None = Field(default=None, exclude_if=lambda value: value is None)


class PriceResearch(ScreeningInput):
    version: Literal["tw.left_price_research.v1", "tw.right_price_research.v1", "tw.consolidation_price_research.v1"] = "tw.left_price_research.v1"
    status: Literal["available", "data_unknown"]
    basis_revision: str | None = None
    scenarios: tuple[PriceResearchScenario, ...] = ()
    reason_codes: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ("PRICE_RESEARCH_IS_NOT_TRADE_ELIGIBILITY", "NET_COSTS_AND_KGI_FEASIBILITY_UNKNOWN", "NO_AUTOMATIC_STOP_WIDENING")


CLOSED_OBSERVATION_STATES = frozenset({"invalidated", "expired"})
STRATEGY_ONLY_MAP_REASONS = frozenset({"CONSOLIDATION_DIRECTION_UNCONFIRMED"} | {
    f"{side}_{reason}" for side in ("LEFT", "RIGHT", "CONSOLIDATION")
    for reason in ("TRUE_STRUCTURE_ZONE_MISSING", "VALID_STRUCTURAL_STOP_UNKNOWN", "SECOND_STRUCTURE_UNKNOWN")
})


def observation_map_demand(state, price_status, reasons):
    """Only a live research question with an input gap needs a new publication."""
    if state in CLOSED_OBSERVATION_STATES:
        return "not_required_closed"
    if price_status == "available":
        return "frozen_available"
    if price_status != "data_unknown":
        return "not_requested"
    blockers = set(reasons) - STRATEGY_ONLY_MAP_REASONS
    if not blockers and reasons:
        return "strategy_condition_unresolved"
    if blockers and all(code.startswith(("SNAPSHOT_", "PRICE_MAP_")) or code.endswith("_PRICE_MAP_UNKNOWN")
                        for code in blockers):
        return "publication_required"
    # A map alone cannot requalify daily bars, technical inputs, source times
    # or corporate actions. Unknown reason codes also require owner review.
    return "input_unresolved"


class RightPreparationSettings(ScreeningInput):
    near_fraction: float = Field(default=0.20, gt=0, le=0.5)
    minimum_range_atr: float = Field(default=0.5, gt=0, le=5)
    minimum_breakout_rvol: float = Field(default=1.3, gt=1, le=10)
    strong_close_fraction: float = Field(default=0.6, gt=0.5, lt=1)
    compression_ratio: float = Field(default=0.85, gt=0, le=1)


class SwingAnchor(ScreeningInput):
    kind: Literal["high", "low"]
    pivot_date: date
    confirmed_date: date
    price: float = Field(gt=0)
    scale: str = "owner_confirmed"


class FibonacciProjection(ScreeningInput):
    status: Literal["available", "data_unknown"]
    low: SwingAnchor | None = None
    high: SwingAnchor | None = None
    retracements: dict[str, float] = Field(default_factory=dict)
    extensions: dict[str, float] = Field(default_factory=dict)
    aligned_zone_ids: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    alignment_status: Literal["unconfirmed", "aligned"] = "unconfirmed"
    reason_codes: tuple[str, ...] = ()


class RightTrendEvidence(ScreeningInput):
    version: Literal["tw.right_preparation.v1"] = "tw.right_preparation.v1"
    phase: Literal["WATCHING", "NEAR_TRIGGER", "CLOSE_CONFIRMED", "PRICE_BREAKOUT_VOLUME_UNCONFIRMED", "VOLUME_UNKNOWN", "CLOSE_LOCATION_UNCONFIRMED", "INVALIDATED", "DATA_UNKNOWN"]
    proximity_status: Literal["valid", "outside_range", "unreliable", "data_unknown"]
    proximity_fraction: float | None = Field(default=None, ge=0, le=1)
    upper: float
    lower: float
    trigger: float
    range_start: date
    range_end: date
    range_method: Literal["prior_window", "confirmed_swing_pullback_envelope"]
    structure_labels: tuple[str, ...] = ()
    conditions: dict[str, Literal["pass", "fail", "unknown"]] = Field(default_factory=dict)
    measurements: dict[str, float | None] = Field(default_factory=dict)
    anchors: tuple[SwingAnchor, ...] = ()
    fibonacci: FibonacciProjection
    price_basis: str = "unknown"
    basis_revision: str | None = None
    technical_revision: str | None = None
    invalidation_reasons: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ("POST_CLOSE_PREPARATION_NOT_EXECUTABLE", "FIBONACCI_IS_PROJECTION_NOT_SUPPORT", "OVERLAPPING_DAILY_SNAPSHOTS_NOT_INDEPENDENT_TRADES")


class ResearchDirectionSettings(ScreeningInput):
    version: Literal[3] = 3
    trend_enabled: bool = True
    trend_lookback: int = Field(default=20, ge=5, le=120, strict=True)
    trend_slope_sessions: int = Field(default=3, ge=1, le=20, strict=True)
    trend_breakout_margin_atr: float = Field(default=0.2, ge=0, le=3)
    trend_structure_distance_atr: float = Field(default=3, gt=0, le=10)
    consolidation_volume_lookback: int = Field(default=20, ge=5, le=120, strict=True)
    consolidation_minimum_rvol: float = Field(default=1.3, gt=1, le=10)
    consolidation_close_fraction: float = Field(default=0.6, gt=0.5, lt=1)
    trend_plan: FamilyPlanQuality = Field(default_factory=lambda: FamilyPlanQuality(maximum_chase_atr=2))
    preparation: RightPreparationSettings = Field(default_factory=RightPreparationSettings)

    @field_validator("preparation", mode="before")
    @classmethod
    def normalize_preparation(cls, value):
        # An omitted/null preparation uses the same defaults as the evaluator.
        return RightPreparationSettings() if value is None else value


class AccumulationSettings(ScreeningInput):
    """Independent event research starting values, not fitted performance claims."""
    enabled: bool = True
    lookback: int = Field(default=20, ge=10, le=120, strict=True)
    maximum_width_pct: float = Field(default=18, gt=0, le=100)
    minimum_preparation_signals: int = Field(default=2, ge=1, le=4, strict=True)
    contraction_ratio: float = Field(default=0.85, gt=0, le=1)
    minimum_rvol: float = Field(default=1.8, gt=1, le=20)
    minimum_change_pct: float = Field(default=2, gt=0, le=30)
    minimum_body_atr: float = Field(default=0.8, gt=0, le=5)
    strong_close_fraction: float = Field(default=0.65, gt=0.5, lt=1)
    breakout_margin_atr: float = Field(default=0.1, ge=0, le=3)
    followup_sessions: int = Field(default=10, ge=1, le=40, strict=True)
    history_sessions: int = Field(default=400, ge=60, le=5000, strict=True)
    minimum_similarity: float = Field(default=0.65, ge=0, le=1)
    minimum_samples: int = Field(default=5, ge=2, le=100, strict=True)
    giveback_fraction: float = Field(default=0.5, gt=0, le=1)
    risk_warning_rate: float = Field(default=0.5, gt=0, le=1)


class EventOutcome(ScreeningInput):
    sessions: Literal[1, 3, 5, 10, 20]
    status: Literal["complete", "immature", "missing"]
    end_date: date | None = None
    reference_close: float | None = None
    end_close: float | None = None
    maximum_high: float | None = None
    minimum_low: float | None = None
    close_return_pct: float | None = None
    mfe_pct: float | None = None
    mae_pct: float | None = None
    below_breakout: bool | None = None
    below_launch: bool | None = None
    giveback: bool | None = None


class SimilarEvent(ScreeningInput):
    event_date: date
    similarity: float = Field(ge=0, le=1)
    feature_distances: dict[str, float]
    features: dict[str, float]
    outcomes: tuple[EventOutcome, ...]


class EventHorizonSummary(ScreeningInput):
    sessions: Literal[1, 3, 5, 10, 20]
    sample_count: int
    immature_count: int
    missing_count: int
    sufficient: bool
    mean_return_pct: float | None = None
    median_return_pct: float | None = None
    mean_mfe_pct: float | None = None
    mean_mae_pct: float | None = None
    breakout_sample_count: int = 0
    below_breakout_rate: float | None = None
    below_launch_rate: float | None = None
    giveback_rate: float | None = None


class EventHistory(ScreeningInput):
    version: Literal["tw.accumulation.history.v1"] = "tw.accumulation.history.v1"
    status: Literal["available", "insufficient_samples", "data_blocked", "not_triggered"]
    as_of: date
    from_date: date | None = None
    input_bar_count: int = 0
    requested_bar_count: int = 0
    evaluated_count: int = 0
    excluded_overlap_count: int = 0
    excluded_input_count: int = 0
    matching_count: int = 0
    price_basis: str = "unknown"
    basis_revision: str | None = None
    technical_revision: str | None = None
    warnings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    horizons: tuple[EventHorizonSummary, ...] = ()
    events: tuple[SimilarEvent, ...] = ()
    events_included: bool = True


class MultiStrategySettings(ScreeningInput):
    version: Literal[4] = 4
    minimum_turnover_twd: float = Field(default=5000000, ge=0, le=100000000000)
    reversal: StructureProximitySettings = Field(default_factory=StructureProximitySettings)
    volume: VolumeSettings = Field(default_factory=VolumeSettings)
    range: RangeSettings = Field(default_factory=RangeSettings)
    plan: ScreeningPlanSettings = Field(default_factory=ScreeningPlanSettings)
    quality: ScreeningQualitySettings = Field(default_factory=ScreeningQualitySettings)
    directions: ResearchDirectionSettings = Field(default_factory=ResearchDirectionSettings)
    accumulation: AccumulationSettings | None = Field(default=None, exclude_if=lambda value: value is None)
    left_reversal: LeftReversalSettings = Field(default_factory=LeftReversalSettings)
    consolidation: ConsolidationSettings = Field(default_factory=ConsolidationSettings)

    @model_validator(mode="after")
    def quality_window(self):
        if self.quality and (self.quality.range_minimum_alternations * self.range.touch_spacing >= self.range.lookback
                or self.quality.time_exit_sessions is not None
                and self.quality.time_exit_sessions > self.plan.holding_sessions):
            raise ValueError("SCREENING_QUALITY_WINDOW_TOO_SHORT")
        return self

    @property
    def revision(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()


class ScreeningSignal(ScreeningInput):
    policy: Literal["tw.screening.three_families.v1", "tw.screening.three_families.v2", "tw.screening.research_directions.v3"] = DIRECTION_POLICY
    family: ScreeningFamily
    research_category: ResearchCategory | None = Field(default=None, exclude_if=lambda value: value is None)
    event_subtype: Literal["accumulation_launch"] | None = Field(default=None, exclude_if=lambda value: value is None)
    event_history: EventHistory | None = Field(default=None, exclude_if=lambda value: value is None)
    reversal_evidence: ReversalEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    price_research: PriceResearch | None = Field(default=None, exclude_if=lambda value: value is None)
    right_trend: RightTrendEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    consolidation: ConsolidationEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    market_structure: MarketStructure | None = Field(default=None, exclude_if=lambda value: value is None)
    settings_revision: str
    event_id: str = Field(min_length=1)
    direction: Literal[-1, 0, 1]
    state: Literal["watching", "near_trigger", "triggered", "confirmed", "retest_held", "invalidated", "expired"]
    label: str = Field(min_length=1)
    basis_date: date
    anchor_start: date
    anchor_end: date
    trigger_date: date | None = None
    rank_value: float
    metrics: dict[str, float | str | None]
    reason_codes: tuple[str, ...]
    counter_evidence: tuple[str, ...]
    plan_ready: bool = False

    @model_validator(mode="after")
    def known_dates(self):
        if self.policy != DIRECTION_POLICY and self.family != "volume":
            raise ValueError("RETIRED_SCREENING_POLICY")
        if self.consolidation is not None:
            phase = self.consolidation.phase
            states = {"WATCHING": "watching", "BREAKOUT_ATTEMPT": "watching", "BREAKOUT_CONFIRMED": "confirmed",
                "RETEST_HELD": "retest_held", "FAILED_BREAKOUT": "invalidated", "INVALIDATED": "invalidated", "EXPIRED": "expired"}
            confirmed = phase in {"BREAKOUT_CONFIRMED", "RETEST_HELD"}
            modes = ("breakout",) if phase == "BREAKOUT_CONFIRMED" else ("retest",) if phase == "RETEST_HELD" else ()
            if (self.family != "range" or self.market_structure is None or self.state != states[phase]
                    or self.policy != DIRECTION_POLICY
                    or self.plan_ready != confirmed or confirmed and (not self.direction or not self.trigger_date)
                    or phase in {"WATCHING", "BREAKOUT_ATTEMPT"} and self.direction != 0
                    or self.consolidation.research_entry_modes != modes
                    or (self.consolidation.plan_eligibility == "requires_price_research") != confirmed
                    or confirmed and self.consolidation.observed_breakout_direction != self.direction
                    or any(t.date > self.basis_date for t in self.consolidation.transitions)):
                raise ValueError("CONSOLIDATION_AXES_MISMATCH")
        if self.market_structure and (self.market_structure.start > self.market_structure.end
                or self.market_structure.end > self.basis_date or self.market_structure.upper <= self.market_structure.lower):
            raise ValueError("SCREENING_MARKET_STRUCTURE_INVALID")
        if self.reversal_evidence is not None and self.family != "reversal":
            raise ValueError("LEFT_RESEARCH_REQUIRES_REVERSAL_FAMILY")
        if self.right_trend is not None and (self.family != "trend" or
                self.plan_ready != (self.right_trend.phase == "CLOSE_CONFIRMED")):
            raise ValueError("RIGHT_RESEARCH_CONFIRMATION_MISMATCH")
        if self.right_trend is not None:
            right = self.right_trend
            if (self.plan_ready and self.state != "confirmed" or
                    right.phase == "NEAR_TRIGGER" and self.state != "near_trigger" or
                    right.proximity_status == "valid" and (right.upper <= right.lower or right.proximity_fraction is None) or
                    right.proximity_status != "valid" and right.proximity_fraction is not None):
                raise ValueError("RIGHT_RESEARCH_STATE_OR_PROXIMITY_MISMATCH")
            if any(p.pivot_date > p.confirmed_date or p.confirmed_date > self.basis_date for p in right.anchors):
                raise ValueError("RIGHT_SWING_NOT_YET_CONFIRMED")
        if self.price_research is not None and self.family not in {"reversal", "trend"} and self.consolidation is None:
            raise ValueError("PRICE_RESEARCH_REQUIRES_DIRECTIONAL_FAMILY")
        if self.event_subtype and (self.family != "volume" or self.research_category is not None or self.plan_ready):
            raise ValueError("ACCUMULATION_EVENT_IS_RESEARCH_ONLY")
        if self.event_history and not self.event_subtype:
            raise ValueError("EVENT_HISTORY_REQUIRES_SUBTYPE")
        expected = RESEARCH_CATEGORIES.get((self.family, self.direction)) if self.policy == DIRECTION_POLICY else None
        if self.research_category != expected or self.family == "trend" and self.policy != DIRECTION_POLICY:
            raise ValueError("SCREENING_RESEARCH_CATEGORY_MISMATCH")
        if self.policy == DIRECTION_POLICY and self.family != "volume" and expected is None:
            raise ValueError("SCREENING_RESEARCH_DIRECTION_REQUIRED")
        if not self.anchor_start <= self.anchor_end <= self.basis_date:
            raise ValueError("SCREENING_ANCHOR_AFTER_BASIS")
        if self.trigger_date and not self.anchor_end <= self.trigger_date <= self.basis_date:
            raise ValueError("SCREENING_TRIGGER_OUTSIDE_WINDOW")
        if self.plan_ready and (self.direction == 0 or self.state in {"watching", "near_trigger", "invalidated", "expired"}):
            raise ValueError("SCREENING_OBSERVATION_CANNOT_IMPLY_PLAN")
        return self

    @property
    def plan_version(self):
        return 3 if self.policy == DIRECTION_POLICY else 2 if self.policy == QUALITY_POLICY else 1
