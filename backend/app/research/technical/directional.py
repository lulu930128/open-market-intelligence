"""Shared Wilder DMI/ADX and money-flow formulas used by TW and US."""


def _round(value, digits=4):
    return round(value, digits) if value is not None else None


def _true_ranges(
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
) -> list[float | None]:
    results: list[float | None] = []

    for index, (high, low) in enumerate(zip(highs, lows)):
        if high is None or low is None:
            results.append(None)
            continue

        previous_close = closes[index - 1] if index > 0 else None
        high_low = high - low

        if previous_close is None:
            results.append(_round(high_low))
            continue

        results.append(
            _round(
                max(
                    high_low,
                    abs(high - previous_close),
                    abs(low - previous_close),
                )
            )
        )

    return results

def _wilder_average_series(values: list[float | None], period: int) -> list[float | None]:
    results: list[float | None] = []
    previous_average: float | None = None

    for index, value in enumerate(values):
        if value is None or index + 1 < period:
            results.append(None)
            continue

        if previous_average is None:
            window = values[index + 1 - period : index + 1]

            if any(item is None for item in window):
                results.append(None)
                continue

            previous_average = sum(item for item in window if item is not None) / period
        else:
            previous_average = (previous_average * (period - 1) + value) / period

        results.append(_round(previous_average))

    return results

def _dmi_series(
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
    period: int,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    true_ranges = _true_ranges(highs, lows, closes)
    plus_dm: list[float | None] = [None]
    minus_dm: list[float | None] = [None]

    for index in range(1, len(highs)):
        high = highs[index]
        low = lows[index]
        previous_high = highs[index - 1]
        previous_low = lows[index - 1]

        if high is None or low is None or previous_high is None or previous_low is None:
            plus_dm.append(None)
            minus_dm.append(None)
            continue

        up_move = high - previous_high
        down_move = previous_low - low
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0)

    smoothed_tr = _wilder_average_series(true_ranges, period)
    smoothed_plus = _wilder_average_series(plus_dm, period)
    smoothed_minus = _wilder_average_series(minus_dm, period)

    plus_di: list[float | None] = []
    minus_di: list[float | None] = []
    dx: list[float | None] = []

    for tr, plus, minus in zip(smoothed_tr, smoothed_plus, smoothed_minus):
        if tr is None or plus is None or minus is None or tr == 0:
            plus_di.append(None)
            minus_di.append(None)
            dx.append(None)
            continue

        plus_value = plus / tr * 100
        minus_value = minus / tr * 100
        total = plus_value + minus_value

        plus_di.append(_round(plus_value))
        minus_di.append(_round(minus_value))
        dx.append(_round(abs(plus_value - minus_value) / total * 100 if total else 0))

    adx = _wilder_average_series(dx, period)
    return plus_di, minus_di, adx

def _typical_price(
    high: float | None,
    low: float | None,
    close: float | None,
) -> float | None:
    if high is None or low is None or close is None:
        return None

    return (high + low + close) / 3

def _mfi_series(
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
    volumes: list[float | None],
    period: int,
) -> list[float | None]:
    typical_prices = [
        _typical_price(high, low, close)
        for high, low, close in zip(highs, lows, closes)
    ]
    positive_flow: list[float | None] = [None]
    negative_flow: list[float | None] = [None]

    for index in range(1, len(typical_prices)):
        price = typical_prices[index]
        previous_price = typical_prices[index - 1]
        volume = volumes[index]

        if price is None or previous_price is None or volume is None:
            positive_flow.append(None)
            negative_flow.append(None)
            continue

        money_flow = price * volume
        positive_flow.append(money_flow if price > previous_price else 0)
        negative_flow.append(money_flow if price < previous_price else 0)

    results: list[float | None] = []

    for index in range(len(typical_prices)):
        if index + 1 < period:
            results.append(None)
            continue

        positive_window = positive_flow[index + 1 - period : index + 1]
        negative_window = negative_flow[index + 1 - period : index + 1]

        if any(value is None for value in positive_window + negative_window):
            results.append(None)
            continue

        positive = sum(value for value in positive_window if value is not None)
        negative = sum(value for value in negative_window if value is not None)

        if negative == 0:
            results.append(100)
        elif positive == 0:
            results.append(0)
        else:
            money_ratio = positive / negative
            results.append(_round(100 - 100 / (1 + money_ratio)))

    return results
