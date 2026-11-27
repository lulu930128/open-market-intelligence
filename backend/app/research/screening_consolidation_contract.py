"""Additive consolidation axes, kept independent of the frozen legacy signal."""
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ConsolidationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class ConsolidationSettings(ConsolidationInput):
    version: Literal[1] = 1
    coil_width_ratio: float = Field(default=0.85, gt=0, lt=1)
    coil_boundary_move_atr: float = Field(default=0.2, gt=0, le=3)
    contraction_range_ratio: float = Field(default=0.85, gt=0, lt=1)
    contraction_volume_ratio: float = Field(default=0.85, gt=0, lt=1)
    background_sessions: int = Field(default=20, ge=5, le=120, strict=True)
    background_move_atr: float = Field(default=1, gt=0, le=10)


ConsolidationPhase = Literal["WATCHING", "BREAKOUT_ATTEMPT", "BREAKOUT_CONFIRMED", "RETEST_HELD", "FAILED_BREAKOUT", "INVALIDATED", "EXPIRED"]


class ConsolidationTransition(ConsolidationInput):
    date: date
    phase: ConsolidationPhase
    observed_direction: Literal[-1, 0, 1]
    close: float
    reference_atr: float
    rvol: float | None
    close_fraction: float | None
    reason_codes: tuple[str, ...]


class ConsolidationEvidence(ConsolidationInput):
    version: Literal["tw.consolidation.v1"] = "tw.consolidation.v1"
    patterns: tuple[Literal["BOX", "COIL", "CONTRACTION"], ...]
    background: Literal["uptrend_pause", "downtrend_pause", "neutral", "unknown"]
    phase: ConsolidationPhase
    observed_breakout_direction: Literal[-1, 0, 1]
    conditions: dict[str, Literal["pass", "fail", "unknown"]]
    measurements: dict[str, float | None]
    quality_reasons: tuple[str, ...]
    transitions: tuple[ConsolidationTransition, ...]
    research_entry_modes: tuple[Literal["breakout", "retest"], ...] = ()
    plan_eligibility: Literal["observation_only", "requires_price_research"] = "observation_only"
    limitations: tuple[str, ...] = ("BACKGROUND_IS_PRE_STRUCTURE_NOT_PREDICTION", "QUALITY_IS_NOT_A_TRADE_GATE", "CONFIRMATION_IS_NOT_TRADE_ELIGIBILITY", "RESEARCH_ONLY")
