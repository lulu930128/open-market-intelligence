"""Single TW selection entry: current strategies and independent volume events only."""
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research.screening_primitives import _day, number
from app.research.screening_left_reversal import evaluate_left_reversal
from app.research.screening_right_trend import evaluate_right_trend
from app.research.screening_consolidation import evaluate_consolidation
from app.research.screening_volume import evaluate_volume
from app.research.screening_accumulation import evaluate_accumulation
from app.research.screening_structures import relate_structures


def evaluate_screens(*, symbol, points, swings, parameters, settings: MultiStrategySettings,
                     previous_range: ScreeningSignal | None = None, blocked_families=None,
                     previous_volume: ScreeningSignal | None = None,
                     previous_accumulation: ScreeningSignal | None = None, event_context=None,
                     previous_reversals=(), previous_trends=()):
    families = ("reversal", "volume", "range", "trend", "accumulation_launch")
    if not points:
        return [], {key: {"status": "data_blocked", "reasons": ["DAILY_POINTS_MISSING"]} for key in families}
    dates = [_day(p) for p in points]
    if dates != sorted(set(dates)):
        raise ValueError("SCREENING_POINTS_MUST_BE_UNIQUE_AND_ORDERED")
    if not all(all(number(p.get(k)) is not None for k in ("open", "high", "low", "close"))
        and 0 < p["low"] <= min(p["open"], p["close"]) <= max(p["open"], p["close"]) <= p["high"] for p in points):
        return [], {key: {"status": "data_blocked", "reasons": ["OHLC_INVALID"]} for key in families}
    blocked, assessments, signals = blocked_families or {}, {}, []
    common = dict(symbol=symbol, points=points, parameters=parameters, settings=settings)
    for family, evaluator, args in (
        ("reversal", evaluate_left_reversal, dict(swings=swings, previous=previous_reversals, context=event_context)),
        ("trend", evaluate_right_trend, dict(swings=swings, previous=previous_trends, context=event_context)),
        ("range", evaluate_consolidation, dict(previous=previous_range, context=event_context)),
        ("volume", evaluate_volume, dict(previous=previous_volume)),
    ):
        matches, assessments[family] = evaluator(**common, **args, blocked=blocked.get(family, ()))
        signals.extend(matches)
    matches = []
    assessments["accumulation_launch"] = {"status": "disabled", "reasons": []}
    if settings.accumulation is not None:
        matches, assessments["accumulation_launch"] = evaluate_accumulation(**common,
            previous=previous_accumulation, context=event_context)
    return relate_structures(symbol, [*signals, *matches], event_context), assessments
