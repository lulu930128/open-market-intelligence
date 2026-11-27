"""Pure shared numeric, event identity and observed-touch operations; no selection."""
from datetime import date
import hashlib
import math


def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _day(point):
    return date.fromisoformat(str(point["time"])[:10])


def _event(symbol, family, *identity):
    return hashlib.sha256("|".join(map(str, ("TW", symbol, family, *identity))).encode()).hexdigest()


def _touches(values, edge, tolerance, spacing):
    chosen = []
    for index, value in enumerate(values):
        if abs(value - edge) <= tolerance and (not chosen or index - chosen[-1] >= spacing):
            chosen.append(index)
    return len(chosen)


def alternating_touches(points, upper, lower, tolerance, spacing):
    """Daily bars touching both edges cannot establish an intraday ordering."""
    last_side, last_index, changes = None, None, 0
    for index, point in enumerate(points):
        high = abs(point["high"] - upper) <= tolerance
        low = abs(point["low"] - lower) <= tolerance
        if high == low:
            continue
        side = 1 if high else -1
        if last_side is None:
            last_side, last_index = side, index
        elif side != last_side and index - last_index >= spacing:
            changes += 1
            last_side, last_index = side, index
    return changes


