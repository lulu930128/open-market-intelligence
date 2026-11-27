"""Read-only pre-v4 settings for preserved current-strategy evidence.

Owner: Research. Never used by settings GET/PUT or new daily configuration.
Remove only after all supported frozen observations/checkpoints have reached an
explicit terminal result and their command compatibility window is retired.
"""
import json
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.research.screening_contract import (
    DIRECTION_POLICY, ScreeningInput, StructureProximitySettings, ScreeningPlanSettings,
    ScreeningQualitySettings, MultiStrategySettings, ResearchDirectionSettings, RightPreparationSettings,
)
from app.research.trade_proposal import content_hash


class FrozenReversalSettings(StructureProximitySettings):
    lookback: int = Field(default=20, ge=5, le=120, strict=True)
    minimum_move_pct: float = Field(default=10, gt=0, le=80)
    minimum_deviation_atr: float = Field(default=1.5, gt=0, le=10)


class FrozenPlanSettings(ScreeningPlanSettings):
    stop_buffer_atr: float = Field(default=0.5, gt=0, le=5)


class FrozenQualitySettings(ScreeningQualitySettings):
    range_entry_mode: Literal["breakout", "retest"] = "retest"
    structure_break_margin_atr: float | None = Field(default=None, ge=0, le=3, exclude_if=lambda v: v is None)


class FrozenDirectionSettings(ResearchDirectionSettings):
    preparation: RightPreparationSettings | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("preparation", mode="before")
    @classmethod
    def normalize_preparation(cls, value):
        return value  # Historical absence is part of its immutable revision.


class FrozenStrategySettings(MultiStrategySettings):
    # Absent in this historical wire format. Explicit null/version values are
    # rejected by parse_frozen_settings, not silently upgraded to version 4.
    version: None = Field(default=None, exclude=True)
    reversal: FrozenReversalSettings = Field(default_factory=FrozenReversalSettings)
    plan: FrozenPlanSettings = Field(default_factory=FrozenPlanSettings)
    quality: FrozenQualitySettings
    directions: FrozenDirectionSettings


class FrozenFactorWeights(ScreeningInput):
    trend: float = Field(default=3, ge=0, le=10)
    momentum: float = Field(default=2, ge=0, le=10)
    rsi: float = Field(default=1, ge=0, le=10)
    directional_strength: float = Field(default=1, ge=0, le=10)
    money_flow: float = Field(default=1, ge=0, le=10)


class FrozenObservationSettings(ScreeningInput):
    automatic_analysis: bool = True
    minimum_score: float = Field(default=50, gt=0, le=100)
    daily_weight: float = Field(default=1, gt=0, le=10)
    weekly_weight: float = Field(default=1, gt=0, le=10)
    factors: FrozenFactorWeights = Field(default_factory=FrozenFactorWeights)
    screening: FrozenStrategySettings

    @model_validator(mode="after")
    def enabled_factors(self):
        if not any(self.factors.model_dump().values()):
            raise ValueError("AT_LEAST_ONE_TECHNICAL_FACTOR_REQUIRED")
        return self

    @property
    def revision(self):
        return content_hash({"policy": "tw.observation.screening.v1", **self.model_dump(mode="json")})


def parse_frozen_settings(raw, *, expected_revision=None, signal=None):
    """Validate exact frozen serialization; no defaults may rewrite its hash."""
    from app.research.observation_screening import TaiwanObservationSettings
    screening = raw.get("screening") if isinstance(raw, dict) else None
    if not isinstance(screening, dict):
        raise ValueError("FROZEN_SCREENING_SETTINGS_MISSING")
    if screening.get("version") == 4:
        policy = TaiwanObservationSettings.model_validate(raw)
    elif "version" not in screening:
        # These are the retained LEFT/RIGHT/consolidation algorithms, not the
        # retired score selector or older family implementations.
        if any(not isinstance(screening.get(k), dict) for k in ("quality", "directions", "left_reversal", "consolidation")):
            raise ValueError("FROZEN_SCREENING_ALGORITHM_UNSUPPORTED")
        policy = FrozenObservationSettings.model_validate(raw)
    else:
        raise ValueError("FROZEN_SCREENING_VERSION_UNSUPPORTED")
    if policy.model_dump(mode="json") != raw:
        raise ValueError("FROZEN_SCREENING_SERIALIZATION_CHANGED")
    if expected_revision is not None and policy.revision != expected_revision:
        raise ValueError("FROZEN_SCREENING_REVISION_MISMATCH")
    if signal is not None:
        if signal.policy != DIRECTION_POLICY or signal.settings_revision != policy.screening.revision:
            raise ValueError("SCREENING_SOURCE_PROVENANCE_MISMATCH")
        retained = {"reversal": signal.reversal_evidence, "trend": signal.right_trend,
                    "range": signal.consolidation, "volume": True}
        if not retained.get(signal.family):
            raise ValueError("FROZEN_SCREENING_ALGORITHM_UNSUPPORTED")
    return policy


def observation_policy(version):
    signal = version.strategy.screening
    if version.market != "TW" or version.contract_version != "research.observation.v1" or signal is None:
        raise ValueError("SCREENING_OBSERVATION_REQUIRED")
    for item in version.evidence.items:
        if item.source_ref != "research.stock_nomination.v1":
            continue
        frozen = json.loads(item.snapshot_json).get("observation", {})
        if "settings" in frozen:
            return parse_frozen_settings(frozen["settings"], expected_revision=frozen.get("settings_revision"), signal=signal)
    raise ValueError("FROZEN_SCREENING_SETTINGS_MISSING")
