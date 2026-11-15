"""Pure daily/weekly observation inputs; no market calendar or provider IO."""
from app.research.technical.directional import _dmi_series, _mfi_series, _true_ranges, _wilder_average_series
from app.research.technical.series import macd_sma_seed, wilder_rsi


def observation_input_bars(parameters):
    return max(max(parameters.ma_windows), parameters.macd_slow_period + parameters.macd_signal_period,
               parameters.adx_period * 2 + 1, parameters.mfi_period + 1, parameters.rsi_period + 1) + 5


def observation_points(points, *, parameters):
    if not points:
        return []
    closes, highs, lows, volumes = ([p.get(key) for p in points] for key in ("close", "high", "low", "volume"))
    _, _, macd, signal, histogram = macd_sma_seed(closes, fast_period=parameters.macd_fast_period,
        slow_period=parameters.macd_slow_period, signal_period=parameters.macd_signal_period)
    rsi = wilder_rsi(closes, parameters.rsi_period)
    plus, minus, adx = _dmi_series(highs, lows, closes, parameters.adx_period)
    mfi = _mfi_series(highs, lows, closes, volumes, parameters.mfi_period)
    atr = _wilder_average_series(_true_ranges(highs, lows, closes), parameters.atr_period)
    result = []
    for i, point in enumerate(points):
        averages = {}
        for period in parameters.ma_windows:
            window = closes[max(0, i + 1 - period):i + 1]
            averages[f"ma{period}"] = round(sum(window) / period, 4) if len(window) == period and None not in window else None
        result.append({**point, "ma": averages,
            "macd": {"macd": macd[i], "signal": signal[i], "histogram": histogram[i]},
            "rsi": {parameters.rsi_key: rsi[i]}, "mfi": {parameters.mfi_key: mfi[i]},
            "adx": {parameters.adx_key: adx[i], parameters.plus_di_key: plus[i], parameters.minus_di_key: minus[i]},
            "atr": {f"atr{parameters.atr_period}": atr[i]}})
    return result
