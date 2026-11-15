"""Pure provider-neutral technical indicator and structure calculations."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from app.research.technical.profiles import MarketAnalysisProfile
from app.research.technical.series import chaikin_money_flow, commodity_channel_index, ema_sma_seed, macd_sma_seed, wilder_rsi
from app.research.technical.series import keltner_channel, supertrend, williams_percent_r, squeeze_momentum, number
from app.research.technical.usability import evaluate_technical_usability


TECHNICAL_INDICATOR_SCHEMA_VERSION = "omi.research.technical.indicators.v1"
TECHNICAL_STRUCTURE_SCHEMA_VERSION = "omi.research.technical.structure.v1"
TECHNICAL_ALGORITHM_VERSION = "omi.research.technical.shared.v2"


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return float(parsed) if parsed.is_finite() else None


def _time_value(bar: Mapping[str, Any]) -> str | None:
    value = bar.get("end_at") or bar.get("time") or bar.get("date")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value) if value not in (None, "") else None


def _normalize_bars(bars: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized_by_time: dict[str, dict[str, Any]] = {}
    for bar in bars:
        close = _number(bar.get("close_price", bar.get("close")))
        high = _number(bar.get("high_price", bar.get("high")))
        low = _number(bar.get("low_price", bar.get("low")))
        open_price = _number(bar.get("open_price", bar.get("open")))
        time_value = _time_value(bar)
        if (
            time_value is None
            or close is None
            or high is None
            or low is None
            or open_price is None
            or min(close, high, low, open_price) <= 0
            or high < max(open_price, low, close)
            or low > min(open_price, high, close)
        ):
            continue
        volume = _number(bar.get("volume"))
        if volume is not None and volume < 0:
            volume = None
        normalized_by_time[time_value] = {
            "time": time_value,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    return sorted(normalized_by_time.values(), key=lambda item: item["time"])


def _sma(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = []
    window: list[float] = []
    for value in values:
        if value is None:
            window = []
            result.append(None)
            continue
        window.append(value)
        if len(window) > period:
            window.pop(0)
        result.append(sum(window) / period if len(window) == period else None)
    return result


def _ema(values: Sequence[float | None], period: int) -> list[float | None]:
    return ema_sma_seed(list(values), period)


def _wilder_rsi(closes: Sequence[float], period: int) -> list[float | None]:
    return wilder_rsi(list(closes), period)


def _wilder_atr(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int
) -> list[float | None]:
    true_ranges: list[float] = []
    for index, high in enumerate(highs):
        if index == 0:
            true_ranges.append(high - lows[index])
            continue
        true_ranges.append(
            max(
                high - lows[index],
                abs(high - closes[index - 1]),
                abs(lows[index] - closes[index - 1]),
            )
        )
    result: list[float | None] = [None] * len(true_ranges)
    if len(true_ranges) < period:
        return result
    current = sum(true_ranges[:period]) / period
    result[period - 1] = current
    for index in range(period, len(true_ranges)):
        current = (current * (period - 1) + true_ranges[index]) / period
        result[index] = current
    return result


def _macd(
    closes: Sequence[float], fast_period: int, slow_period: int, signal_period: int
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    _, _, line, signal, histogram = macd_sma_seed(
        list(closes),
        fast_period=fast_period,
        slow_period=slow_period,
        signal_period=signal_period,
    )
    return line, signal, histogram


def _pct_difference(value: float | None, reference: float | None) -> float | None:
    if value is None or reference in (None, 0):
        return None
    return (value - reference) / reference * 100


def _latest(values: Sequence[float | None]) -> float | None:
    return values[-1] if values else None


def build_technical_indicators(
    *,
    market: str,
    symbol: str,
    bars: Sequence[Mapping[str, Any]],
    profile: MarketAnalysisProfile,
    freshness_status: str,
    resolved_facts_usable: bool,
    corporate_action_coverage: str = "unknown",
    lineage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = _normalize_bars(bars)
    input_bar_count = len(bars)
    normalized_bar_count = len(normalized)
    usability = evaluate_technical_usability(
        bar_count=len(normalized),
        profile=profile,
        freshness_status=freshness_status,
        facts_usable=resolved_facts_usable,
        corporate_action_coverage=corporate_action_coverage,
    )
    if not normalized:
        return {
            "kind": "technical_indicators",
            "schema_version": TECHNICAL_INDICATOR_SCHEMA_VERSION,
            "algorithm_version": TECHNICAL_ALGORITHM_VERSION,
            "market": market,
            "symbol": symbol,
            "timeframe": profile.timeframe,
            "price_basis": profile.price_basis,
            "status": "missing",
            "as_of": None,
            "bar_count": 0,
            "profile": profile.as_dict(),
            "methods": {},
            "warmup": {},
            "period_completeness": {
                "latest_period": "missing",
                "provisional_included": False,
            },
            "current": {},
            "series": [],
            "quality": usability,
            "input_quality": {
                "input_bar_count": input_bar_count,
                "normalized_bar_count": normalized_bar_count,
                "skipped_or_duplicate_count": input_bar_count - normalized_bar_count,
            },
            "lineage": dict(lineage or {}),
        }

    closes = [bar["close"] for bar in normalized]
    highs = [bar["high"] for bar in normalized]
    lows = [bar["low"] for bar in normalized]
    volumes = [bar["volume"] for bar in normalized]
    # Keep invalid dated inputs in the new rolling windows. The legacy
    # normalization may omit them for older methods; do not bridge that gap
    # into a seemingly complete rolling window or recursive seed.
    rolling_inputs = {}
    undated_input = False
    for bar in bars:
        time_value = _time_value(bar)
        if time_value is None:
            undated_input = True
            continue
        valid = bool(_normalize_bars([bar]))
        rolling_inputs[time_value] = {
            key: bar.get(key + "_price", bar.get(key)) if valid else None
            for key in ("high", "low", "close")
        }
        rolling_inputs[time_value]["volume"] = bar.get("volume") if valid and profile.volume_unit else None
    rolling_times = sorted(rolling_inputs)
    inputs = [rolling_inputs[time] for time in rolling_times]
    cmf_values = chaikin_money_flow(*[[row[key] for row in inputs] for key in ("high", "low", "close", "volume")], profile.cmf_period)
    cci_values = commodity_channel_index(*[[row[key] for row in inputs] for key in ("high", "low", "close")], profile.cci_period)
    cmf_by_time = dict(zip(rolling_times, cmf_values))
    cci_by_time = dict(zip(rolling_times, cci_values))
    cmf = [None if undated_input else cmf_by_time[bar["time"]] for bar in normalized]
    cci = [None if undated_input else cci_by_time[bar["time"]] for bar in normalized]
    hlc_inputs = [[row[key] for row in inputs] for key in ("high", "low", "close")]
    channels = keltner_channel(*hlc_inputs, period=profile.keltner_period,
        atr_period=profile.keltner_atr_period, multiplier=profile.keltner_multiplier)
    trends = supertrend(*hlc_inputs, atr_period=profile.supertrend_atr_period, multiplier=profile.supertrend_multiplier)
    williams = williams_percent_r(*hlc_inputs, profile.williams_r_period)
    squeezes = squeeze_momentum(*hlc_inputs, bb_period=profile.bollinger_period, bb_multiplier=profile.bollinger_std_dev,
        kc_period=profile.keltner_period, kc_atr_period=profile.keltner_atr_period,
        kc_multiplier=profile.squeeze_kc_multiplier, momentum_period=profile.squeeze_momentum_period)
    new_series = {}
    for name, values in (("keltner", channels), ("supertrend", trends),
                         ("williams_r", [{f"williams_r{profile.williams_r_period}": value} for value in williams]),
                         ("squeeze", squeezes)):
        by_time = dict(zip(rolling_times, values))
        new_series[name] = [({key: None for key in by_time[bar["time"]]} if undated_input else by_time[bar["time"]])
                            for bar in normalized]
    seed_invalid = undated_input or any(row["close"] is None for row in inputs) or input_bar_count != normalized_bar_count
    new_warmups = {
        "keltner": max(profile.keltner_period, profile.keltner_atr_period),
        "supertrend": profile.supertrend_atr_period,
        "williams_r": profile.williams_r_period,
        "squeeze": max(profile.bollinger_period, profile.keltner_period, profile.keltner_atr_period,
                       2 * profile.squeeze_momentum_period - 1) + 1,
    }
    moving_averages = {
        f"ma{period}": _sma(closes, period)
        for period in profile.moving_average_periods
    }
    exponential_moving_averages = {
        f"ema{period}": _ema(closes, period)
        for period in profile.exponential_moving_average_periods
    }
    volume_average = _sma(volumes, profile.volume_average_period)
    rsi = _wilder_rsi(closes, profile.rsi_period)
    atr = _wilder_atr(highs, lows, closes, profile.atr_period)
    macd_line, macd_signal, macd_histogram = _macd(
        closes,
        profile.macd_fast_period,
        profile.macd_slow_period,
        profile.macd_signal_period,
    )
    latest = normalized[-1]
    trailing_input_invalid = bool(rolling_times and rolling_times[-1] != latest["time"])
    previous_close = closes[-2] if len(closes) > 1 else None
    ma_values = {key: _latest(values) for key, values in moving_averages.items()}
    ema_values = {
        key: _latest(values) for key, values in exponential_moving_averages.items()
    }
    ma20 = ma_values.get("ma20")
    volume_ma = _latest(volume_average)
    current = {
        "time": latest["time"],
        "open": latest["open"],
        "high": latest["high"],
        "low": latest["low"],
        "close": latest["close"],
        "previous_close": previous_close,
        "change_pct": _pct_difference(latest["close"], previous_close),
        "volume": latest["volume"],
        "moving_averages": ma_values,
        "exponential_moving_averages": ema_values,
        "volume_ma": {f"volume_ma{profile.volume_average_period}": volume_ma},
        "rsi": {f"rsi{profile.rsi_period}": _latest(rsi)},
        "cmf": {f"cmf{profile.cmf_period}": _latest(cmf)},
        "cci": {f"cci{profile.cci_period}": _latest(cci)},
        **{name: values[-1] for name, values in new_series.items()},
        "macd": {
            "line": _latest(macd_line),
            "signal": _latest(macd_signal),
            "histogram": _latest(macd_histogram),
        },
        "atr": {f"atr{profile.atr_period}": _latest(atr)},
        "price_vs_ma20_pct": _pct_difference(latest["close"], ma20),
        "volume_vs_ma20_pct": _pct_difference(latest["volume"], volume_ma),
    }
    parameter_contract = {
        "ma_windows": list(profile.moving_average_periods),
        "volume_ma_windows": [profile.volume_average_period],
        "ema_fast": profile.exponential_moving_average_periods[0],
        "ema_slow": profile.exponential_moving_average_periods[-1],
        "macd_fast": profile.macd_fast_period,
        "macd_slow": profile.macd_slow_period,
        "macd_signal": profile.macd_signal_period,
        "rsi_period": profile.rsi_period,
        "atr_period": profile.atr_period,
        "cmf_period": profile.cmf_period,
        "cci_period": profile.cci_period,
        "keltner_period": profile.keltner_period,
        "keltner_atr_period": profile.keltner_atr_period,
        "keltner_multiplier": profile.keltner_multiplier,
        "supertrend_atr_period": profile.supertrend_atr_period,
        "supertrend_multiplier": profile.supertrend_multiplier,
        "williams_r_period": profile.williams_r_period,
        "squeeze_kc_multiplier": profile.squeeze_kc_multiplier,
        "squeeze_momentum_period": profile.squeeze_momentum_period,
        "bollinger_period": profile.bollinger_period,
        "bollinger_std_dev": profile.bollinger_std_dev,
    }
    series = [
        {
            "time": bar["time"],
            "algorithm_version": TECHNICAL_ALGORITHM_VERSION,
            "price_basis": profile.price_basis,
            "calculation_role": "backend_authoritative",
            "parameter_contract": parameter_contract,
            "bar_status": "completed",
            "session_close_finalization": "completed",
            "official_daily_confirmed": True,
            "event_time": bar["time"],
            "source": (lineage or {}).get("selected_source"),
            "volume_semantics": profile.volume_unit,
            "decision_usable": usability["decision_usable"],
            "volume_based_decision_usable": bool(
                usability["decision_usable"] and profile.volume_unit
            ),
            "warnings": list(usability.get("reason_codes") or []),
            "close": bar["close"],
            "volume": bar["volume"],
            "change": (
                bar["close"] - closes[index - 1] if index > 0 else None
            ),
            "change_pct": (
                _pct_difference(bar["close"], closes[index - 1])
                if index > 0
                else None
            ),
            "ma": {
                key: values[index] for key, values in moving_averages.items()
            },
            "volume_ma": {
                f"volume_ma{profile.volume_average_period}": volume_average[index]
            },
            "ema": {
                key: values[index]
                for key, values in exponential_moving_averages.items()
            },
            "macd": {
                "line": macd_line[index],
                "signal": macd_signal[index],
                "histogram": macd_histogram[index],
            },
            "rsi": {f"rsi{profile.rsi_period}": rsi[index]},
            "cmf": {f"cmf{profile.cmf_period}": cmf[index]},
            "cci": {f"cci{profile.cci_period}": cci[index]},
            **{name: values[index] for name, values in new_series.items()},
            "atr": {f"atr{profile.atr_period}": atr[index]},
        }
        for index, bar in enumerate(normalized)
    ]
    method_quality = {}
    for name, values in new_series.items():
        latest_value = values[-1]
        numeric_keys = ("momentum", "momentum_change", "bb_upper", "bb_lower", "kc_upper", "kc_lower") if name == "squeeze" else tuple(latest_value)
        available = all(number(latest_value[key]) is not None for key in numeric_keys)
        if name == "squeeze":
            available = available and latest_value["state"] in {"on", "off", "neutral"} and isinstance(latest_value["released"], bool)
        seed_blocked = name != "williams_r" and seed_invalid
        reasons = [*usability.get("reason_codes", []),
                   *(["LATEST_INPUT_BAR_INVALID"] if trailing_input_invalid else []),
                   *(["TECHNICAL_SEED_INPUT_INVALID"] if seed_blocked else []),
                   *(["TECHNICAL_VALUE_UNAVAILABLE"] if not available else [])]
        method_quality[name] = {
            "numeric_status": "available" if available else "warming_up" if len(rolling_times) < new_warmups[name] else "unavailable",
            "research_usable": bool(available and usability["decision_usable"] and not trailing_input_invalid and not seed_blocked),
            "reason_codes": reasons, "price_basis": profile.price_basis,
            "input_dependency": "rolling_window" if name == "williams_r" else "full_seed",
            "input_window_bars": new_warmups[name] if name == "williams_r" else len(rolling_times),
        }
    return {
        "kind": "technical_indicators",
        "schema_version": TECHNICAL_INDICATOR_SCHEMA_VERSION,
        "algorithm_version": TECHNICAL_ALGORITHM_VERSION,
        "market": market,
        "symbol": symbol,
        "timeframe": profile.timeframe,
        "price_basis": profile.price_basis,
        "status": usability["status"],
        "as_of": latest["time"],
        "bar_count": len(normalized),
        "profile": profile.as_dict(),
        "methods": {
            "moving_average": "simple_arithmetic_mean",
            "exponential_moving_average": "sma_seed_recursive_ema",
            "rsi": "wilder_smoothed",
            "atr": "wilder_smoothed_true_range",
            "macd": "sma_seed_recursive_ema",
            "cmf": "close_location_raw_share_volume_ratio.v1",
            "cci": "typical_price_sma_mean_absolute_deviation_0.015.v1",
            "keltner": "close_ema_sma_seed_plus_minus_wilder_atr.v1",
            "supertrend": "hl2_wilder_atr_final_bands_previous_direction.v1",
            "williams_r": "unsmoothed_close_range_position.v1",
            "squeeze": "bb_population_vs_ema_wilder_kc_linreg_endpoint.v1",
        },
        "method_quality": {
            name: {
                "numeric_status": "not_applicable" if name == "cmf" and not profile.volume_unit
                    else "available" if _latest(values) is not None
                    else "warming_up" if len(rolling_times) < period else "unavailable",
                "research_usable": bool(_latest(values) is not None and usability["decision_usable"]
                                        and not trailing_input_invalid),
                "reason_codes": [*usability.get("reason_codes", []),
                    *(["LATEST_INPUT_BAR_INVALID"] if trailing_input_invalid else []),
                    *(["VOLUME_NOT_APPLICABLE"] if name == "cmf" and not profile.volume_unit else []),
                    *(["ROLLING_INPUT_UNAVAILABLE"] if _latest(values) is None else [])],
                "input_window_bars": period, "price_basis": profile.price_basis,
            }
            for name, values, period in (("cmf", cmf, profile.cmf_period), ("cci", cci, profile.cci_period))
        } | method_quality,
        "warmup": {
            **{name: {"required_bars": period, "available_bars": len(rolling_times),
                      "ready": method_quality[name]["numeric_status"] == "available"}
               for name, period in new_warmups.items()},
            **{f"{name}{period}": {"required_bars": period, "available_bars": len(rolling_times),
                                   "ready": _latest(values) is not None}
               for name, values, period in (("cmf", cmf, profile.cmf_period), ("cci", cci, profile.cci_period))},
            **{
                f"ma{period}": {
                    "required_bars": period,
                    "available_bars": len(normalized),
                    "ready": len(normalized) >= period,
                }
                for period in profile.moving_average_periods
            },
            f"rsi{profile.rsi_period}": {
                "required_bars": profile.rsi_period + 1,
                "available_bars": len(normalized),
                "ready": len(normalized) >= profile.rsi_period + 1,
            },
            "macd": {
                "required_bars": (
                    profile.macd_slow_period + profile.macd_signal_period - 1
                ),
                "available_bars": len(normalized),
                "ready": len(normalized)
                >= profile.macd_slow_period + profile.macd_signal_period - 1,
            },
            f"atr{profile.atr_period}": {
                "required_bars": profile.atr_period,
                "available_bars": len(normalized),
                "ready": len(normalized) >= profile.atr_period,
            },
        },
        "period_completeness": {
            "latest_period": "completed",
            "provisional_included": False,
        },
        "current": current,
        "series": series,
        "quality": usability,
        "input_quality": {
            "input_bar_count": input_bar_count,
            "normalized_bar_count": normalized_bar_count,
            "skipped_or_duplicate_count": input_bar_count - normalized_bar_count,
        },
        "lineage": dict(lineage or {}),
    }


def build_technical_structure(
    *,
    indicators: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    profile: MarketAnalysisProfile,
) -> dict[str, Any]:
    normalized = _normalize_bars(bars)
    current = indicators.get("current") if isinstance(indicators.get("current"), Mapping) else {}
    moving_averages = (
        current.get("moving_averages")
        if isinstance(current.get("moving_averages"), Mapping)
        else {}
    )
    close = _number(current.get("close"))
    ma5 = _number(moving_averages.get("ma5"))
    ma20 = _number(moving_averages.get("ma20"))
    ma60 = _number(moving_averages.get("ma60"))
    if close is None or ma20 is None:
        trend_state = "insufficient"
    elif close > ma20 and ma5 is not None and ma5 >= ma20 and (ma60 is None or ma20 >= ma60):
        trend_state = "bullish_stack"
    elif close < ma20:
        trend_state = "below_ma20"
    else:
        trend_state = "ma_consolidation"

    recent = normalized[-profile.structure_window :]
    support = min((bar["low"] for bar in recent), default=None)
    resistance = max((bar["high"] for bar in recent), default=None)
    prior = normalized[-(profile.breakout_window + 1) : -1]
    prior_resistance = max((bar["high"] for bar in prior), default=None)
    prior_support = min((bar["low"] for bar in prior), default=None)
    if close is None or not prior:
        breakout_state = "insufficient"
    elif prior_resistance is not None and close > prior_resistance:
        breakout_state = "upside_breakout"
    elif prior_support is not None and close < prior_support:
        breakout_state = "downside_breakdown"
    else:
        breakout_state = "inside_range"

    quality = indicators.get("quality") if isinstance(indicators.get("quality"), Mapping) else {}
    status = str(quality.get("status") or indicators.get("status") or "missing")
    rsi_values = current.get("rsi") if isinstance(current.get("rsi"), Mapping) else {}
    macd_values = current.get("macd") if isinstance(current.get("macd"), Mapping) else {}
    atr_values = current.get("atr") if isinstance(current.get("atr"), Mapping) else {}
    rsi = _number(rsi_values.get(f"rsi{profile.rsi_period}"))
    macd_histogram = _number(macd_values.get("histogram"))
    atr = _number(atr_values.get(f"atr{profile.atr_period}"))
    volume_vs_ma20 = _number(current.get("volume_vs_ma20_pct"))
    counter_evidence: list[str] = []
    if trend_state == "bullish_stack" and macd_histogram is not None and macd_histogram < 0:
        counter_evidence.append("NEGATIVE_MACD_HISTOGRAM")
    if trend_state == "bullish_stack" and rsi is not None and rsi >= 70:
        counter_evidence.append("RSI_OVERHEATED")
    if trend_state == "below_ma20" and macd_histogram is not None and macd_histogram > 0:
        counter_evidence.append("POSITIVE_MACD_HISTOGRAM")
    if (
        profile.volume_unit is not None
        and breakout_state == "upside_breakout"
        and (volume_vs_ma20 is None or volume_vs_ma20 <= 0)
    ):
        counter_evidence.append("BREAKOUT_WITHOUT_VOLUME_CONFIRMATION")
    limitations = list(quality.get("reason_codes") or [])
    if not profile.benchmark_status.startswith("configured"):
        limitations.append("RELATIVE_STRENGTH_BENCHMARK_NOT_CONFIGURED")
    invalidation = {
        "bullish_below": support if trend_state == "bullish_stack" else None,
        "bearish_above": resistance if trend_state == "below_ma20" else None,
        "basis": "recent_structure_window",
    }
    return {
        "kind": "technical_structure",
        "schema_version": TECHNICAL_STRUCTURE_SCHEMA_VERSION,
        "algorithm_version": TECHNICAL_ALGORITHM_VERSION,
        "market": indicators.get("market"),
        "symbol": indicators.get("symbol"),
        "timeframe": profile.timeframe,
        "price_basis": profile.price_basis,
        "status": status,
        "as_of": indicators.get("as_of"),
        "selected_title": trend_state,
        "trend_state": trend_state,
        "breakout_state": breakout_state,
        "current_state": {
            "trend": trend_state,
            "breakout": breakout_state,
            "momentum": {
                "rsi": rsi,
                "macd_histogram": macd_histogram,
            },
            "volatility": {
                "atr": atr,
                "atr_pct": atr / close * 100 if atr is not None and close not in {None, 0} else None,
            },
            "volume_state": (
                "above_average"
                if volume_vs_ma20 is not None and volume_vs_ma20 > 0
                else "below_average"
                if volume_vs_ma20 is not None
                else "unknown"
            ),
        },
        "levels": {
            "support": support,
            "resistance": resistance,
            "prior_support": prior_support,
            "prior_resistance": prior_resistance,
            "window_bars": profile.structure_window,
        },
        "metrics": {
            "price_vs_ma20_pct": current.get("price_vs_ma20_pct"),
            "volume_vs_ma20_pct": current.get("volume_vs_ma20_pct"),
            "day_change_pct": current.get("change_pct"),
        },
        "invalidation": invalidation,
        "counter_evidence": counter_evidence,
        "limitations": list(dict.fromkeys(limitations)),
        "quality": dict(quality),
        "input_quality": dict(indicators.get("input_quality") or {}),
        "lineage": dict(indicators.get("lineage") or {}),
    }


__all__ = [
    "TECHNICAL_ALGORITHM_VERSION",
    "TECHNICAL_INDICATOR_SCHEMA_VERSION",
    "TECHNICAL_STRUCTURE_SCHEMA_VERSION",
    "build_technical_indicators",
    "build_technical_structure",
]
