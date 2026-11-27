"""Frozen screening rules shared by pre-entry monitoring and paper replay."""
from app.market.taiwan_price_rules import normalize_taiwan_stock_price


from pydantic import BaseModel, ConfigDict
from app.research.screening_contract import FamilyPlanQuality


class FrozenRiskBudget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", allow_inf_nan=False)
    risk_budget_twd: float
    max_notional_twd: float


class FrozenFamilyLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    reversal_plan: FamilyPlanQuality
    volume_plan: FamilyPlanQuality
    range_plan: FamilyPlanQuality


class FrozenTrendLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    trend_plan: FamilyPlanQuality


class FrozenScreeningRisk(BaseModel):
    """Read-only projection of immutable plan limits, never a selector configuration."""
    model_config = ConfigDict(frozen=True, extra="ignore", allow_inf_nan=False)
    minimum_turnover_twd: float
    plan: FrozenRiskBudget
    quality: FrozenFamilyLimits | None = None
    directions: FrozenTrendLimits | None = None


def entry_quality_failure(strategy, price, policy):
    """One frozen guard for current-price monitoring and hypothetical gap fills."""
    if policy.quality is None:
        return "SCREENING_FROZEN_QUALITY_MISSING"
    if strategy.screening.family == "trend" and policy.directions is None:
        return "SCREENING_FROZEN_TREND_SETTINGS_MISSING"
    quality = policy.directions.trend_plan if strategy.screening.family == "trend" else getattr(policy.quality, strategy.screening.family + "_plan")
    current, atr = float(price), strategy.management.entry_atr
    distance = abs(current - strategy.stop_price)
    first_move = strategy.direction * (strategy.targets[0].price - current)
    if (not quality.minimum_stop_atr <= distance / atr <= quality.maximum_stop_atr
            or first_move / atr < quality.minimum_target_atr
            or first_move < quality.minimum_first_target_rr * distance
            or abs(current - strategy.entry_price) / atr > quality.maximum_chase_atr
            or distance * strategy.shares > policy.plan.risk_budget_twd
            or current * strategy.shares > policy.plan.max_notional_twd):
        return "SCREENING_CURRENT_QUALITY_OUTSIDE_BOUNDS"
    return None


def close_invalidated(strategy, close, *, include_warning=False):
    if (strategy.management is not None and strategy.management.close_invalidation_action == "warning_only"
            and not include_warning):
        return False
    if strategy.management is not None:
        boundary = strategy.management.close_invalidation_level
    elif strategy.screening is not None:
        signal = strategy.screening
        boundary = (signal.metrics.get("upper" if signal.direction == 1 else "lower") if signal.family == "range"
            else signal.metrics.get("breakout_level") if signal.family == "volume" else None)
    else:
        boundary = None
    return boundary is not None and strategy.direction * (float(close) - float(boundary)) < 0


def next_stop(strategy, *, current_stop, entry, bar, first_target_taken):
    """Only the next bar can use protection established by this completed bar."""
    management = strategy.management
    if management is None or not first_target_taken:
        return current_stop
    sign = strategy.direction
    candidates = [current_stop]
    if management.after_first_target == "breakeven":
        candidates.append(entry)
    if management.trailing_atr is not None:
        extreme = bar.high_price if sign == 1 else bar.low_price
        candidates.append(extreme - sign * management.entry_atr * management.trailing_atr)
    value = max(candidates) if sign == 1 else min(candidates)
    return normalize_taiwan_stock_price(value, direction="down" if sign == 1 else "up")
