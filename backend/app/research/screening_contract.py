"""Versioned TW screening inputs and frozen observations; no IO or trade authority."""
from datetime import date
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ScreeningFamily = Literal["reversal", "volume", "range"]
SCREENING_POLICY = "tw.screening.three_families.v1"
QUALITY_POLICY = "tw.screening.three_families.v2"


class ScreeningInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class ReversalSettings(ScreeningInput):
    enabled: bool = True
    lookback: int = Field(default=20, ge=5, le=120, strict=True)
    minimum_move_pct: float = Field(default=10, gt=0, le=80)
    minimum_deviation_atr: float = Field(default=1.5, gt=0, le=10)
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
    stop_buffer_atr: float = Field(default=0.5, gt=0, le=5)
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
    volume_entry_mode: Literal["breakout", "retest"] = "breakout"
    volume_followup_sessions: int = Field(default=10, ge=1, le=40, strict=True)
    volume_breakout_margin_atr: float = Field(default=0.2, ge=0, le=3)
    range_entry_mode: Literal["breakout", "retest"] = "retest"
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


class MultiStrategySettings(ScreeningInput):
    minimum_turnover_twd: float = Field(default=5000000, ge=0, le=100000000000)
    reversal: ReversalSettings = Field(default_factory=ReversalSettings)
    volume: VolumeSettings = Field(default_factory=VolumeSettings)
    range: RangeSettings = Field(default_factory=RangeSettings)
    plan: ScreeningPlanSettings = Field(default_factory=ScreeningPlanSettings)
    # Opt-in: old settings and evidence hashes must not gain default fields.
    quality: ScreeningQualitySettings | None = Field(default=None, exclude_if=lambda value: value is None)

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
    policy: Literal["tw.screening.three_families.v1", "tw.screening.three_families.v2"] = SCREENING_POLICY
    family: ScreeningFamily
    settings_revision: str
    event_id: str = Field(min_length=1)
    direction: Literal[-1, 0, 1]
    state: Literal["watching", "triggered", "confirmed", "retest_held", "invalidated", "expired"]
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
        if not self.anchor_start <= self.anchor_end <= self.basis_date:
            raise ValueError("SCREENING_ANCHOR_AFTER_BASIS")
        if self.trigger_date and not self.anchor_end <= self.trigger_date <= self.basis_date:
            raise ValueError("SCREENING_TRIGGER_OUTSIDE_WINDOW")
        if self.plan_ready and (self.direction == 0 or self.state in {"watching", "invalidated", "expired"}):
            raise ValueError("SCREENING_OBSERVATION_CANNOT_IMPLY_PLAN")
        return self
