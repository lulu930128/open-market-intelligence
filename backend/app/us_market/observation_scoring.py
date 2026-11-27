"""US watchlist factor scoring; Taiwan selection is owned by current research strategies."""
import math
from pydantic import Field, model_validator
from app.research.trade_proposal import FrozenInput, content_hash
POLICY = "tw.observation.screening.v1"  # Persisted US settings hash namespace; not a TW evaluator.


class FactorWeights(FrozenInput):
    trend: float = Field(default=3, ge=0, le=10)
    momentum: float = Field(default=2, ge=0, le=10)
    rsi: float = Field(default=1, ge=0, le=10)
    directional_strength: float = Field(default=1, ge=0, le=10)
    money_flow: float = Field(default=1, ge=0, le=10)


class USScoreSettings(FrozenInput):
    automatic_analysis: bool = True
    minimum_score: float = Field(default=50, gt=0, le=100)
    daily_weight: float = Field(default=1, gt=0, le=10)
    weekly_weight: float = Field(default=1, gt=0, le=10)
    factors: FactorWeights = Field(default_factory=FactorWeights)

    @model_validator(mode="after")
    def enabled_factors(self):
        if not any(self.factors.model_dump().values()):
            raise ValueError("AT_LEAST_ONE_TECHNICAL_FACTOR_REQUIRED")
        return self

    @property
    def revision(self):
        return content_hash({"policy": POLICY, **self.model_dump(mode="json")})


class USObservationSettings(USScoreSettings):
    minimum_average_volume: float = Field(default=10_000, ge=0, le=1_000_000_000)
    minimum_average_turnover: float = Field(default=250_000, ge=0, le=1_000_000_000_000)
    minimum_active_sessions: int = Field(default=15, ge=1, le=20)


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _sign(value):
    return 1 if value > 0 else -1 if value < 0 else 0


def score_point(point, parameters):
    """Use the existing canonical indicators and user-configured indicator periods."""
    def get(group, key):
        return _number((point.get(group) or {}).get(key))
    close = _number(point.get("close"))
    ma = [get("ma", key) for key in (parameters.ma_short_key, parameters.ma_medium_key, parameters.ma_long_key)]
    histogram = get("macd", "histogram")
    rsi = get("rsi", parameters.rsi_key)
    adx, plus, minus = [get("adx", key) for key in (parameters.adx_key, parameters.plus_di_key, parameters.minus_di_key)]
    mfi = get("mfi", parameters.mfi_key)
    return {
        "trend": sum((_sign(close - ma[1]), _sign(ma[0] - ma[1]), _sign(ma[1] - ma[2]))) / 3
            if close is not None and all(v is not None for v in ma) else None,
        "momentum": _sign(histogram) if histogram is not None else None,
        "rsi": (1 if parameters.rsi_bull_min <= rsi < parameters.rsi_overheated_at else
                -1 if rsi < parameters.rsi_weak_below else 0) if rsi is not None else None,
        "directional_strength": (_sign(plus - minus) if adx >= parameters.adx_trend_threshold else 0)
            if all(v is not None for v in (adx, plus, minus)) else None,
        "money_flow": (1 if parameters.mfi_inflow_min <= mfi <= parameters.mfi_inflow_max else
                       -1 if mfi < parameters.mfi_outflow_below else 0) if mfi is not None else None,
    }


def evaluate_scores(points, *, parameters, policy: USObservationSettings, quality):
    components, missing = [], []
    numerator = denominator = 0.0
    for frame, frame_weight in (("daily", policy.daily_weight), ("weekly", policy.weekly_weight)):
        if quality.get(frame) is not True:
            missing.append(frame.upper() + "_TECHNICAL_NOT_USABLE")
        factors = score_point(points.get(frame, {}), parameters)
        for factor, weight in policy.factors.model_dump().items():
            if weight == 0:
                continue
            value = factors[factor]
            total_weight = weight * frame_weight
            components.append({"timeframe": frame, "factor": factor, "value": value,
                               "weight": total_weight, "contribution": value * total_weight if value is not None else None})
            if value is None:
                missing.append(frame.upper() + "_" + factor.upper() + "_MISSING")
            else:
                numerator += value * total_weight
            denominator += total_weight
    signed = None if missing else round(100 * numerator / denominator, 6)
    return {"policy": "us.observation.screening.v1", "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "signed_score": signed,
        "minimum_score": policy.minimum_score, "components": components,
        "missing": missing, "decision_usable": not missing,
        "qualified_directions": [] if signed is None else [side for side, sign in (("long", 1), ("short", -1))
            if sign * signed >= policy.minimum_score]}


