"""Shared numerical series primitives used by TW and US technical research."""

from __future__ import annotations

import math
from typing import Any


def number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def round_value(value: Any, digits: int = 4) -> float | None:
    parsed = number(value)
    return None if parsed is None else round(parsed, digits)


def _hlc_values(high: Any, low: Any, close: Any) -> tuple[float, float, float] | None:
    values = number(high), number(low), number(close)
    if any(value is None or value <= 0 for value in values):
        return None
    h, l, c = values
    return (h, l, c) if l <= c <= h else None


def _rolling_inputs(period: int, *series: list) -> int:
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("Indicator period must be a positive integer")
    if len({len(values) for values in series}) != 1:
        raise ValueError("Indicator inputs must have matching lengths")
    return len(series[0])


def chaikin_money_flow(highs: list, lows: list, closes: list, volumes: list,
                       period: int = 20) -> list[float | None]:
    """Rolling close-location volume ratio, not observed capital/order flow.

    Zero H-L has multiplier zero; zero total volume and any missing/invalid
    input yield null. No gap skipping or volume imputation. Scaling all volume
    weights equally avoids overflow without changing the dimensionless ratio.
    """
    count = _rolling_inputs(period, highs, lows, closes, volumes)
    rows = []
    for high, low, close, volume in zip(highs, lows, closes, volumes):
        hlc, v = _hlc_values(high, low, close), number(volume)
        if hlc is None or v is None or v < 0:
            rows.append(None)
            continue
        h, l, c = hlc
        rows.append((0.0 if h == l else ((c - l) - (h - c)) / (h - l), v))
    result: list[float | None] = [None] * count
    for index in range(period - 1, count):
        window = rows[index + 1 - period:index + 1]
        if any(row is None for row in window):
            continue
        scale = max(row[1] for row in window)
        if scale == 0:
            continue
        total = math.fsum(row[1] / scale for row in window)
        result[index] = round_value(math.fsum(row[0] * (row[1] / scale) for row in window) / total)
    return result


def commodity_channel_index(highs: list, lows: list, closes: list,
                            period: int = 20) -> list[float | None]:
    """CCI: current TP minus window SMA, divided by 0.015 * mean deviation.

    The first value requires the full window; there is no recursive seed.
    A complete constant-price window is zero. Invalid HLC breaks its window.
    """
    count = _rolling_inputs(period, highs, lows, closes)
    prices = [None if (hlc := _hlc_values(h, l, c)) is None else
              math.fsum((hlc[1], (hlc[0] - hlc[1]) / 3, (hlc[2] - hlc[1]) / 3))
              for h, l, c in zip(highs, lows, closes)]
    result: list[float | None] = [None] * count
    for index in range(period - 1, count):
        window = prices[index + 1 - period:index + 1]
        if any(value is None for value in window):
            continue
        # Center and scale before averaging: retain exact constant windows and
        # avoid cancellation/underflow without an epsilon that hides movement.
        offsets = [value - window[0] for value in window]
        scale = max(abs(value) for value in offsets)
        if scale == 0:
            result[index] = 0.0
            continue
        centered = [value / scale for value in offsets]
        mean = math.fsum(centered) / period
        deviation = math.fsum(abs(value - mean) for value in centered) / period
        result[index] = round_value((centered[-1] - mean) / (0.015 * deviation))
    return result


def ema_sma_seed(
    values: list[float | None], period: int, *, round_output: bool = True
) -> list[float | None]:
    results: list[float | None] = [None] * len(values)
    multiplier = 2 / (period + 1)
    segment: list[float] = []
    previous: float | None = None
    for index, value in enumerate(values):
        if value is None:
            segment = []
            previous = None
            continue
        segment.append(value)
        if previous is None:
            if len(segment) < period:
                continue
            previous = math.fsum(value / period for value in segment[-period:])
        else:
            previous = value * multiplier + previous * (1 - multiplier)
        results[index] = round_value(previous) if round_output else number(previous)
    return results


def wilder_atr(highs: list, lows: list, closes: list, period: int, *, round_output: bool = True) -> list[float | None]:
    """SMA of the first N true ranges, then Wilder; invalid HLC resets the segment.

    Segment first TR is H-L. A missing observation is never bridged; callers
    retain full-seed coverage qualification even after numerical re-warmup.
    """
    count = _rolling_inputs(period, highs, lows, closes)
    result = [None] * count
    previous_close = previous_atr = None
    seed = []
    for index, values in enumerate(zip(highs, lows, closes)):
        hlc = _hlc_values(*values)
        if hlc is None:
            previous_close = previous_atr = None
            seed = []
            continue
        high, low, close = hlc
        tr = high - low if previous_close is None else max(high-low, abs(high-previous_close), abs(low-previous_close))
        previous_close = close
        if previous_atr is None:
            seed.append(tr)
            if len(seed) < period:
                continue
            previous_atr = math.fsum(value / period for value in seed)
        else:
            previous_atr = previous_atr * ((period-1)/period) + tr/period
        result[index] = round_value(previous_atr) if round_output else number(previous_atr)
    return result


def keltner_channel(highs: list, lows: list, closes: list, *, period: int = 20,
                    atr_period: int = 10, multiplier: float = 2.0,
                    round_output: bool = True) -> list[dict]:
    """Close EMA (SMA seed) +/- Wilder ATR. All state uses unrounded values."""
    _rolling_inputs(period, highs, lows, closes)
    factor = number(multiplier)
    if factor is None or factor <= 0:
        raise ValueError("Keltner multiplier must be positive and finite")
    valid_closes = [None if (row := _hlc_values(h,l,c)) is None else row[2]
                    for h,l,c in zip(highs,lows,closes)]
    middle = ema_sma_seed(valid_closes, period, round_output=False)
    atr = wilder_atr(highs,lows,closes,atr_period,round_output=False)
    encode = round_value if round_output else number
    return [{"middle": encode(mid), "atr": encode(volatility),
             "upper": encode(mid+factor*volatility) if mid is not None and volatility is not None else None,
             "lower": encode(mid-factor*volatility) if mid is not None and volatility is not None else None}
            for mid,volatility in zip(middle,atr)]


def williams_percent_r(highs: list, lows: list, closes: list,
                      period: int = 14) -> list[float | None]:
    """Unsmoothed range position in [-100, 0]; a zero range is unknown."""
    count = _rolling_inputs(period, highs, lows, closes)
    rows = [_hlc_values(*values) for values in zip(highs, lows, closes)]
    result = [None] * count
    for index in range(period - 1, count):
        window = rows[index + 1 - period:index + 1]
        if any(row is None for row in window):
            continue
        high, low = max(row[0] for row in window), min(row[1] for row in window)
        if high != low:
            result[index] = round_value(-100 * ((high - window[-1][2]) / (high - low)))
    return result


def supertrend(highs: list, lows: list, closes: list, *, atr_period: int = 10,
               multiplier: float = 3.0) -> list[dict[str, float | int | None]]:
    """Wilder ATR, initial down direction (-1), up = +1; equality holds.

    Ratchet current final bands using previous close/bands, then compare the
    current close to the current band selected by the previous direction.
    Invalid HLC resets all state. Recursive state is never rounded.
    """
    factor = number(multiplier)
    if factor is None or factor <= 0:
        raise ValueError("SuperTrend multiplier must be positive and finite")
    atr = wilder_atr(highs, lows, closes, atr_period, round_output=False)
    previous_close = upper = lower = direction = None
    result = []
    for values, volatility in zip(zip(highs, lows, closes), atr):
        row = _hlc_values(*values)
        if row is None or volatility is None:
            previous_close = upper = lower = direction = None
            result.append(dict(value=None, direction=None, upper=None, lower=None, atr=None))
            continue
        high, low, close = row
        midpoint = low + (high - low) / 2
        basic_upper = midpoint + factor * volatility
        basic_lower = midpoint - factor * volatility
        if number(basic_upper) is None or number(basic_lower) is None:
            previous_close = upper = lower = direction = None
            result.append(dict(value=None, direction=None, upper=None, lower=None, atr=None))
            continue
        upper = basic_upper if upper is None or basic_upper < upper or previous_close > upper else upper
        lower = basic_lower if lower is None or basic_lower > lower or previous_close < lower else lower
        direction = (-1 if direction is None else
                     (1 if close > upper else -1) if direction == -1 else
                     (-1 if close < lower else 1))
        result.append(dict(value=round_value(lower if direction == 1 else upper),
                           direction=direction, upper=round_value(upper), lower=round_value(lower),
                           atr=round_value(volatility)))
        previous_close = close
    return result


def squeeze_momentum(highs: list, lows: list, closes: list, *, bb_period: int = 20,
                     bb_multiplier: float = 2.0, kc_period: int = 20,
                     kc_atr_period: int = 10, kc_multiplier: float = 1.5,
                     momentum_period: int = 20) -> list[dict]:
    """Versioned BB/KC state with causal linear-regression endpoint momentum.

    Strict BB inside KC = on; strict outside both sides = off; equality/mixed
    = neutral. Release means prior known on -> known non-on, not a direction.
    This EMA/Wilder-KC variant is not branded as an exact TTM/LazyBear clone.
    """
    count = _rolling_inputs(bb_period, highs,lows,closes)
    _rolling_inputs(momentum_period, closes)
    factor = number(bb_multiplier)
    if factor is None or factor <= 0:
        raise ValueError("Bollinger multiplier must be positive and finite")
    rows = [_hlc_values(*values) for values in zip(highs,lows,closes)]
    channels = keltner_channel(highs,lows,closes,period=kc_period,atr_period=kc_atr_period,
                               multiplier=kc_multiplier,round_output=False)
    deviations = [None] * count
    previous_state = previous_momentum = None
    result = []
    for index, channel in enumerate(channels):
        bb_window = rows[max(0,index+1-bb_period):index+1]
        upper = lower = state = None
        if len(bb_window)==bb_period and all(row is not None for row in bb_window):
            base = bb_window[0][2]
            offsets = [row[2]-base for row in bb_window]
            mean = math.fsum(value/bb_period for value in offsets)
            scale = max((abs(value-mean) for value in offsets),default=0)
            deviation = scale*math.sqrt(math.fsum(((value-mean)/scale)**2/bb_period for value in offsets)) if scale else 0.0
            upper,lower = base+mean+factor*deviation,base+mean-factor*deviation
            if all(number(value) is not None for value in (upper,lower,channel['upper'],channel['lower'])):
                state = ('on' if lower>channel['lower'] and upper<channel['upper'] else
                         'off' if lower<channel['lower'] and upper>channel['upper'] else 'neutral')
        window = rows[max(0,index+1-momentum_period):index+1]
        if len(window)==momentum_period and all(row is not None for row in window):
            midpoint = max(row[0] for row in window)/2 + min(row[1] for row in window)/2
            average = math.fsum(row[2]/momentum_period for row in window)
            deviations[index] = rows[index][2] - (midpoint/2 + average/2)
        values = deviations[max(0,index+1-momentum_period):index+1]
        momentum = None
        if len(values)==momentum_period and all(value is not None for value in values):
            mean_x = (momentum_period-1)/2
            # Scale deviations before regression so finite, extreme prices do
            # not overflow the sum of weighted residuals.
            scale = max(abs(value) for value in values)
            normalized = [value / scale for value in values] if scale else [0.0] * momentum_period
            mean_y = math.fsum(value / momentum_period for value in normalized)
            denominator = math.fsum((x-mean_x)**2 for x in range(momentum_period))
            slope = math.fsum((x-mean_x)*(value-mean_y) for x,value in enumerate(normalized))/denominator if denominator else 0.0
            momentum = number((mean_y+slope*mean_x)*scale)
        result.append({"state":state, "on":None if state is None else state=='on',
            "off":None if state is None else state=='off',
            "released":None if state is None or previous_state is None else previous_state=='on' and state!='on',
            "momentum":round_value(momentum),
            "direction":None if momentum is None else 'positive' if momentum>0 else 'negative' if momentum<0 else 'neutral',
            "momentum_change":round_value(momentum-previous_momentum) if momentum is not None and previous_momentum is not None else None,
            "bb_upper":round_value(upper),"bb_lower":round_value(lower),
            "kc_upper":round_value(channel['upper']),"kc_lower":round_value(channel['lower'])})
        previous_state,previous_momentum = state,momentum
    return result


def wilder_rsi(
    closes: list[float | None], period: int
) -> list[float | None]:
    results: list[float | None] = [None] * len(closes)
    gains: list[float] = []
    losses: list[float] = []
    average_gain: float | None = None
    average_loss: float | None = None
    for index in range(1, len(closes)):
        current = closes[index]
        previous = closes[index - 1]
        if current is None or previous is None:
            gains = []
            losses = []
            average_gain = None
            average_loss = None
            continue
        change = current - previous
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        if average_gain is None or average_loss is None:
            gains.append(gain)
            losses.append(loss)
            if len(gains) < period:
                continue
            average_gain = sum(gains[-period:]) / period
            average_loss = sum(losses[-period:]) / period
        else:
            average_gain = (average_gain * (period - 1) + gain) / period
            average_loss = (average_loss * (period - 1) + loss) / period
        if average_loss == 0:
            results[index] = 100.0
        elif average_gain == 0:
            results[index] = 0.0
        else:
            relative_strength = average_gain / average_loss
            results[index] = round_value(100 - 100 / (1 + relative_strength))
    return results


def macd_sma_seed(
    closes: list[float | None],
    *,
    fast_period: int,
    slow_period: int,
    signal_period: int,
) -> tuple[
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
]:
    fast = ema_sma_seed(closes, fast_period)
    slow = ema_sma_seed(closes, slow_period)
    macd = [
        round_value(fast_value - slow_value)
        if fast_value is not None and slow_value is not None
        else None
        for fast_value, slow_value in zip(fast, slow)
    ]
    signal = ema_sma_seed(macd, signal_period)
    histogram = [
        round_value(value - signal_value)
        if value is not None and signal_value is not None
        else None
        for value, signal_value in zip(macd, signal)
    ]
    return fast, slow, macd, signal, histogram


def recursive_kd(
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
    *,
    period: int,
    smooth_period: int,
) -> tuple[
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
]:
    rsv: list[float | None] = [None] * len(closes)
    k_values: list[float | None] = [None] * len(closes)
    d_values: list[float | None] = [None] * len(closes)
    j_values: list[float | None] = [None] * len(closes)
    previous_k = 50.0
    previous_d = 50.0
    alpha = 1 / smooth_period
    for index, close in enumerate(closes):
        if close is None or index + 1 < period:
            continue
        high_window = highs[index + 1 - period : index + 1]
        low_window = lows[index + 1 - period : index + 1]
        if any(item is None for item in high_window + low_window):
            previous_k = 50.0
            previous_d = 50.0
            continue
        highest = max(item for item in high_window if item is not None)
        lowest = min(item for item in low_window if item is not None)
        current_rsv = (
            50.0
            if highest == lowest
            else (close - lowest) / (highest - lowest) * 100
        )
        current_k = previous_k * (1 - alpha) + current_rsv * alpha
        current_d = previous_d * (1 - alpha) + current_k * alpha
        current_j = 3 * current_k - 2 * current_d
        rsv[index] = round_value(current_rsv)
        k_values[index] = round_value(current_k)
        d_values[index] = round_value(current_d)
        j_values[index] = round_value(current_j)
        previous_k = current_k
        previous_d = current_d
    return rsv, k_values, d_values, j_values


def percentage_volume_oscillator(
    volumes: list[float | None],
    *,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    normalized = [value if value is not None and value >= 0 else None for value in volumes]
    fast = ema_sma_seed(normalized, fast_period)
    slow = ema_sma_seed(normalized, slow_period)
    values = [
        round_value((fast_value - slow_value) / slow_value * 100)
        if fast_value is not None and slow_value not in {None, 0}
        else None
        for fast_value, slow_value in zip(fast, slow)
    ]
    signal = ema_sma_seed(values, signal_period)
    histogram = [
        round_value(value - signal_value)
        if value is not None and signal_value is not None
        else None
        for value, signal_value in zip(values, signal)
    ]
    return values, signal, histogram


__all__ = [
    "chaikin_money_flow",
    "commodity_channel_index",
    "ema_sma_seed",
    "keltner_channel",
    "macd_sma_seed",
    "number",
    "percentage_volume_oscillator",
    "recursive_kd",
    "round_value",
    "squeeze_momentum",
    "supertrend",
    "wilder_atr",
    "wilder_rsi",
    "williams_percent_r",
]
