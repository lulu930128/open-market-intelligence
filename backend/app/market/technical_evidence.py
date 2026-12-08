from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from sqlalchemy.orm import Session

from app.db.read_diagnostics import technical_read_phase

from app.market import indicator_service
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.ohlc_overlay import point_date
from app.market.technical_parameters import (
    TechnicalAnalysisParameters,
    get_technical_analysis_parameters,
)
from app.market.taiwan_industries import build_tw_sector_benchmark
from app.market.trading_calendar import next_taiwan_trading_day
from app.market.trading_calendar import TAIWAN_TZ
from app.market.trading_calendar import taiwan_presentation_session
from app.market.tw_bar_service import TaiwanBarService, taiwan_bar_read_scope
from app.research.technical.series import (
    chaikin_money_flow,
    commodity_channel_index,
    keltner_channel,
    supertrend,
    williams_percent_r,
    squeeze_momentum,
    ema_sma_seed,
    macd_sma_seed,
    number,
    percentage_volume_oscillator,
    recursive_kd,
    round_value,
    wilder_rsi,
)


INDICATOR_ALGORITHM_VERSION = "tw.technical.indicators.v5"
ADVANCED_ALGORITHM_VERSION = "tw.technical.advanced.v2"
PRICE_BASIS = "raw_unadjusted"
MAX_DAILY_BARS = 1800
PROFILE_LOOKBACK = 60
SWING_LOOKBACK = 260
BREAKOUT_LIFECYCLE_BARS = 60
PERIOD_SCORE_METHOD_IDS = frozenset({"ma", "ema_macd", "rsi", "atr_dmi_adx"})
PERIOD_REPORT_METHOD_IDS = PERIOD_SCORE_METHOD_IDS | {"volume_ma", "roc", "mfi", "donchian_bollinger"}
MAP_INDICATOR_METHOD_IDS = frozenset({"donchian_bollinger", "support_resistance"})


def _number(value: Any) -> float | None:
    return number(value)


def _round(value: Any, digits: int = 4) -> float | None:
    return round_value(value, digits)


def _json_date(value: Any) -> str | None:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    text = str(value or "").strip()
    return text or None


def _period_key(value: date, timeframe: str) -> tuple[int, int]:
    if timeframe == "weekly":
        iso_year, iso_week, _ = value.isocalendar()
        return iso_year, iso_week
    if timeframe == "monthly":
        return value.year, value.month
    return value.year, value.toordinal()


def classify_latest_period(
    points: list[dict[str, Any]],
    *,
    timeframe: str,
    latest_observation_date: date | None = None,
    forming_component: bool = False,
) -> dict[str, Any]:
    latest_date = latest_observation_date or (
        point_date(points[-1].get("time")) if points else None
    )
    if latest_date is None:
        return {
            "status": "missing",
            "latest_period_start": None,
            "latest_observation_date": None,
            "next_trading_date": None,
        }
    if timeframe == "daily":
        return {
            "status": "completed",
            "latest_period_start": latest_date.isoformat(),
            "latest_observation_date": latest_date.isoformat(),
            "next_trading_date": next_taiwan_trading_day(
                latest_date,
                include_value=False,
            ).isoformat(),
        }
    next_date = next_taiwan_trading_day(latest_date, include_value=False)
    status = (
        "completed"
        if not forming_component and _period_key(next_date, timeframe) != _period_key(latest_date, timeframe)
        else "current_partial"
    )
    period_start = (
        latest_date - timedelta(days=latest_date.weekday())
        if timeframe == "weekly"
        else date(latest_date.year, latest_date.month, 1)
    )
    return {
        "status": status,
        "latest_period_start": period_start.isoformat(),
        "latest_observation_date": latest_date.isoformat(),
        "next_trading_date": next_date.isoformat(),
    }


def _ema_sma_seed(
    values: list[float | None],
    period: int,
) -> list[float | None]:
    return ema_sma_seed(values, period)


def _wilder_rsi(
    closes: list[float | None],
    period: int,
) -> list[float | None]:
    return wilder_rsi(closes, period)


def _macd_sma_seed(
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
    return macd_sma_seed(
        closes,
        fast_period=fast_period,
        slow_period=slow_period,
        signal_period=signal_period,
    )


def _recursive_kd(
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
    return recursive_kd(
        highs,
        lows,
        closes,
        period=period,
        smooth_period=smooth_period,
    )


def _pvo(
    volumes: list[float | None],
    *,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    return percentage_volume_oscillator(
        volumes,
        fast_period=fast_period,
        slow_period=slow_period,
        signal_period=signal_period,
    )


def _vwap(
    points: list[dict[str, Any]],
    *,
    interval: str | None = None,
) -> list[float | None]:
    """Calculate session VWAP only for intraday evidence.

    ``interval=None`` preserves the compatibility behavior for older report
    callers that do not carry an explicit Bar interval. Canonical Taiwan Bar
    callers always pass their interval and therefore cannot expose a
    request-window cumulative value as daily/weekly/monthly session VWAP.
    """

    if interval in {"1d", "1w", "1mo"}:
        return [None] * len(points)

    dates = [point_date(point.get("time")) for point in points]
    session_scoped = interval in {"1m", "5m", "15m", "30m", "1h", "4h"} or any(
        current is not None and current == previous
        for previous, current in zip(dates, dates[1:])
    )
    cumulative_price_volume = 0.0
    cumulative_volume = 0.0
    active_date: date | None = None
    output: list[float | None] = []
    for index, point in enumerate(points):
        current_date = dates[index]
        if session_scoped and active_date is not None and current_date != active_date:
            cumulative_price_volume = 0.0
            cumulative_volume = 0.0
        active_date = current_date
        high = _number(point.get("high"))
        low = _number(point.get("low"))
        close = _number(point.get("close"))
        volume = _number(point.get("volume"))
        if high is None or low is None or close is None or volume is None or volume <= 0:
            cumulative_price_volume = 0.0
            cumulative_volume = 0.0
            output.append(None)
            continue
        typical_price = (high + low + close) / 3
        cumulative_price_volume += typical_price * volume
        cumulative_volume += volume
        output.append(_round(cumulative_price_volume / cumulative_volume, 8))
    return output


def _twap(points: list[dict[str, Any]]) -> list[float | None]:
    output: list[float | None] = []
    total = 0.0
    count = 0
    for point in points:
        close = _number(point.get("close"))
        if close is None:
            output.append(None)
            continue
        total += close
        count += 1
        output.append(total / count)
    return output


def _obv(
    closes: list[float | None],
    volumes: list[float | None],
) -> list[float | None]:
    """Calculate OBV with an explicit reset after missing-volume evidence."""

    output: list[float | None] = []
    previous_close: float | None = None
    current_obv = 0.0
    for close, volume in zip(closes, volumes):
        if close is None or volume is None or volume < 0:
            previous_close = None
            current_obv = 0.0
            output.append(None)
            continue
        if previous_close is not None:
            if close > previous_close:
                current_obv += volume
            elif close < previous_close:
                current_obv -= volume
        output.append(_round(current_obv, 4))
        previous_close = close
    return output


def indicator_method_catalog(
    parameters: TechnicalAnalysisParameters,
) -> dict[str, dict[str, Any]]:
    catalog = {
        "ma": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["ma"],
            "method": "simple_moving_average",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {"windows": list(parameters.ma_windows)},
            "warmup_bars": max(parameters.ma_windows),
        },
        "volume_ma": {
            "input_dependency": "rolling_window", "requires_price_basis": False, "output_fields": ["volume_ma"],
            "method": "simple_moving_average",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {"windows": list(parameters.volume_ma_windows)},
            "warmup_bars": max(parameters.volume_ma_windows),
        },
        "ema_macd": {
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["ema", "macd"],
            "method": "ema_sma_seed",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {
                "fast": parameters.macd_fast_period,
                "slow": parameters.macd_slow_period,
                "signal": parameters.macd_signal_period,
            },
            "warmup_bars": parameters.macd_slow_period + parameters.macd_signal_period - 1,
        },
        "rsi": {
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["rsi"],
            "method": "wilder_smoothed_gain_loss",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {"period": parameters.rsi_period},
            "warmup_bars": parameters.rsi_period + 1,
        },
        "atr_dmi_adx": {
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["atr", "adx"],
            "method": "wilder_smoothed_true_range_directional_movement",
            "algorithm_version": "tw.technical.indicators.v1-compatible",
            "parameters": {
                "atr_period": parameters.atr_period,
                "adx_period": parameters.adx_period,
            },
            "warmup_bars": max(parameters.atr_period, parameters.adx_period * 2),
        },
        "roc": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["roc"],
            "method": "close_rate_of_change",
            "algorithm_version": "tw.technical.indicators.v1-compatible",
            "parameters": {"period": parameters.roc_period},
            "warmup_bars": parameters.roc_period + 1,
        },
        "mfi": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["mfi"],
            "method": "typical_price_raw_money_flow",
            "algorithm_version": "tw.technical.indicators.v1-compatible",
            "parameters": {"period": parameters.mfi_period},
            "warmup_bars": parameters.mfi_period + 1,
        },
        "cmf": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["cmf"],
            "method": "close_location_volume_ratio", "algorithm_version": "omi.research.technical.cmf.v1",
            "parameters": {"period": parameters.cmf_period}, "warmup_bars": parameters.cmf_period,
            "semantics": "raw_share_volume_weighted; not observed capital flow; zero_range=0; zero_total_volume=null",
        },
        "cci": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["cci"],
            "method": "typical_price_sma_mean_absolute_deviation", "algorithm_version": "omi.research.technical.cci.v1",
            "parameters": {"period": parameters.cci_period, "constant": 0.015}, "warmup_bars": parameters.cci_period,
            "semantics": "complete_window; zero_mean_deviation=0; invalid_input=null",
        },
        "keltner": {
            "default_read": False,
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["keltner"],
            "method": "close_ema_sma_seed_plus_minus_wilder_atr",
            "algorithm_version": "omi.research.technical.keltner.v1",
            "parameters": {"period": parameters.keltner_period, "atr_period": parameters.keltner_atr_period,
                           "multiplier": parameters.keltner_multiplier},
            "warmup_bars": max(parameters.keltner_period, parameters.keltner_atr_period),
        },
        "supertrend": {
            "default_read": False,
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["supertrend"],
            "method": "hl2_wilder_atr_final_bands_previous_direction",
            "algorithm_version": "omi.research.technical.supertrend.v1",
            "parameters": {"atr_period": parameters.supertrend_atr_period, "multiplier": parameters.supertrend_multiplier},
            "warmup_bars": parameters.supertrend_atr_period,
            "semantics": "initial_down=-1; up=1; equality_holds; update_bands_before_direction; invalid_resets",
        },
        "williams_r": {
            "default_read": False,
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["williams_r"],
            "method": "unsmoothed_close_range_position",
            "algorithm_version": "omi.research.technical.williams_r.v1",
            "parameters": {"period": parameters.williams_r_period}, "warmup_bars": parameters.williams_r_period,
            "semantics": "range=-100..0; zero_range=null; equivalent_to_same_window_RSV_minus_100; not_an_independent_vote",
        },
        "squeeze": {
            "default_read": False,
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["squeeze"],
            "method": "bb_population_stddev_vs_ema_wilder_kc_with_linreg_endpoint",
            "algorithm_version": "omi.research.technical.squeeze.v1",
            "parameters": {"bb_period": parameters.bollinger_period, "bb_multiplier": parameters.bollinger_std_dev,
                           "kc_period": parameters.keltner_period, "kc_atr_period": parameters.keltner_atr_period,
                           "kc_multiplier": parameters.squeeze_kc_multiplier, "momentum_period": parameters.squeeze_momentum_period},
            "warmup_bars": max(parameters.bollinger_period, parameters.keltner_period,
                               parameters.keltner_atr_period, 2 * parameters.squeeze_momentum_period - 1) + 1,
            "semantics": "strict_inside=on; strict_outside=off; equality_or_mixed=neutral; on_to_non_on=release; direction_separate; not_exact_TTM",
        },
        "donchian_bollinger": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["donchian", "bollinger"],
            "method": "rolling_extrema_and_population_stddev",
            "algorithm_version": "tw.technical.indicators.v1-compatible",
            "parameters": {
                "donchian_period": parameters.donchian_period,
                "bollinger_period": parameters.bollinger_period,
                "bollinger_std_dev": parameters.bollinger_std_dev,
            },
            "warmup_bars": max(parameters.donchian_period, parameters.bollinger_period),
        },
        "kd": {
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["kd"],
            "method": "rsv_recursive_alpha_seed_50",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {
                "period": parameters.kd_period,
                "smooth_period": parameters.kd_smooth_period,
                "alpha": _round(1 / parameters.kd_smooth_period, 8),
                "seed": 50,
                "j_formula": "3*k-2*d",
            },
            "warmup_bars": parameters.kd_period,
        },
        "support_resistance": {
            "input_dependency": "rolling_window", "requires_price_basis": True, "output_fields": ["support_resistance"],
            "method": "prior_window_extrema_excluding_current_bar",
            "algorithm_version": "tw.technical.indicators.v1-compatible",
            "parameters": {"period": parameters.support_resistance_period},
            "warmup_bars": parameters.support_resistance_period + 1,
        },
        "pvo": {
            "input_dependency": "full_seed", "requires_price_basis": False, "output_fields": ["pvo"],
            "method": "percentage_volume_oscillator_ema_sma_seed",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {
                "fast": parameters.pvo_fast_period,
                "slow": parameters.pvo_slow_period,
                "signal": parameters.pvo_signal_period,
            },
            "warmup_bars": parameters.pvo_slow_period + parameters.pvo_signal_period - 1,
        },
        "vwap": {
            # Session reset is implemented, but keep conservative dependency until
            # a per-session scope is qualified by the Bar owner.
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["vwap"],
            "method": "intraday_session_reset_typical_price_volume",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {},
            "warmup_bars": 1,
            "applicable_intervals": ["1m", "5m", "15m", "30m", "1h", "4h"],
        },
        "obv": {
            "input_dependency": "full_seed", "requires_price_basis": True, "output_fields": ["obv"],
            "method": "on_balance_volume_no_missing_carry",
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "parameters": {},
            "warmup_bars": 2,
        },
    }
    for name, method in catalog.items():
        if name in {"volume_ma", "pvo"}:
            fields = ("volume",)
        elif name in {"ma", "ema_macd", "rsi", "roc"}:
            fields = ("close",)
        elif name == "obv":
            fields = ("close", "volume")
        elif name in {"vwap", "mfi", "cmf"}:
            fields = ("high", "low", "close", "volume")
        elif name == "support_resistance":
            fields = ("high", "low")
        else:
            fields = ("high", "low", "close")
        method["required_fields"] = list(fields)
    return catalog


def _indicator_parameter_contract(
    parameters: TechnicalAnalysisParameters,
    method_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    result = {
        "ma_windows": list(parameters.ma_windows),
        "volume_ma_windows": list(parameters.volume_ma_windows),
        "ema_fast": parameters.macd_fast_period,
        "ema_slow": parameters.macd_slow_period,
        "macd_fast": parameters.macd_fast_period,
        "macd_slow": parameters.macd_slow_period,
        "macd_signal": parameters.macd_signal_period,
        "rsi_period": parameters.rsi_period,
        "atr_period": parameters.atr_period,
        "adx_period": parameters.adx_period,
        "roc_period": parameters.roc_period,
        "mfi_period": parameters.mfi_period,
        "cmf_period": parameters.cmf_period,
        "cci_period": parameters.cci_period,
        "donchian_period": parameters.donchian_period,
        "bollinger_period": parameters.bollinger_period,
        "bollinger_std_dev": parameters.bollinger_std_dev,
        "kd_period": parameters.kd_period,
        "kd_smooth_period": parameters.kd_smooth_period,
        "support_resistance_period": parameters.support_resistance_period,
    }
    # New opt-in methods must not expand legacy calculation metadata. These
    # parameter names are the existing renderer contract, not method inventory.
    for method, keys in {
        "keltner": ("keltner_period", "keltner_atr_period", "keltner_multiplier"),
        "supertrend": ("supertrend_atr_period", "supertrend_multiplier"),
        "williams_r": ("williams_r_period",),
        "squeeze": ("keltner_period", "keltner_atr_period", "squeeze_kc_multiplier", "squeeze_momentum_period"),
    }.items():
        if method_ids is None or method in method_ids:
            result.update({key: getattr(parameters, key) for key in keys})
    return result


def calculate_canonical_indicator_points(
    points: list[dict[str, Any]],
    *,
    parameters: TechnicalAnalysisParameters | None = None,
    interval: str | None = None,
    method_ids: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    resolved = parameters or get_technical_analysis_parameters()
    selected = frozenset(indicator_method_catalog(resolved)) if method_ids is None else method_ids
    unknown = selected - indicator_method_catalog(resolved).keys()
    if unknown:
        raise ValueError(f"Unknown technical methods: {sorted(unknown)}")
    base_points = indicator_service.calculate_indicator_points_from_ohlc_points(
        points,
        max_gap_days=None,
        parameters=resolved,
        # These canonical methods below replace the older report formulas.
        # Never calculate the discarded EMA/RSI/KD arrays a second time.
        method_ids=selected - {"ema_macd", "rsi", "kd", "cmf", "cci", "keltner", "supertrend", "williams_r", "squeeze"},
    )
    closes = [_number(point.get("close")) for point in points]
    highs = [_number(point.get("high")) for point in points]
    lows = [_number(point.get("low")) for point in points]
    volumes = [_number(point.get("volume")) for point in points]
    empty = [None] * len(points)
    fast, slow, macd, signal, histogram = _macd_sma_seed(
        closes,
        fast_period=resolved.macd_fast_period,
        slow_period=resolved.macd_slow_period,
        signal_period=resolved.macd_signal_period,
    ) if "ema_macd" in selected else (empty,) * 5
    rsi = _wilder_rsi(closes, resolved.rsi_period) if "rsi" in selected else empty
    rsv, kd_k, kd_d, kd_j = _recursive_kd(
        highs,
        lows,
        closes,
        period=resolved.kd_period,
        smooth_period=resolved.kd_smooth_period,
    ) if "kd" in selected else (empty,) * 4
    pvo, pvo_signal, pvo_histogram = _pvo(
        volumes,
        fast_period=resolved.pvo_fast_period,
        slow_period=resolved.pvo_slow_period,
        signal_period=resolved.pvo_signal_period,
    ) if "pvo" in selected else (empty,) * 3
    vwap = _vwap(points, interval=interval) if "vwap" in selected else empty
    twap = _twap(points) if method_ids is None else empty
    obv = _obv(closes, volumes) if "obv" in selected else empty
    cmf = chaikin_money_flow(highs, lows, closes, volumes, resolved.cmf_period) if "cmf" in selected else empty
    cci = commodity_channel_index(highs, lows, closes, resolved.cci_period) if "cci" in selected else empty
    keltner = keltner_channel(highs, lows, closes, period=resolved.keltner_period,
        atr_period=resolved.keltner_atr_period, multiplier=resolved.keltner_multiplier) if "keltner" in selected else empty
    trend = supertrend(highs, lows, closes, atr_period=resolved.supertrend_atr_period,
        multiplier=resolved.supertrend_multiplier) if "supertrend" in selected else empty
    williams = williams_percent_r(highs, lows, closes, resolved.williams_r_period) if "williams_r" in selected else empty
    squeeze = squeeze_momentum(highs, lows, closes, bb_period=resolved.bollinger_period,
        bb_multiplier=resolved.bollinger_std_dev, kc_period=resolved.keltner_period,
        kc_atr_period=resolved.keltner_atr_period, kc_multiplier=resolved.squeeze_kc_multiplier,
        momentum_period=resolved.squeeze_momentum_period) if "squeeze" in selected else empty
    output: list[dict[str, Any]] = []
    parameter_contract = _indicator_parameter_contract(resolved, method_ids)
    for index, base_point in enumerate(base_points):
        output.append(
            {
                **base_point,
                "algorithm_version": INDICATOR_ALGORITHM_VERSION,
                "price_basis": _point_price_basis(points),
                "calculation_role": "backend_authoritative",
                "parameter_contract": parameter_contract,
                "ema": {
                    f"ema{resolved.macd_fast_period}": fast[index],
                    f"ema{resolved.macd_slow_period}": slow[index],
                },
                "macd": {
                    "macd": macd[index],
                    "signal": signal[index],
                    "histogram": histogram[index],
                },
                "rsi": {f"rsi{resolved.rsi_period}": rsi[index]},
                "cmf": {f"cmf{resolved.cmf_period}": cmf[index]},
                "cci": {f"cci{resolved.cci_period}": cci[index]},
                "keltner": keltner[index], "supertrend": trend[index],
                "williams_r": {f"williams_r{resolved.williams_r_period}": williams[index]},
                "squeeze": squeeze[index],
                "kd": {
                    "rsv": rsv[index],
                    f"k{resolved.kd_period}": kd_k[index],
                    f"d{resolved.kd_period}": kd_d[index],
                    f"j{resolved.kd_period}": kd_j[index],
                },
                "pvo": {
                    "pvo": pvo[index],
                    "signal": pvo_signal[index],
                    "histogram": pvo_histogram[index],
                },
                "vwap": vwap[index],
                "twap": twap[index],
                "obv": obv[index],
            }
        )
    if method_ids is not None:
        fields = {"time", "close", "volume", "change", "change_pct", "algorithm_version",
                  "price_basis", "calculation_role", "parameter_contract"}
        for method in selected:
            fields.update({"ema_macd": ("ema", "macd"), "atr_dmi_adx": ("atr", "adx"),
                           "donchian_bollinger": ("donchian", "bollinger")}.get(method, (method,)))
        output = [{key: value for key, value in point.items() if key in fields} for point in output]
    return output


def _warmup_status(
    snapshot: Mapping[str, Any] | None,
    *,
    available_bars: int,
    method_catalog: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    snapshot = snapshot or {}
    status: dict[str, Any] = {}
    for key, method in method_catalog.items():
        required = int(method.get("warmup_bars") or 1)
        value = snapshot.get(key)
        if key == "ema_macd":
            value = snapshot.get("macd")
        elif key == "atr_dmi_adx":
            value = snapshot.get("adx")
        elif key == "donchian_bollinger":
            value = snapshot.get("bollinger")
        status[key] = {
            "status": "ready" if available_bars >= required and value not in (None, {}) else "warming_up",
            "required_bars": required,
            "available_bars": available_bars,
        }
    return status


def _snapshot_for_timeframe(
    points: list[dict[str, Any]],
    *,
    timeframe: str,
    parameters: TechnicalAnalysisParameters,
    method_catalog: dict[str, dict[str, Any]],
    latest_observation_date: date | None = None,
    current_partial_point: Mapping[str, Any] | None = None,
    forming_component: bool = False,
    volume_unit: str = "shares",
    calculated_points: list[dict[str, Any]] | None = None,
    current_partial_calculated: dict[str, Any] | None = None,
    allow_internal_calculation: bool = True,
) -> dict[str, Any]:
    period = classify_latest_period(
        points,
        timeframe=timeframe,
        latest_observation_date=latest_observation_date,
        forming_component=forming_component,
    )
    calculated = (
        calculate_canonical_indicator_points(points, parameters=parameters)
        if allow_internal_calculation
        else list(calculated_points or [])
    )
    latest = calculated[-1] if calculated else None
    completed = latest
    partial = None
    completed_bars = len(calculated)
    if timeframe == "daily" and current_partial_point is not None:
        if allow_internal_calculation:
            projected = calculate_canonical_indicator_points(
                [*points, dict(current_partial_point)],
                parameters=parameters,
            )
            partial = projected[-1] if projected else None
        else:
            partial = current_partial_calculated
        if partial is not None:
            partial = {
                **partial,
                "open": current_partial_point.get("open"),
                "high": current_partial_point.get("high"),
                "low": current_partial_point.get("low"),
                "bar_status": current_partial_point.get("bar_status") or "intraday_partial",
                "session_close_finalization": current_partial_point.get(
                    "session_close_finalization"
                ),
                "official_daily_confirmed": current_partial_point.get(
                    "official_daily_confirmed",
                    False,
                ),
                "event_time": current_partial_point.get("event_time"),
                "source": current_partial_point.get("source"),
                **{key: current_partial_point[key] for key in ("release_status", "raw_receipt_id", "trading_scope")
                   if key in current_partial_point},
                "volume_semantics": current_partial_point.get("volume_semantics"),
                "volume_unit": volume_unit,
                "price_unit": "TWD",
                "currency": "TWD",
                "source_capability": "daily.ohlcv",
                "indicator_semantics": {
                    "price_based": "intraday_partial",
                    "range_based": "intraday_partial",
                    "volume_based": ("not_applicable_to_current_partial"
                        if partial.get("volume_based_observation_usable") is False
                        else "partial_cumulative_volume"),
                },
                "decision_usable": False,
                "volume_based_decision_usable": False,
                "warnings": (["Current-partial volume indicators are unavailable under the canonical observation contract."]
                    if partial.get("volume_based_observation_usable") is False else [
                        "Volume-based values use current cumulative session volume and are not finalized daily indicators."]),
            }
        period = {
            "status": current_partial_point.get("bar_status") or "intraday_partial",
            "latest_period_start": _json_date(current_partial_point.get("time")),
            "latest_observation_date": _json_date(current_partial_point.get("time")),
            "next_trading_date": period.get("next_trading_date"),
        }
    elif period["status"] == "current_partial" and calculated:
        partial = latest
        completed = calculated[-2] if len(calculated) > 1 else None
        completed_bars = max(0, len(calculated) - 1)
        if partial is not None:
            partial = {**partial, "bar_status": "current_period_partial"}
    if completed is not None:
        completed = {
            **completed,
            "bar_status": "completed",
            "volume_unit": volume_unit,
            "price_unit": "TWD",
            "currency": "TWD",
            "source_capability": "daily.ohlcv",
        }
    if partial is not None:
        partial = {
            **partial,
            "volume_unit": volume_unit,
            "price_unit": "TWD",
            "currency": "TWD",
            "source_capability": "daily.ohlcv",
        }
    return {
        "timeframe": timeframe,
        "period": period,
        "completed": completed,
        "current_partial": partial,
        "decision_snapshot": "completed",
        "available_bars": len(calculated) + (1 if current_partial_point is not None else 0),
        "completed_bars": completed_bars,
        "warmup": _warmup_status(
            completed,
            available_bars=completed_bars,
            method_catalog=method_catalog,
        ),
    }


def _point_price_basis(points):
    return points[0].get("price_basis", PRICE_BASIS) if points else PRICE_BASIS


def build_corporate_action_contract(
    history: Mapping[str, Any] | None,
    *,
    analysis_start: date | None,
    analysis_end: date | None,
) -> dict[str, Any]:
    history = history or {}
    from app.market.tw_bar_service import analysis_basis_for_window
    analysis_basis = analysis_basis_for_window(history.get("analysis_basis"), analysis_start) or {}
    anchor = point_date(analysis_basis.get("anchor_trade_date")) or analysis_end
    cache_status = str(history.get("cache_status") or "missing")
    coverage_evidence_status = str(history.get("coverage_evidence_status") or cache_status)
    coverage_start = point_date(history.get("coverage_start"))
    coverage_end = point_date(history.get("coverage_end"))
    actions: list[dict[str, Any]] = []
    affected_dates: set[date] = set()
    for event in history.get("results") or []:
        if not isinstance(event, Mapping) or str(event.get("event_type") or "") != "ex_dividend":
            continue
        event_date = point_date(event.get("start_date"))
        if event_date is None:
            continue
        if analysis_start and event_date < analysis_start:
            continue
        if anchor and event_date > anchor:
            continue
        affected_dates.add(event_date)
        actions.append(
            {
                "event_id": event.get("event_id"),
                "effective_date": event_date.isoformat(),
                "cash_dividend": event.get("cash_dividend"),
                "stock_dividend_ratio": event.get("stock_dividend_ratio"),
                "source": event.get("source_name") or event.get("source"),
            }
        )
    if analysis_basis:
        actions = [dict(item) for item in analysis_basis.get("event_factors", ())
            if (analysis_start is None or point_date(item["effective_date"]) > analysis_start)
            and (anchor is None or point_date(item["effective_date"]) <= anchor)]
        affected_dates = {point_date(item["effective_date"]) for item in actions if float(item["factor"]) != 1}
        for item in analysis_basis.get("unresolved", ()):
            day = point_date(item.get("effective_date"))
            if day and (analysis_start is None or day > analysis_start) and (anchor is None or day <= anchor):
                actions.append(dict(item))
                affected_dates.add(day)
    coverage_status = (
        "missing"
        if coverage_evidence_status == "missing"
        else "complete"
        if coverage_evidence_status == "current"
        and analysis_start is not None
        and analysis_end is not None
        and coverage_start is not None
        and coverage_end is not None
        and coverage_start <= analysis_start
        and coverage_end >= analysis_end
        and history.get("result_complete") is not False
        and history.get("total_count", 0) <= history.get("returned_count", history.get("total_count", 0))
        else "partial"
    )
    if analysis_basis:
        coverage_status = analysis_basis.get("coverage_status", "partial")
    warnings = []
    if history.get("warning"):
        warnings.append(str(history["warning"]))
    if coverage_status != "complete":
        warnings.append(
            "Corporate-action coverage is incomplete; calculations use raw unadjusted prices and affected-window signals are downgraded."
        )
    if affected_dates and not analysis_basis.get("adjustment_applied"):
        warnings.append(
            "Known ex-dividend events occur inside the analysis window; affected pivots and breakout evidence are excluded or suppressed."
        )
    source_names = sorted(
        {
            str(value).strip()
            for value in [
                *(history.get("sources") or []),
                *(action.get("source") for action in actions),
            ]
            if str(value or "").strip()
        }
    )
    absence_semantics = (
        "matching_events_observed"
        if actions
        else "none_observed_in_complete_checked_range"
        if coverage_status == "complete"
        else "unknown_outside_checked_range"
    )
    return {
        "price_basis": analysis_basis.get("price_basis", PRICE_BASIS),
        "adjustment_applied": analysis_basis.get("adjustment_applied", False),
        "adjustment_method": analysis_basis.get("adjustment_method", "none"),
        "analysis_basis": analysis_basis or None,
        "adjustment_status": analysis_basis.get("adjustment_status", "not_applied"),
        "suppression_dates": sorted(value.isoformat() for value in affected_dates)
            if not analysis_basis or analysis_basis.get("status") != "ready" else [],
        "coverage_status": coverage_status,
        "cache_status": cache_status,
        "coverage_evidence_status": coverage_evidence_status,
        "coverage_start": _json_date(coverage_start),
        "coverage_end": _json_date(coverage_end),
        "checked_through_date": _json_date(coverage_end),
        "source_scope": {
            "providers": source_names,
            "coverage_start": _json_date(coverage_start),
            "coverage_end": _json_date(coverage_end),
            "cache_status": cache_status,
        },
        "absence_semantics": absence_semantics,
        "relevant_analysis_start": _json_date(analysis_start),
        "relevant_analysis_end": _json_date(analysis_end),
        "affected_events": actions,
        "affected_dates": sorted(value.isoformat() for value in affected_dates),
        "warnings": warnings,
    }


def _corporate_contract_for_points(
    history: Mapping[str, Any] | None,
    points: list[dict[str, Any]],
    *,
    lookback_bars: int | None = None,
) -> dict[str, Any]:
    selected = points[-lookback_bars:] if lookback_bars is not None else points
    return build_corporate_action_contract(
        history,
        analysis_start=(point_date(selected[0].get("time")) if selected else None),
        analysis_end=(point_date(selected[-1].get("time")) if selected else None),
    )


def _corporate_summary(contract: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: contract.get(key)
        for key in (
            "price_basis",
            "adjustment_applied",
            "adjustment_method",
            "coverage_status",
            "coverage_start",
            "coverage_end",
            "checked_through_date",
            "source_scope",
            "absence_semantics",
            "relevant_analysis_start",
            "relevant_analysis_end",
            "affected_dates",
            "suppression_dates",
            "analysis_basis",
            "adjustment_status",
        )
    }


def _apply_capability_corporate_contract(
    payload: dict[str, Any],
    *,
    contract: Mapping[str, Any],
    source_refs: list[dict[str, str]],
) -> None:
    payload["corporate_action"] = _corporate_summary(contract)
    payload["price_basis"] = contract.get("price_basis", PRICE_BASIS)
    payload["source_refs"] = source_refs
    payload["warnings"] = list(
        dict.fromkeys(
            [
                *list(payload.get("warnings") or []),
                *list(contract.get("warnings") or []),
            ]
        )
    )
    if (
        (contract.get("coverage_status") != "complete"
         or (contract.get("analysis_basis") or {}).get("status", "ready") != "ready")
        and payload.get("status") not in {"missing", "unavailable"}
    ):
        payload["status"] = "partial"
        payload["decision_usable"] = False


def _qualify_map_capabilities(payloads, contracts, series, technical, *, allow_early_regular=False):
    """Qualify the actual price and quantity windows used by the daily builders."""
    from app.market.tw_technical_service import qualify_technical_window

    if series.requested_interval != "1d":
        return
    methods = technical.availability.methods
    for capability in ("swings", "fibonacci", "breakout", "volume_profile", "anchored_vwap"):
        payload = payloads.get(capability)
        if not payload:
            continue
        contract = contracts[capability]
        fields = ("high", "low", "close")
        if capability in {"breakout", "volume_profile", "anchored_vwap"}:
            fields += ("volume",)
        quality = qualify_technical_window(series, fields=fields,
            first=point_date(contract.get("relevant_analysis_start")), allow_early_regular=allow_early_regular)
        reasons = list(quality["reason_codes"])
        if ((contract.get("analysis_basis") or {}).get("status") != "ready"
                or contract["coverage_status"] != "complete"):
            reasons.append("TW_ANALYSIS_PRICE_BASIS_UNRESOLVED")
        if capability in {"anchored_vwap", "fibonacci"} and not (payloads.get("swings") or {}).get("research_usable"):
            reasons.append("TW_CONFIRMED_SWING_ANCHOR_UNQUALIFIED")
        if capability == "breakout":
            for name in ("support_resistance", "pvo", "volume_ma"):
                method = methods.get(name)
                if method is None or not method.research_usable:
                    reasons.extend(method.reason_codes if method else ("TW_TECHNICAL_METHOD_NOT_EVALUATED",))
        payload["input_qualified"] = not reasons
        if payload["status"] != "ready" and not (
                capability == "volume_profile" and payload["status"] == "partial" and payload.get("poc") is not None):
            reasons.append("TW_TECHNICAL_STRUCTURE_UNAVAILABLE")
        payload.update(quality, research_usable=not reasons, reason_codes=list(dict.fromkeys(reasons)))
        if reasons:
            payload["decision_usable"] = False
            if payload["status"] == "ready":
                payload["status"] = "partial"


def _map_indicator_research_usable(technical, snapshot, corporate):
    methods = technical.availability.methods
    verified_basis = (technical.availability.requested_price_view == "analysis"
                      or corporate["coverage_status"] == "complete" and not corporate.get("affected_dates"))
    return bool(verified_basis and snapshot.get("completed") and any(methods[name].research_usable
        for name in MAP_INDICATOR_METHOD_IDS if name in methods))


def _atr_values(points: list[dict[str, Any]], period: int = 14) -> list[float | None]:
    highs = [_number(point.get("high")) for point in points]
    lows = [_number(point.get("low")) for point in points]
    closes = [_number(point.get("close")) for point in points]
    return indicator_service._atr_series(highs, lows, closes, period)


def build_swing_evidence(
    points: list[dict[str, Any]],
    *,
    affected_dates: Iterable[str] = (),
    left_bars: int = 2,
    right_bars: int = 2,
    atr_multiplier: float = 0.5,
) -> dict[str, Any]:
    dates = [point_date(point.get("time")) for point in points]
    highs = [_number(point.get("high")) for point in points]
    lows = [_number(point.get("low")) for point in points]
    atr = _atr_values(points)
    blocked_dates = {
        item + timedelta(days=offset)
        for raw in affected_dates
        if (item := point_date(raw)) is not None
        for offset in (-1, 0, 1)
    }
    pivots: list[dict[str, Any]] = []
    for index in range(left_bars, len(points) - right_bars):
        current_date = dates[index]
        if current_date is None or current_date in blocked_dates:
            continue
        high = highs[index]
        low = lows[index]
        window_highs = highs[index - left_bars : index + right_bars + 1]
        window_lows = lows[index - left_bars : index + right_bars + 1]
        if any(value is None for value in window_highs + window_lows):
            continue
        candidates: list[tuple[str, float, float]] = []
        if high is not None and high == max(value for value in window_highs if value is not None):
            neighbor_floor = min(
                value for value in window_lows if value is not None
            )
            candidates.append(("high", high, high - neighbor_floor))
        if low is not None and low == min(value for value in window_lows if value is not None):
            neighbor_ceiling = max(
                value for value in window_highs if value is not None
            )
            candidates.append(("low", low, neighbor_ceiling - low))
        for pivot_type, price, prominence in candidates:
            atr_value = atr[index]
            if atr_value is not None and prominence < atr_value * atr_multiplier:
                continue
            confirmed_index = index + right_bars
            confirmed_at = dates[confirmed_index]
            evidence_id = f"swing:{pivot_type}:{current_date.isoformat()}:{price:.4f}"
            pivots.append(
                {
                    "evidence_id": evidence_id,
                    "type": pivot_type,
                    "price": _round(price),
                    "pivot_time": current_date.isoformat(),
                    "confirmed_at": _json_date(confirmed_at),
                    "pivot_index": index,
                    "confirmed_index": confirmed_index,
                    "left_bars": left_bars,
                    "right_bars": right_bars,
                    "prominence": _round(prominence),
                    "prominence_atr": _round(prominence / atr_value) if atr_value not in {None, 0} else None,
                    "status": "confirmed",
                    "price_basis": _point_price_basis(points),
                }
            )
    provisional: list[dict[str, Any]] = []
    for index in range(max(left_bars, len(points) - right_bars), len(points)):
        current_date = dates[index]
        if current_date is None or current_date in blocked_dates:
            continue
        start = max(0, index - left_bars)
        high = highs[index]
        low = lows[index]
        previous_highs = [item for item in highs[start:index] if item is not None]
        previous_lows = [item for item in lows[start:index] if item is not None]
        pivot_type = (
            "high"
            if high is not None and previous_highs and high >= max(previous_highs)
            else "low"
            if low is not None and previous_lows and low <= min(previous_lows)
            else None
        )
        price = high if pivot_type == "high" else low
        if pivot_type and price is not None:
            provisional.append(
                {
                    "evidence_id": f"swing:{pivot_type}:{current_date.isoformat()}:{price:.4f}:provisional",
                    "type": pivot_type,
                    "price": _round(price),
                    "pivot_time": current_date.isoformat(),
                    "confirmed_at": None,
                    "pivot_index": index,
                    "left_bars": left_bars,
                    "right_bars": right_bars,
                    "status": "provisional",
                    "price_basis": _point_price_basis(points),
                }
            )
    return {
        "kind": "tw_technical_swings",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "method": "local_extrema_fractal_with_atr_prominence",
        "parameters": {
            "left_bars": left_bars,
            "right_bars": right_bars,
            "atr_multiplier": atr_multiplier,
        },
        "status": "ready" if pivots else "partial",
        "price_basis": _point_price_basis(points),
        "pivots": pivots[-16:],
        "provisional": provisional[-4:],
        "confirmed_count": len(pivots),
        "limitations": [
            "A pivot becomes confirmed only after right_bars later observations; provisional pivots are never treated as confirmed signals."
        ],
    }


def _last_opposite_pivot_pair(
    pivots: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    for right_index in range(len(pivots) - 1, 0, -1):
        right = pivots[right_index]
        for left_index in range(right_index - 1, -1, -1):
            left = pivots[left_index]
            if left.get("type") != right.get("type"):
                return left, right
    return None


def build_fibonacci_evidence(swings: Mapping[str, Any]) -> dict[str, Any]:
    pivots = [
        item
        for item in swings.get("pivots") or []
        if isinstance(item, Mapping) and item.get("status") == "confirmed"
    ]
    pair = _last_opposite_pivot_pair(pivots)
    if pair is None:
        return {
            "kind": "tw_technical_fibonacci",
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "status": "missing",
            "levels": [],
            "missing": ["technical.swings.confirmed_anchor_pair"],
        }
    start, end = pair
    start_price = _number(start.get("price"))
    end_price = _number(end.get("price"))
    if start_price is None or end_price is None or start_price == end_price:
        return {
            "kind": "tw_technical_fibonacci",
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "status": "missing",
            "levels": [],
            "missing": ["technical.swings.nonzero_anchor_range"],
        }
    direction = "up" if start.get("type") == "low" and end.get("type") == "high" else "down"
    distance = abs(end_price - start_price)
    levels: list[dict[str, Any]] = []
    for ratio in (0.236, 0.382, 0.5, 0.618, 0.786):
        price = end_price - distance * ratio if direction == "up" else end_price + distance * ratio
        levels.append(
            {
                "kind": "retracement",
                "ratio": ratio,
                "price": _round(price),
                "price_basis": swings.get("price_basis", PRICE_BASIS),
            }
        )
    for ratio in (1.272, 1.618):
        price = end_price + distance * (ratio - 1) if direction == "up" else end_price - distance * (ratio - 1)
        levels.append(
            {
                "kind": "extension",
                "ratio": ratio,
                "price": _round(price),
                "price_basis": swings.get("price_basis", PRICE_BASIS),
            }
        )
    return {
        "kind": "tw_technical_fibonacci",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "method": "confirmed_swing_anchor_retracement_extension",
        "status": "ready",
        "direction": direction,
        "anchor_ids": [start.get("evidence_id"), end.get("evidence_id")],
        "anchor_start_id": start.get("evidence_id"),
        "anchor_end_id": end.get("evidence_id"),
        "anchor_start": start,
        "anchor_end": end,
        "price_basis": swings.get("price_basis", PRICE_BASIS),
        "levels": levels,
        "confluence_method": "exact_level_only_v1",
    }


def build_divergence_evidence(
    swings: Mapping[str, Any],
    canonical_points: list[dict[str, Any]],
    *,
    parameters: TechnicalAnalysisParameters,
) -> dict[str, Any]:
    rsi_by_index = {
        index: _number((point.get("rsi") or {}).get(parameters.rsi_key))
        for index, point in enumerate(canonical_points)
    }
    divergences: list[dict[str, Any]] = []
    pivots = [item for item in swings.get("pivots") or [] if isinstance(item, Mapping)]
    for pivot_type, direction in (("low", "bullish"), ("high", "bearish")):
        selected = [item for item in pivots if item.get("type") == pivot_type]
        if len(selected) < 2:
            continue
        previous, current = selected[-2], selected[-1]
        previous_price = _number(previous.get("price"))
        current_price = _number(current.get("price"))
        previous_rsi = rsi_by_index.get(int(previous.get("pivot_index") or 0))
        current_rsi = rsi_by_index.get(int(current.get("pivot_index") or 0))
        matches = (
            direction == "bullish"
            and previous_price is not None
            and current_price is not None
            and current_price < previous_price
            and previous_rsi is not None
            and current_rsi is not None
            and current_rsi > previous_rsi
        ) or (
            direction == "bearish"
            and previous_price is not None
            and current_price is not None
            and current_price > previous_price
            and previous_rsi is not None
            and current_rsi is not None
            and current_rsi < previous_rsi
        )
        if matches:
            divergences.append(
                {
                    "type": f"regular_{direction}",
                    "direction": direction,
                    "first_pivot_id": previous.get("evidence_id"),
                    "second_pivot_id": current.get("evidence_id"),
                    "price_change_pct": _round((current_price - previous_price) / previous_price * 100),
                    "indicator": parameters.rsi_key,
                    "indicator_change": _round(current_rsi - previous_rsi),
                    "bars_apart": int(current.get("pivot_index") or 0) - int(previous.get("pivot_index") or 0),
                    "status": "confirmed",
                }
            )
    return {
        "kind": "tw_technical_divergence",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "method": "confirmed_price_pivots_aligned_to_wilder_rsi",
        "status": "ready" if divergences else "ready_empty",
        "divergences": divergences,
        "hidden_divergence_enabled": False,
        "limitations": ["Only regular RSI divergence on confirmed price pivots is enabled in v1."],
    }


def build_breakout_evidence(
    points: list[dict[str, Any]],
    canonical_points: list[dict[str, Any]],
    *,
    corporate_action_contract: Mapping[str, Any],
    level: float | None = None,
    parameters: TechnicalAnalysisParameters | None = None,
) -> dict[str, Any]:
    resolved = parameters or get_technical_analysis_parameters()
    if len(points) < 2 or not canonical_points:
        return {
            "kind": "tw_technical_breakout",
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "status": "missing",
            "state": "unavailable",
        }
    current_index = len(points) - 1
    current = points[current_index]

    def level_for_index(index: int) -> float | None:
        explicit = _number(level)
        if explicit is not None:
            return explicit
        indicator = canonical_points[index] if index < len(canonical_points) else {}
        configured = _number(
            (indicator.get("support_resistance") or {}).get(resolved.resistance_key)
        )
        if configured is not None:
            return configured
        start = max(0, index - resolved.support_resistance_period)
        prior_highs = [_number(point.get("high")) for point in points[start:index]]
        valid_highs = [value for value in prior_highs if value is not None]
        if len(valid_highs) < min(resolved.support_resistance_period, index):
            return None
        return max(valid_highs) if valid_highs else None

    def confirmation_for_index(index: int, breakout_level: float) -> dict[str, Any] | None:
        point = points[index]
        indicator = canonical_points[index] if index < len(canonical_points) else {}
        candidate_close = _number(point.get("close"))
        if candidate_close is None or candidate_close <= breakout_level:
            return None
        previous_close = _number(points[index - 1].get("close")) if index > 0 else None
        if previous_close is not None and previous_close > breakout_level:
            return None
        candidate_volume = _number(point.get("volume"))
        candidate_volume_ma = _number(
            (indicator.get("volume_ma") or {}).get(resolved.volume_ma_medium_key)
        )
        candidate_ratio = (
            candidate_volume / candidate_volume_ma
            if candidate_volume is not None and candidate_volume_ma not in {None, 0}
            else None
        )
        candidate_pvo = _number((indicator.get("pvo") or {}).get("pvo"))
        confirmed = bool(
            (candidate_ratio or 0) >= resolved.breakout_volume_ratio_threshold
            and (candidate_pvo or 0) > 0
        )
        event_date = _json_date(point.get("time"))
        return {
            "breakout_event_id": f"breakout:{event_date}:{_round(breakout_level)}",
            "breakout_level": breakout_level,
            "breakout_confirmed_at": event_date,
            "breakout_index": index,
            "confirmation_state": "confirmed" if confirmed else "weak_confirmation",
            "volume_ratio": candidate_ratio,
            "pvo": candidate_pvo,
        }

    events: list[dict[str, Any]] = []
    event_scan_start = max(
        1,
        len(points) - resolved.support_resistance_period - BREAKOUT_LIFECYCLE_BARS,
    )
    for index in range(event_scan_start, len(points)):
        candidate_level = level_for_index(index)
        if candidate_level is None:
            continue
        event = confirmation_for_index(index, candidate_level)
        if event is not None:
            events.append(event)

    current_event = next(
        (event for event in reversed(events) if event["breakout_index"] == current_index),
        None,
    )
    prior_event = next(
        (event for event in reversed(events) if event["breakout_index"] < current_index),
        None,
    )
    active_event = current_event or prior_event
    resistance = (
        _number(active_event.get("breakout_level"))
        if active_event is not None
        else level_for_index(current_index)
    )
    high = _number(current.get("high"))
    low = _number(current.get("low"))
    close = _number(current.get("close"))
    volume = _number(current.get("volume"))
    current_indicator = canonical_points[-1]
    volume_ma = _number(
        (current_indicator.get("volume_ma") or {}).get(resolved.volume_ma_medium_key)
    )
    volume_ratio = volume / volume_ma if volume is not None and volume_ma not in {None, 0} else None
    pvo = _number((current_indicator.get("pvo") or {}).get("pvo"))
    previously_confirmed = prior_event is not None
    state = "inside_range"
    quality = "neutral"
    if resistance is not None and close is not None:
        if current_event is not None:
            state = str(current_event["confirmation_state"])
            quality = "positive" if state == "confirmed" else "warning"
        elif prior_event is not None and close < resistance:
            state = "failed"
            quality = "negative"
        elif prior_event is not None and low is not None and low <= resistance <= close:
            state = "retest_held"
            quality = "positive"
        elif prior_event is not None and close > resistance:
            state = "continuation"
            quality = "positive"
        else:
            candidate_level = level_for_index(current_index)
            if high is not None and candidate_level is not None and high > candidate_level >= close:
                state = "rejected_attempt"
                quality = "negative"
    affected_dates = set(corporate_action_contract.get("suppression_dates",
        corporate_action_contract.get("affected_dates")) or [])
    corporate_coverage = str(
        corporate_action_contract.get("coverage_status") or "missing"
    )
    current_date = _json_date(current.get("time"))
    event_date = (
        str(active_event.get("breakout_confirmed_at"))
        if active_event is not None
        else None
    )
    suppressed = bool(current_date in affected_dates or event_date in affected_dates)
    if suppressed:
        state = "suppressed_corporate_action_window"
        quality = "unavailable"
    return {
        "kind": "tw_technical_breakout",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "method": "completed_bar_close_level_volume_pvo_state_machine",
        "status": (
            "partial"
            if suppressed or resistance is None or corporate_coverage != "complete"
            else "ready"
        ),
        "state": state,
        "quality": quality,
        "level": _round(resistance),
        "breakout_event_id": (
            active_event.get("breakout_event_id") if active_event is not None else None
        ),
        "breakout_level": _round(resistance),
        "breakout_confirmed_at": event_date,
        "last_evaluated_at": current_date,
        "confirmation_state": (
            active_event.get("confirmation_state") if active_event is not None else None
        ),
        "level_evidence": (
            "explicit_level" if level is not None else "prior_configured_window_resistance_excluding_candidate_bar"
        ),
        "parameters": {
            "lookback_bars": resolved.support_resistance_period,
            "volume_ratio_threshold": resolved.breakout_volume_ratio_threshold,
            "pvo_threshold": 0,
        },
        "bar_time": current_date,
        "high": _round(high),
        "low": _round(low),
        "close": _round(close),
        "close_distance_pct": _round((close - resistance) / resistance * 100) if close is not None and resistance not in {None, 0} else None,
        "wick_rejected": bool(high is not None and close is not None and resistance is not None and high > resistance >= close),
        "volume_ratio": _round(volume_ratio),
        "pvo": _round(pvo),
        "previously_confirmed": previously_confirmed,
        "bar_status": "completed",
        "price_basis": _point_price_basis(points),
        "decision_usable": (
            not suppressed
            and resistance is not None
            and corporate_coverage == "complete"
        ),
        "corporate_action_coverage_status": corporate_coverage,
    }


def build_volume_profile(
    points: list[dict[str, Any]],
    *,
    bins: int = 24,
    value_area_pct: float = 0.70,
) -> dict[str, Any]:
    selected = points[-PROFILE_LOOKBACK:]
    rows: list[tuple[float, float]] = []
    for point in selected:
        high = _number(point.get("high"))
        low = _number(point.get("low"))
        close = _number(point.get("close"))
        volume = _number(point.get("volume"))
        if high is None or low is None or close is None or volume is None or volume <= 0:
            continue
        rows.append(((high + low + close) / 3, volume))
    if not rows:
        return {
            "kind": "tw_technical_volume_profile",
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "status": "missing",
            "volume_unit": "shares",
            "bins": [],
        }
    minimum = min(price for price, _ in rows)
    maximum = max(price for price, _ in rows)
    width = (maximum - minimum) / bins if maximum > minimum else 1.0
    volumes = [0.0] * bins
    for price, volume in rows:
        index = min(bins - 1, max(0, int((price - minimum) / width)))
        volumes[index] += volume
    total = sum(volumes)
    poc_index = max(range(bins), key=lambda index: (volumes[index], -index))
    included = {poc_index}
    accumulated = volumes[poc_index]
    left = poc_index - 1
    right = poc_index + 1
    while accumulated < total * value_area_pct and (left >= 0 or right < bins):
        left_volume = volumes[left] if left >= 0 else -1
        right_volume = volumes[right] if right < bins else -1
        if right_volume > left_volume:
            included.add(right)
            accumulated += max(0, right_volume)
            right += 1
        else:
            included.add(left)
            accumulated += max(0, left_volume)
            left -= 1
    bin_rows = [
        {
            "index": index,
            "low": _round(minimum + width * index),
            "high": _round(minimum + width * (index + 1)),
            "mid": _round(minimum + width * (index + 0.5)),
            "volume": _round(volume, 2),
            "volume_pct": _round(volume / total * 100) if total else None,
            "in_value_area": index in included,
        }
        for index, volume in enumerate(volumes)
    ]
    return {
        "kind": "tw_technical_volume_profile",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "status": "partial",
        "method": "daily_bar_typical_price_single_bin_allocation",
        "source_granularity": "daily_ohlcv",
        "volume_unit": "shares",
        "confidence": "low",
        "price_basis": _point_price_basis(points),
        "lookback_bars": len(selected),
        "source_row_count": len(rows),
        "poc": bin_rows[poc_index]["mid"],
        "val": bin_rows[min(included)]["low"],
        "vah": bin_rows[max(included)]["high"],
        "value_area_pct": value_area_pct,
        "bins": bin_rows,
        "high_volume_nodes": sorted(bin_rows, key=lambda item: (-float(item["volume"] or 0), item["index"]))[:3],
        "limitations": [
            "Daily bars do not expose trade-by-price or aggressor-side volume; this profile is a low-confidence approximation."
        ],
    }


def build_anchored_vwap(
    points: list[dict[str, Any]],
    swings: Mapping[str, Any],
) -> dict[str, Any]:
    pivots = [item for item in swings.get("pivots") or [] if isinstance(item, Mapping)]
    if not pivots:
        return {
            "kind": "tw_technical_anchored_vwap",
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "status": "missing",
            "missing": ["technical.swings.confirmed_anchor"],
        }
    anchor = pivots[-1]
    anchor_index = int(anchor.get("pivot_index") or 0)
    numerator = 0.0
    denominator = 0.0
    used = 0
    for point in points[anchor_index:]:
        high = _number(point.get("high"))
        low = _number(point.get("low"))
        close = _number(point.get("close"))
        volume = _number(point.get("volume"))
        if high is None or low is None or close is None or volume is None or volume <= 0:
            continue
        typical = (high + low + close) / 3
        numerator += typical * volume
        denominator += volume
        used += 1
    return {
        "kind": "tw_technical_anchored_vwap",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "status": "ready" if denominator > 0 else "missing",
        "method": "daily_typical_price_volume_weighted_from_confirmed_swing",
        "source_granularity": "daily_ohlcv",
        "confidence": "medium" if used >= 5 else "low",
        "anchor_evidence_id": anchor.get("evidence_id"),
        "anchor_time": anchor.get("pivot_time"),
        "anchor_price": anchor.get("price"),
        "value": _round(numerator / denominator) if denominator > 0 else None,
        "cumulative_volume": _round(denominator, 2) if denominator > 0 else None,
        "used_bars": used,
        "price_basis": _point_price_basis(points),
        "limitations": ["Daily-bar typical price is used; this is not an official intraday VWAP."],
    }


_RELATIVE_STRENGTH_HORIZONS = (5, 20, 60)


def _relative_strength_leg(
    stock_points: list[dict[str, Any]],
    benchmark_points: list[dict[str, Any]],
    benchmark_observed_dates: list[date] | None = None,
) -> dict[str, Any]:
    stock_by_date = {
        parsed: _number(point.get("close"))
        for point in stock_points
        if (parsed := point_date(point.get("time"))) is not None
    }
    benchmark_by_date = {
        parsed: _number(point.get("close"))
        for point in benchmark_points
        if (parsed := point_date(point.get("time"))) is not None
    }
    stock_dates = sorted(value for value, close in stock_by_date.items() if close is not None)
    benchmark_dates = benchmark_observed_dates or sorted(
        value for value, close in benchmark_by_date.items() if close is not None
    )
    aligned_dates = sorted(set(stock_dates).intersection(benchmark_dates))
    horizons: dict[str, Any] = {}
    for bars in _RELATIVE_STRENGTH_HORIZONS:
        if len(aligned_dates) <= bars:
            horizons[f"{bars}d"] = {
                "stock_return_pct": None,
                "benchmark_return_pct": None,
                "excess_return_pct": None,
                "status": "warming_up",
            }
            continue
        end_date = aligned_dates[-1]
        start_date = aligned_dates[-bars - 1]
        stock_start = stock_by_date[start_date]
        stock_end = stock_by_date[end_date]
        benchmark_start = benchmark_by_date[start_date]
        benchmark_end = benchmark_by_date[end_date]
        stock_return = (stock_end / stock_start - 1) * 100 if stock_start not in {None, 0} and stock_end is not None else None
        benchmark_return = (benchmark_end / benchmark_start - 1) * 100 if benchmark_start not in {None, 0} and benchmark_end is not None else None
        excess = stock_return - benchmark_return if stock_return is not None and benchmark_return is not None else None
        horizons[f"{bars}d"] = {
            "from_date": start_date.isoformat(),
            "to_date": end_date.isoformat(),
            "stock_return_pct": _round(stock_return),
            "benchmark_return_pct": _round(benchmark_return),
            "excess_return_pct": _round(excess),
            "status": "ready" if excess is not None else "missing",
        }
    stock_latest = stock_dates[-1] if stock_dates else None
    benchmark_latest = benchmark_dates[-1] if benchmark_dates else None
    aligned_latest = aligned_dates[-1] if aligned_dates else None
    coverage_aligned = bool(
        stock_latest is not None
        and benchmark_latest is not None
        and stock_latest == benchmark_latest == aligned_latest
    )
    return {
        "status": "ready" if len(aligned_dates) > 60 and coverage_aligned else "partial",
        "aligned_trade_date_count": len(aligned_dates),
        "as_of": _json_date(aligned_latest),
        "stock_latest_date": _json_date(stock_latest),
        "benchmark_latest_date": _json_date(benchmark_latest),
        "horizons": horizons,
        "freshness": {
            "status": "current" if coverage_aligned else "partial",
            "latest_data_date": _json_date(aligned_latest),
            "stock_latest_date": _json_date(stock_latest),
            "benchmark_latest_date": _json_date(benchmark_latest),
        },
    }


def build_relative_strength(
    stock_points: list[dict[str, Any]],
    benchmark_points: list[dict[str, Any]],
    *,
    sector_points: list[dict[str, Any]] | None = None,
    sector_identity: Mapping[str, Any] | None = None,
    sector_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    market_leg = _relative_strength_leg(stock_points, benchmark_points)
    sector_leg = (
        _relative_strength_leg(stock_points, sector_points, (sector_metadata or {}).get("observed_trade_dates"))
        if sector_points
        else {
            "status": "not_available",
            "horizons": {},
            "aligned_trade_date_count": 0,
            "as_of": None,
            "freshness": {"status": "missing"},
        }
    )
    sector = {
        **sector_leg,
        "identity": dict(sector_identity or {}),
        "benchmark": (
            (sector_identity or {}).get("sector_id")
            if sector_identity
            else None
        ),
        "method": (sector_metadata or {}).get("method"),
        "member_count": (sector_metadata or {}).get("member_count"),
        "observed_member_count": (sector_metadata or {}).get(
            "observed_member_count"
        ),
        "source": (sector_metadata or {}).get("source"),
        "coverage": (sector_metadata or {}).get("coverage"),
        "reason": (
            None
            if sector_points
            else (sector_metadata or {}).get(
                "reason",
                "canonical_sector_benchmark_unavailable",
            )
        ),
    }
    return {
        "kind": "tw_technical_relative_strength",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        **market_leg,
        "method": "aligned_trading_date_total_price_return_difference",
        "benchmark": "TAIEX",
        "sector": sector,
        "price_basis": _point_price_basis(stock_points),
        "limitations": [
            "This is price relative strength, not RSI and not total return adjusted for distributions."
        ],
    }


def build_technical_structure_v2(
    *,
    indicators: Mapping[str, Any],
    swings: Mapping[str, Any],
    fibonacci: Mapping[str, Any],
    divergence: Mapping[str, Any],
    breakout: Mapping[str, Any],
    volume_profile: Mapping[str, Any],
    anchored_vwap: Mapping[str, Any],
    relative_strength: Mapping[str, Any],
    parameters: TechnicalAnalysisParameters,
) -> dict[str, Any]:
    timeframes = (
        indicators.get("timeframes")
        if isinstance(indicators.get("timeframes"), Mapping)
        else {}
    )
    daily = (
        timeframes.get("daily")
        if isinstance(timeframes.get("daily"), Mapping)
        else {}
    )
    completed = (
        daily.get("completed")
        if isinstance(daily.get("completed"), Mapping)
        else {}
    )
    close = _number(completed.get("close"))
    rsi_values = completed.get("rsi") if isinstance(completed.get("rsi"), Mapping) else {}
    rsi = next(
        (_number(value) for key, value in rsi_values.items() if str(key).startswith("rsi")),
        None,
    )
    macd_histogram = _number(
        (completed.get("macd") or {}).get("histogram")
        if isinstance(completed.get("macd"), Mapping)
        else None
    )
    pvo_value = _number(
        (completed.get("pvo") or {}).get("pvo")
        if isinstance(completed.get("pvo"), Mapping)
        else None
    )
    atr_values = completed.get("atr") if isinstance(completed.get("atr"), Mapping) else {}
    atr = next(
        (_number(value) for key, value in atr_values.items() if str(key).startswith("atr")),
        None,
    )
    bollinger = (
        completed.get("bollinger")
        if isinstance(completed.get("bollinger"), Mapping)
        else {}
    )
    support_resistance = (
        completed.get("support_resistance")
        if isinstance(completed.get("support_resistance"), Mapping)
        else {}
    )
    support = next(
        (
            _number(value)
            for key, value in support_resistance.items()
            if str(key).startswith("support")
        ),
        None,
    )
    resistance = next(
        (
            _number(value)
            for key, value in support_resistance.items()
            if str(key).startswith("resistance")
        ),
        None,
    )
    fib_levels = [
        item
        for item in fibonacci.get("levels") or []
        if isinstance(item, Mapping) and _number(item.get("price")) is not None
    ]
    nearest_fib = (
        min(
            fib_levels,
            key=lambda item: (
                abs((_number(item.get("price")) or 0) - close),
                float(item.get("ratio") or 0),
            ),
        )
        if close is not None and fib_levels
        else None
    )
    avwap = _number(anchored_vwap.get("value"))
    poc = _number(volume_profile.get("poc"))
    relative_20d = (
        (relative_strength.get("horizons") or {}).get("20d")
        if isinstance(relative_strength.get("horizons"), Mapping)
        else {}
    )
    counter_evidence: list[dict[str, Any]] = []
    if macd_histogram is not None and macd_histogram < 0:
        counter_evidence.append(
            {"type": "momentum", "evidence": "negative_macd_histogram", "value": macd_histogram}
        )
    if rsi is not None and rsi >= parameters.rsi_overheated_at:
        counter_evidence.append(
            {"type": "momentum", "evidence": "rsi_overheated", "value": rsi}
        )
    if breakout.get("state") in {"rejected_attempt", "failed"}:
        counter_evidence.append(
            {
                "type": "breakout",
                "evidence": breakout.get("state"),
                "level": breakout.get("level"),
            }
        )
    for item in divergence.get("divergences") or []:
        if isinstance(item, Mapping) and item.get("direction") == "bearish":
            counter_evidence.append(
                {"type": "divergence", "evidence": item.get("type"), "detail": dict(item)}
            )
    invalidation_levels = [
        {"type": "support", "price": _round(support), "source": "support_resistance"},
        {"type": "anchored_vwap", "price": _round(avwap), "source": "confirmed_swing_anchor"},
        {
            "type": "nearest_fibonacci",
            "price": _round(nearest_fib.get("price")) if nearest_fib else None,
            "source": "confirmed_swing_anchor_pair",
        },
    ]
    invalidation_levels = [item for item in invalidation_levels if item["price"] is not None]
    corporate_action = (
        indicators.get("corporate_action")
        if isinstance(indicators.get("corporate_action"), Mapping)
        else {}
    )
    decision_usable = bool(
        completed
        and indicators.get("status") in {"ready", "partial"}
        and corporate_action.get("coverage_status") == "complete"
        and daily.get("decision_usable") is True
    )
    return {
        "kind": "tw_technical_current_state_v2",
        "market": "TW",
        "symbol": indicators.get("stock_id"),
        "timeframe": "daily",
        "latest_price": close,
        "lineage": dict(indicators.get("lineage") or {}),
        "version": "tw_technical_current_state_v2",
        "algorithm_version": ADVANCED_ALGORITHM_VERSION,
        "mode": "shadow",
        "active_score_impact": False,
        "status": "ready" if decision_usable else "partial",
        "decision_usable": decision_usable,
        "as_of": indicators.get("as_of"),
        "price_basis": indicators.get("price_basis") or PRICE_BASIS,
        "decision_snapshot": daily.get("decision_snapshot"),
        "current_period": daily.get("period") or {},
        "momentum_confirmation": {
            "rsi": _round(rsi),
            "macd_histogram": _round(macd_histogram),
            "pvo": _round(pvo_value),
            "state": (
                "positive"
                if (macd_histogram or 0) > 0 and (pvo_value or 0) > 0
                else "negative"
                if (macd_histogram or 0) < 0 and (pvo_value or 0) < 0
                else "mixed"
            ),
        },
        "volatility_context": {
            "atr": _round(atr),
            "atr_pct": _round(atr / close * 100) if atr is not None and close not in {None, 0} else None,
            "bollinger": dict(bollinger),
        },
        "breakout_context": dict(breakout),
        "swing_context": {
            "confirmed_count": swings.get("confirmed_count"),
            "latest_confirmed": (swings.get("pivots") or [None])[-1],
            "provisional": list(swings.get("provisional") or []),
        },
        "fibonacci_context": {
            "status": fibonacci.get("status"),
            "anchor_ids": fibonacci.get("anchor_ids") or [],
            "nearest_level": dict(nearest_fib) if nearest_fib else None,
        },
        "cost_context": {
            "anchored_vwap": _round(avwap),
            "volume_profile_poc": _round(poc),
            "value_area_low": volume_profile.get("val"),
            "value_area_high": volume_profile.get("vah"),
            "source_granularity": volume_profile.get("source_granularity"),
            "confidence": volume_profile.get("confidence"),
        },
        "relative_strength": {
            "benchmark": relative_strength.get("benchmark"),
            "20d": relative_20d,
            "sector": relative_strength.get("sector"),
        },
        "levels": {
            "support": _round(support),
            "resistance": _round(resistance),
            "nearest_fibonacci": _round(nearest_fib.get("price")) if nearest_fib else None,
            "anchored_vwap": _round(avwap),
            "volume_profile_poc": _round(poc),
        },
        "scenarios": [
            {
                "id": "continuation_confirmation",
                "condition": "Completed close holds above resistance with supportive volume ratio and positive PVO.",
                "current_state": breakout.get("state"),
            },
            {
                "id": "pullback_observation",
                "condition": "Observe support, confirmed-swing AVWAP, and nearby Fibonacci evidence without treating provisional pivots as confirmed.",
                "levels": invalidation_levels,
            },
        ],
        "invalidation": {
            "levels": invalidation_levels,
            "rule": "A completed close below a selected support level with worsening volume/momentum evidence invalidates the corresponding bullish scenario.",
        },
        "counter_evidence": counter_evidence,
        "corporate_action": dict(corporate_action),
        "warnings": list(indicators.get("warnings") or []),
        "limitations": [
            "This v2 structure is shadow evidence and does not change the active Radar or legacy technical score.",
            "Volume Profile and anchored VWAP are daily-bar approximations, not official intraday trade-by-price measures.",
        ],
    }


def _daily_points(
    db: Session,
    stock_id: str,
    *,
    to_date: date | None = None,
    limit: int = MAX_DAILY_BARS,
    requested_at: datetime | None = None,
    allow_early_regular: bool = False,
    from_time: datetime | None = None,
    to_time_override: datetime | None = None,
    price_view: str = "analysis",
    analysis_anchor: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], Any]:
    to_time = (
        datetime.combine(to_date + timedelta(days=1), datetime.min.time(), TAIWAN_TZ)
        if to_date is not None
        else None
    )
    series = TaiwanBarService(db).read_bars(
        instrument_id=stock_id,
        interval="1d",
        from_time=from_time,
        to_time=to_time_override or to_time,
        limit=max(1, min(int(limit), MAX_DAILY_BARS)),
        include_partial=False,
        requested_at=requested_at,
        allow_early_regular=allow_early_regular,
        price_view=price_view, analysis_anchor=analysis_anchor or to_date,
    )
    bars = series.bars
    points = [
        {
            "time": bar.end_at.date(),
            "open": float(bar.open_price),
            "high": float(bar.high_price),
            "low": float(bar.low_price),
            "close": float(bar.close_price),
            "volume": int(bar.volume.value) if bar.volume is not None else None,
            "price_change": None,
            "price_basis": (series.analysis_basis or {}).get("price_basis", PRICE_BASIS),
        }
        for bar in bars
    ]
    latest = bars[-1] if bars else None
    lineage = {
        "dataset_id": "tw.daily.ohlcv",
        "component_count": len(bars),
        "series_fingerprint": series.identity.series_fingerprint,
        "lineage_digest": series.identity.lineage_digest,
        "state_digest": series.identity.state_digest,
        "series_revision": series.identity.series_revision,
        "resolved_health": {
            "status": series.history.history_status.value,
            "selected_provider": latest.lineage.provider if latest else None,
            "requested_coverage_satisfied": (
                series.history.requested_coverage_satisfied
            ),
        },
        "dataset_health": None,
        "latest_component": (
            {
                "provider": latest.lineage.provider,
                "source": latest.lineage.source,
                "event_at": latest.lineage.event_at,
                "fetched_at": latest.lineage.fetched_at,
                "observation_id": latest.lineage.observation_id,
                "raw_receipt_id": latest.lineage.raw_receipt_id,
                "content_hash": latest.lineage.content_hash,
            }
            if latest is not None
            else None
        ),
        "limitations": [*series.limitations, *series.warnings],
    }
    return points, lineage, series


def _benchmark_points(
    db: Session,
    *,
    to_date: date | None = None,
    requested_at: datetime | None = None,
) -> list[dict[str, Any]]:
    to_time = (
        datetime.combine(to_date + timedelta(days=1), datetime.min.time(), TAIWAN_TZ)
        if to_date is not None
        else None
    )
    series = TaiwanBarService(db).read_bars(
        instrument_id="TAIEX",
        requested_at=requested_at,
        interval="1d",
        to_time=to_time,
        limit=MAX_DAILY_BARS,
        include_partial=False,
    )
    return [
        {
            "time": bar.start_at.date(),
            "close": float(bar.close_price),
        }
        for bar in series.bars
    ]


def _series_points(series: Any) -> list[dict[str, Any]]:
    return [
        {
            "time": bar.start_at.date(),
            "open": float(bar.open_price),
            "high": float(bar.high_price),
            "low": float(bar.low_price),
            "close": float(bar.close_price),
            "volume": int(bar.volume.value) if bar.volume is not None else None,
            "price_change": None,
            "price_basis": (series.analysis_basis or {}).get("price_basis", PRICE_BASIS),
        }
        for bar in series.bars
    ]


def _technical_points(series: Any, parameters: TechnicalAnalysisParameters, *, allow_early_regular: bool = False,
                      method_ids: frozenset[str] | None = None, strict_method_selection: bool = True):
    from app.market.tw_technical_service import TaiwanTechnicalService

    result = TaiwanTechnicalService().calculate(series, parameters=parameters, allow_early_regular=allow_early_regular,
                                                method_ids=method_ids, strict_method_selection=strict_method_selection)
    points = []
    for point in result.points:
        normalized = dict(point)
        normalized["time"] = (point_date(normalized.get("time")) if series.requested_interval in {"1d", "1w", "1mo"} else normalized.get("time"))
        points.append(normalized)
    return points, result


def fixed_research_method_ids(parameters: TechnicalAnalysisParameters, interval: str) -> frozenset[str]:
    """Applicable methods in the fixed consumer's existing implicit snapshot."""
    return frozenset(name for name, method in indicator_method_catalog(parameters).items()
                     if method.get("default_read", True) and interval in method.get("applicable_intervals", (interval,)))


def daily_price_map_input_bars(parameters: TechnicalAnalysisParameters) -> int:
    """Bounded daily data used for levels, structures and their confirmations."""
    catalog = indicator_method_catalog(parameters)
    return max(SWING_LOOKBACK, PROFILE_LOOKBACK,
        max(catalog[name]["warmup_bars"] for name in MAP_INDICATOR_METHOD_IDS | {"volume_ma", "pvo"}),
        2 * parameters.support_resistance_period + BREAKOUT_LIFECYCLE_BARS) + 5


def daily_research_seed_bars(parameters: TechnicalAnalysisParameters) -> int:
    """One Wilder calculation horizon across research producers; warmup is method-specific."""
    from app.market.technical_indicator_gateway import DAILY_INDICATOR_INPUT_BARS
    catalog = indicator_method_catalog(parameters)
    required = max(catalog[name]["warmup_bars"] for name in fixed_research_method_ids(parameters, "1d"))
    return max(DAILY_INDICATOR_INPUT_BARS, required, daily_price_map_input_bars(parameters))


def build_tw_stock_price_map_evidence(
    *,
    db: Session,
    stock_id: str,
    corporate_event_history: Mapping[str, Any] | None = None,
    to_date: date | None = None,
    parameters: TechnicalAnalysisParameters | None = None,
    requested_at: datetime | None = None,
) -> dict[str, Any]:
    """Build the bounded daily evidence slice required by Price Map.

    This is intentionally narrower than the complete technical-evidence graph:
    it does not load weekly/monthly bars, current partial observations,
    divergence, or benchmark-relative strength.
    """

    parameters = parameters or get_technical_analysis_parameters()
    methods = {name: method for name, method in indicator_method_catalog(parameters).items()
               if name in MAP_INDICATOR_METHOD_IDS | {"pvo", "volume_ma"}}
    maximum_indicator_warmup = max(
        int(method.get("warmup_bars") or 1)
        for method in methods.values()
    )
    price_map_bar_limit = daily_research_seed_bars(parameters)
    daily, daily_lineage, daily_series = _daily_points(
        db,
        stock_id,
        to_date=to_date,
        limit=price_map_bar_limit,
        requested_at=requested_at,
        allow_early_regular=True,
    )
    if not daily:
        return {
            "kind": "tw_stock_price_map_evidence",
            "version": "tw.stock.price_map.evidence.v1",
            "status": "missing",
            "missing": ["tw.daily.ohlcv"],
            "warnings": [],
            "source_refs": [
                {"type": "resolved_market_data", "name": "tw.daily.ohlcv"}
            ],
        }
    end_date = point_date(daily[-1].get("time"))
    corporate_event_history = {**(corporate_event_history or {}), "analysis_basis": daily_series.analysis_basis}
    canonical_daily, daily_technical = _technical_points(daily_series, parameters, allow_early_regular=True,
                                                        method_ids=frozenset(methods))
    daily_snapshot = _snapshot_for_timeframe(
        daily,
        timeframe="daily",
        parameters=parameters,
        method_catalog=methods,
        latest_observation_date=end_date,
        calculated_points=canonical_daily,
        allow_internal_calculation=False,
    )
    daily_corporate_actions = _corporate_contract_for_points(
        {**(corporate_event_history or {}), "analysis_basis": daily_series.analysis_basis},
        daily,
        lookback_bars=maximum_indicator_warmup,
    )
    daily_snapshot["corporate_action"] = _corporate_summary(
        daily_corporate_actions
    )
    daily_snapshot["research_usable"] = _map_indicator_research_usable(daily_technical, daily_snapshot, daily_corporate_actions)
    daily_snapshot["decision_usable"] = daily_snapshot["research_usable"] and daily_technical.decision_usable
    daily_snapshot["input_quality"] = daily_technical.input_quality
    daily_snapshot["warmup"] = daily_technical.warmup

    swing_daily = daily[-SWING_LOOKBACK:]
    swing_corporate_actions = _corporate_contract_for_points(
        corporate_event_history,
        swing_daily,
    )
    breakout_corporate_actions = _corporate_contract_for_points(
        corporate_event_history,
        daily,
        lookback_bars=(
            2 * parameters.support_resistance_period + BREAKOUT_LIFECYCLE_BARS
        ),
    )
    from app.market.tw_technical_service import TaiwanTechnicalService

    advanced = TaiwanTechnicalService().calculate_price_map_capabilities(
        points=daily,
        canonical_points=canonical_daily,
        parameters=parameters,
        affected_swing_dates=tuple(swing_corporate_actions["suppression_dates"]),
        breakout_corporate_action_contract=dict(breakout_corporate_actions),
    )
    profile_corporate_actions = _corporate_contract_for_points(
        corporate_event_history,
        daily,
        lookback_bars=PROFILE_LOOKBACK,
    )
    anchored_vwap = advanced["anchored_vwap"]
    anchored_vwap_corporate_actions = build_corporate_action_contract(
        corporate_event_history,
        analysis_start=point_date(anchored_vwap.get("anchor_time")),
        analysis_end=end_date,
    )
    capability_contracts = {
        "swings": swing_corporate_actions,
        "fibonacci": swing_corporate_actions,
        "breakout": breakout_corporate_actions,
        "volume_profile": profile_corporate_actions,
        "anchored_vwap": anchored_vwap_corporate_actions,
    }
    indicator_source_refs = [
        {"type": "resolved_market_data", "name": "tw.daily.ohlcv"},
        {"type": "derived", "name": "app.market.technical_evidence"},
        {
            "type": "external_or_cache",
            "name": "taiwan_corporate_event_history",
        },
    ]
    for capability_name, contract in capability_contracts.items():
        _apply_capability_corporate_contract(
            advanced[capability_name],
            contract=contract,
            source_refs=indicator_source_refs,
        )
    _qualify_map_capabilities(advanced, capability_contracts, daily_series, daily_technical, allow_early_regular=True)

    warnings = list(
        dict.fromkeys(
            warning
            for contract in [daily_corporate_actions, *capability_contracts.values()]
            for warning in contract.get("warnings") or []
        )
    )
    missing = [
        capability_name
        for capability_name in capability_contracts
        if advanced[capability_name].get("status") in {"missing", "unavailable"}
    ]
    status = (
        "partial"
        if missing
        or any(advanced[name].get("input_qualified") is not True for name in capability_contracts)
        or any(
            contract.get("coverage_status") != "complete"
            for contract in [daily_corporate_actions, *capability_contracts.values()]
        )
        else "ready"
    )
    indicators = {
        "kind": "tw_technical_indicator_snapshot",
        "schema_version": INDICATOR_ALGORITHM_VERSION,
        "algorithm_version": INDICATOR_ALGORITHM_VERSION,
        "bar_series_fingerprint": daily_technical.bar_series_fingerprint,
        "bar_series_revision": daily_technical.bar_series_revision,
        "technical_revision": daily_technical.technical_revision,
        "calculation_role": "backend_authoritative",
        "parameter_contract": _indicator_parameter_contract(parameters),
        "status": (
            "ready"
            if daily_snapshot["decision_usable"]
            else "partial"
        ),
        "stock_id": stock_id,
        "as_of": _json_date(end_date),
        "price_basis": daily_corporate_actions.get("price_basis", PRICE_BASIS),
        "timeframes": {"daily": daily_snapshot},
        "decision_usable": daily_snapshot["decision_usable"],
        "research_usable": daily_snapshot["research_usable"],
        "input_quality": daily_technical.input_quality,
        "corporate_action": daily_corporate_actions,
        "corporate_action_coverage_by_timeframe": {
            "daily": _corporate_summary(daily_corporate_actions)
        },
        "missing": [],
        "warnings": list(daily_corporate_actions.get("warnings") or []),
        "source_refs": indicator_source_refs,
        "lineage": daily_lineage,
        "freshness": {
            "status": "current",
            "latest_data_date": _json_date(end_date),
            "finalized_daily_date": _json_date(end_date),
            "period_semantics": "daily completed snapshot",
        },
    }
    return {
        "kind": "tw_stock_price_map_evidence",
        "version": "tw.stock.price_map.evidence.v1",
        "status": status,
        "as_of": _json_date(end_date),
        "price_basis": daily_corporate_actions.get("price_basis", PRICE_BASIS),
        "indicators": indicators,
        **{
            capability_name: advanced[capability_name]
            for capability_name in capability_contracts
        },
        "missing": missing,
        "warnings": warnings,
        "source_refs": indicator_source_refs,
    }


def period_research_input_requirement(parameters: TechnicalAnalysisParameters) -> dict[str, int]:
    """One completed-period calculation window for research score and structure."""
    catalog = indicator_method_catalog(parameters)
    required = max(catalog[name]["warmup_bars"] for name in fixed_research_method_ids(parameters, "1w"))
    return {"required_bars": required, "read_limit": required + 5}


def build_tw_stock_period_price_map_evidence(
    *, db: Session, stock_id: str, timeframe: str,
    corporate_event_history: Mapping[str, Any] | None = None,
    to_date: date | None = None,
    parameters: TechnicalAnalysisParameters | None = None,
    requested_at: datetime | None = None,
) -> dict[str, Any]:
    """Completed weekly/monthly structure, calculated by the canonical owners."""
    if timeframe not in {"weekly", "monthly"}:
        raise ValueError("Period Price Map requires weekly or monthly")
    parameters = parameters or get_technical_analysis_parameters()
    methods = {name: method for name, method in indicator_method_catalog(parameters).items()
               if name in MAP_INDICATOR_METHOD_IDS}
    requirement = period_research_input_requirement(parameters)
    series = TaiwanBarService(db).read_bars(
        instrument_id=stock_id, interval={"weekly": "1w", "monthly": "1mo"}[timeframe],
        to_time=datetime.combine(to_date, datetime.max.time(), TAIWAN_TZ) if to_date else None,
        limit=requirement["read_limit"], include_partial=False, requested_at=requested_at,
        price_view="analysis", analysis_anchor=to_date,
    )
    points = _series_points(series)
    calculated, technical = _technical_points(series, parameters, method_ids=MAP_INDICATOR_METHOD_IDS)
    last_component_date = series.bars[-1].end_at.astimezone(TAIWAN_TZ).date() if series.bars else None
    snapshot = _snapshot_for_timeframe(points, timeframe=timeframe, parameters=parameters,
        method_catalog=methods, latest_observation_date=last_component_date,
        calculated_points=calculated, allow_internal_calculation=False)
    completed_count = snapshot["completed_bars"]
    completed_bars = series.bars[:completed_count][-max(method["warmup_bars"] for method in methods.values()):]
    corporate = build_corporate_action_contract({**(corporate_event_history or {}), "analysis_basis": series.analysis_basis},
        analysis_start=completed_bars[0].start_at.date() if completed_bars else None,
        analysis_end=completed_bars[-1].end_at.date() if completed_bars else None)
    geometry_usable = _map_indicator_research_usable(technical, snapshot, corporate)
    usable = bool(technical.decision_usable and geometry_usable)
    snapshot.update(decision_usable=usable, research_usable=geometry_usable, input_quality=technical.input_quality,
                    corporate_action=_corporate_summary(corporate))
    indicators = {
        "kind": "tw_technical_indicator_snapshot", "status": "ready" if usable else "partial",
        "decision_usable": usable, "research_usable": geometry_usable,
        "timeframes": {timeframe: snapshot}, "corporate_action": corporate,
        "bar_series_revision": technical.bar_series_revision, "technical_revision": technical.technical_revision,
        "bar_series_fingerprint": technical.bar_series_fingerprint, "parameter_contract": _indicator_parameter_contract(parameters),
        "input_quality": technical.input_quality,
    }
    return {"kind": "tw_stock_price_map_evidence", "version": "tw.stock.price_map.evidence.v2",
        "status": "ready" if usable else "partial", "price_basis": corporate.get("price_basis", PRICE_BASIS),
        "indicators": indicators, "as_of": last_component_date, "period": snapshot["period"],
        "missing": [] if usable else ["completed_period_input_not_usable"],
        "warnings": list(corporate.get("warnings") or []),
        "method_applicability": {"volume_profile": "not_included_daily_ohlcv_method",
                                 "anchored_vwap": "not_included_daily_ohlcv_method"},
        "source_refs": [{"type": "resolved_market_data", "name": "tw.daily.ohlcv"},
                        {"type": "derived", "name": "TaiwanBarService", "interval": series.requested_interval}],
    }


def _attach_technical_read(indicators, *, scope, instrument_id, cutoff, cursor_state,
                           technical_by_interval, corporate_contracts, current_partials, max_response_bytes):
    from app.market.technical_read_contract import (
        PROJECTION_VERSION, TechnicalReadError, iter_detail_records, digest, json_bytes, page_records,
    )
    from app.market.tw_workspace_research import project_technical_snapshot

    revision = digest({"scope": scope.model_dump(mode="json", exclude={"cursor", "view", "sections", "page_size", "expected_read_revision", "intervals", "indicators"}),
                       "technical": {key: value.technical_revision for key, value in technical_by_interval.items()},
                       "quality": {key: value.input_quality for key, value in technical_by_interval.items()},
                       "corporate": corporate_contracts,
                       "current_partial": current_partials,
                       "methods": indicators["methods"],
                       "parameters": indicators["parameter_contract"]})
    expected = cursor_state.get("revision") if cursor_state else scope.expected_read_revision
    if expected and expected != revision:
        raise TechnicalReadError("TECHNICAL_VERSION_CONFLICT", expected_revision=expected,
                                 current_revision=revision)
    indicators["read_scope"] = {
        "version": PROJECTION_VERSION, "requested": scope.model_dump(mode="json", exclude={"cursor"}),
        "effective_intervals": list(technical_by_interval), "effective_methods": list(indicators["methods"]),
        "dependency_intervals": [interval for interval in technical_by_interval if interval not in scope.intervals],
        "receipt_cutoff": cutoff.isoformat(), "revision": revision,
        "calculation_ranges": {key: {"calculation_bar_count": value.calculation_bar_count,
            "decision_bar_count": value.decision_bar_count,
            "from": value.points[0].get("time") if value.points else None,
            "to": value.points[-1].get("time") if value.points else None,
            "bar_series_revision": value.bar_series_revision, "technical_revision": value.technical_revision,
            "parameter_revision": value.parameter_contract["parameter_revision"]}
            for key, value in technical_by_interval.items()},
        "recomputation": "matching_request_local_reuse_only; each new page revalidates the fixed full calculation",
    }
    detail_parameters = scope.model_dump(mode="json", exclude={"cursor", "indicators"}, exclude_none=True)
    actual_methods = next(iter(technical_by_interval.values())).parameter_contract.get("method_ids")
    if actual_methods and scope.indicators is not None:
        detail_parameters["indicators"] = actual_methods
    indicators["detail_read"] = {"capability": "technical.indicators", "parameters": {
        **detail_parameters, "intervals": list(technical_by_interval), "view": "detail",
        "expected_read_revision": revision,
    }, "expected_read_revision": revision}
    if scope.view == "snapshot":
        return
    if scope.view == "series":
        records = [{"interval": interval, "point": point, "state": "completed"}
                   for interval in scope.intervals
                   for point in technical_by_interval[interval].points[:technical_by_interval[interval].decision_bar_count]]
    else:
        def records():
            if "methods" in scope.sections:
                yield from iter_detail_records(indicators["methods"], path="/methods")
            for interval in scope.intervals:
                technical = technical_by_interval[interval]
                name = {"1d": "daily", "1w": "weekly", "1mo": "monthly"}.get(interval, interval)
                for section in scope.sections:
                    if section == "methods":
                        continue
                    value = (technical.input_quality if section == "input_quality" else
                             technical.limitations if section == "limitations" else
                             indicators.get("lineage") if section == "lineage" else corporate_contracts[name])
                    yield from iter_detail_records(value, path=f"/timeframes/{name}/{section}")
    shell_bytes = len(json_bytes(project_technical_snapshot(indicators)))
    # A page shares the v4 budget with identity, quality and final framing.
    # page_size is a maximum; reserve space instead of failing an otherwise
    # useful bounded read because the first candidate page used every byte.
    page_budget = max(1, min(max_response_bytes // 3, max_response_bytes - shell_bytes - 8192))
    indicators["read_page"] = page_records(records, scope=scope, instrument_id=instrument_id, cutoff=cutoff,
                                          revision=revision, state=cursor_state, max_bytes=page_budget)


@exchange_calendar_read_scope()
@taiwan_bar_read_scope()
def build_tw_stock_technical_evidence(
    *,
    db: Session,
    stock_id: str,
    corporate_event_history: Mapping[str, Any] | None = None,
    current_quote: Mapping[str, Any] | None = None,
    intraday_points: list[Mapping[str, Any]] | None = None,
    market_calendar_status: Mapping[str, Any] | None = None,
    to_date: date | None = None,
    requested_capabilities: set[str] | None = None,
    technical_scope: dict[str, Any] | None = None,
    max_response_bytes: int = 65536,
    legacy_full: bool = False,
    knowledge_cutoff: datetime | None = None,
    research_seed_windows: bool = False,
) -> dict[str, Any]:
    from app.market.technical_read_contract import resolve_scope
    from app.market.tw_technical_service import TaiwanTechnicalService

    raw_scope = dict(technical_scope or {})
    if not raw_scope and requested_capabilities is not None and not requested_capabilities & {"technical.indicators", "technical.structure"}:
        raw_scope["intervals"] = ["1d"]
    scope, requested_at, cursor_state = resolve_scope(
        raw_scope, instrument_id=stock_id, now=knowledge_cutoff or datetime.now(TAIWAN_TZ),
    )
    if to_date is not None:
        from app.market.technical_read_contract import TechnicalReadError
        dated_end = datetime.combine(to_date + timedelta(days=1), datetime.min.time(), TAIWAN_TZ)
        if cursor_state and (scope.calculation_to != dated_end or scope.analysis_anchor != to_date):
            raise TechnicalReadError("TECHNICAL_CURSOR_INVALID")
        if scope.calculation_to not in (None, dated_end) or scope.analysis_anchor not in (None, to_date):
            raise TechnicalReadError("TECHNICAL_RANGE_INVALID")
        scope = scope.model_copy(update={"calculation_to": dated_end, "analysis_anchor": to_date})
    include_relative = requested_capabilities is None or bool(
        requested_capabilities & {"technical.structure", "technical.relative_strength"}
    )
    with technical_read_phase(db, "parameters"):
        parameters = get_technical_analysis_parameters()
    catalog = indicator_method_catalog(parameters)
    # Preserve the published implicit method set when adding opt-in methods.
    # Explicit selection, chart reads and the catalog still expose all methods.
    method_ids = (frozenset(scope.indicators) if scope.indicators is not None else
                  frozenset(key for key, value in catalog.items() if value.get("default_read", True)))
    # Structure/advanced callers keep their existing required canonical math.
    advanced_requested = requested_capabilities is None or any(
        item.startswith("technical.") and item != "technical.indicators" for item in requested_capabilities
    )
    if requested_capabilities is None or "technical.structure" in requested_capabilities:
        method_ids = method_ids | frozenset(key for key, value in catalog.items() if value.get("default_read", True))
    elif "technical.indicators" not in requested_capabilities:
        dependencies = set()
        if "technical.divergence" in requested_capabilities:
            dependencies.add("rsi")
        if "technical.breakout" in requested_capabilities:
            dependencies.update(("support_resistance", "volume_ma", "pvo"))
        method_ids = frozenset(dependencies)
    methods = {key: value for key, value in catalog.items() if method_ids is None or key in method_ids}
    intervals = tuple(dict.fromkeys((*scope.intervals, *(("1d",) if advanced_requested else ()))))
    to_time = scope.calculation_to or (
        datetime.combine(to_date + timedelta(days=1), datetime.min.time(), TAIWAN_TZ)
        if to_date is not None else None
    )
    bar_service = TaiwanBarService(db)
    technical_service = TaiwanTechnicalService()
    series_by_interval = {}
    calculated_by_interval = {}
    technical_by_interval = {}
    points_by_interval = {}
    selected_daily_lineage = None
    presentation_date = taiwan_presentation_session(requested_at)["trade_date"]
    # Use one adjustment anchor for the completed seed and today's overlay.
    # A caller-pinned historical anchor continues to exclude later observations.
    daily_anchor = scope.analysis_anchor
    if (daily_anchor is None and scope.include_partial and set(intervals) & {"1d", "1w", "1mo"}
            and scope.price_view == "analysis" and to_date is None and to_time is None):
        daily_anchor = presentation_date
    from time import monotonic
    import sqlite3
    from sqlalchemy.exc import DBAPIError

    read_deadline = getattr(db, "info", {}).get("read_node_deadline")
    can_return_subset = (isinstance(read_deadline, (int, float)) and not advanced_requested
                         and scope.view == "snapshot" and not scope.expected_read_revision)
    interrupted = {}
    calculation_limits = {}

    def deadline_failure(exc):
        if not can_return_subset or monotonic() < read_deadline:
            return None
        if isinstance(exc, TimeoutError):
            return {}
        driver = exc.orig
        code = getattr(driver, "sqlite_errorcode", None)
        if code in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY_TIMEOUT):
            return {"sqlite_errorcode": code, "sqlite_errorname": driver.sqlite_errorname}
        return None

    def calculate_interval(interval):
        nonlocal selected_daily_lineage
        phase = {"1d": "daily_bars", "1w": "weekly_bars", "1mo": "monthly_bars"}.get(interval, "intraday_bars")
        calculation_limit = scope.calculation_limit
        if research_seed_windows and interval == "1d":
            calculation_limit = daily_research_seed_bars(parameters)
        elif research_seed_windows and interval in {"1w", "1mo"}:
            calculation_limit = period_research_input_requirement(parameters)["read_limit"]
        calculation_limits[interval] = calculation_limit
        with technical_read_phase(db, phase, interval=interval):
            if interval == "1d":
                _, selected_daily_lineage, series = _daily_points(
                    db, stock_id, to_date=to_date, limit=calculation_limit,
                    from_time=scope.calculation_from, to_time_override=to_time,
                    requested_at=requested_at, price_view=scope.price_view,
                    analysis_anchor=daily_anchor,
                )
            else:
                anchor = (series_by_interval["1d"].bars[-1].end_at.astimezone(TAIWAN_TZ).date()
                          if "1d" in series_by_interval and series_by_interval["1d"].bars else to_date)
                series = bar_service.read_bars(
                    instrument_id=stock_id, interval=interval,
                    from_time=scope.calculation_from, to_time=to_time,
                    limit=calculation_limit,
                    include_partial=scope.include_partial,
                    requested_at=requested_at, price_view=scope.price_view, analysis_anchor=daily_anchor or anchor,
                )
        series_by_interval[interval] = series
        points_by_interval[interval] = _series_points(series)
        with technical_read_phase(db, "indicators", interval=interval):
            calculated, technical = _technical_points(series, parameters, method_ids=method_ids,
                                                      strict_method_selection=scope.indicators is not None)
        calculated_by_interval[interval] = calculated
        technical_by_interval[interval] = technical

    for interval in intervals:
        try:
            if can_return_subset and monotonic() >= read_deadline:
                raise TimeoutError("Technical interval deadline reached")
            calculate_interval(interval)
        except (DBAPIError, TimeoutError) as exc:
            failure = deadline_failure(exc)
            if failure is None or not technical_by_interval:
                raise
            interrupted = {"completed_intervals": list(technical_by_interval),
                           "pending_intervals": [name for name in intervals if name not in technical_by_interval],
                           **failure}
            intervals = tuple(technical_by_interval)
            break
    primary_interval = "1d" if "1d" in intervals else intervals[0]
    primary_is_daily_based = primary_interval in {"1d", "1w", "1mo"}
    source_capability = "daily.ohlcv" if primary_is_daily_based else "intraday.bars"
    daily_series = series_by_interval[primary_interval]
    daily = points_by_interval[primary_interval]
    daily_technical = technical_by_interval[primary_interval]
    canonical_daily = calculated_by_interval[primary_interval]
    if not daily and technical_scope is None:
        return {"kind": "tw_stock_technical_evidence", "version": "tw.stock.technical.evidence.v1",
                "status": "missing", "missing": ["tw.daily.ohlcv"], "warnings": [],
                "source_refs": [{"type": "resolved_market_data", "name": "tw.daily.ohlcv"}]}
    end_date = daily_series.bars[-1].end_at.astimezone(TAIWAN_TZ).date() if daily_series.bars else None
    daily_lineage = {
        "dataset_id": "tw.daily.ohlcv" if primary_is_daily_based else "tw.intraday.1m", "component_count": len(daily_series.bars),
        "series_fingerprint": daily_series.identity.series_fingerprint,
        "lineage_digest": daily_series.identity.lineage_digest,
        "state_digest": daily_series.identity.state_digest,
        "series_revision": daily_series.identity.series_revision,
        "limitations": [*daily_series.limitations, *daily_series.warnings],
    }
    if selected_daily_lineage is not None:
        daily_lineage = selected_daily_lineage
    current_partial_daily = current_partial_calculated = None
    from app.market.taiwan_rules import TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE, TAIWAN_DAILY_REGULAR_SCOPE, expected_daily_research_date
    analysis_anchor = daily_anchor or expected_daily_research_date(now=requested_at)
    read_current = (not interrupted and scope.include_partial and "1d" in intervals and to_date is None
        and scope.calculation_to is None and end_date != presentation_date
        and (scope.price_view != "analysis" or presentation_date <= analysis_anchor)
        and daily_series.market_phase not in {"preopen_pending", "preopen"})
    try:
        if read_current and can_return_subset and monotonic() >= read_deadline:
            raise TimeoutError("Daily partial observation deadline reached")
        with technical_read_phase(db, "current_bars", active=read_current):
            if read_current:
                session_start = datetime.combine(presentation_date, datetime.min.time(), TAIWAN_TZ)
                current_series = bar_service.read_bars(
                    instrument_id=stock_id, interval="1d", limit=1,
                    from_time=max(session_start, scope.calculation_from) if scope.calculation_from else session_start,
                    include_partial=True, requested_at=requested_at,
                    price_view=scope.price_view, analysis_anchor=daily_anchor,
                )
                observation = TaiwanTechnicalService().daily_overlay_observation(
                    daily_series, current_series, session_date=presentation_date, parameters=parameters, method_ids=method_ids,
                )
                if observation is not None:
                    current_partial_daily = _series_points(current_series)[-1]
                    overlay = current_series.bars[-1]
                    current_partial_daily.update(event_time=overlay.lineage.event_at, source=overlay.lineage.source,
                                                 volume_semantics="observed_components_only")
                    if overlay.finalization.value == "final":
                        current_partial_daily.update(bar_status="provisional_close", session_close_finalization="final",
                                                     official_daily_confirmed=False)
                    if overlay.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE and current_series.bar_states[-1].research_eligible:
                        current_partial_daily.update(release_status=TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE,
                            trading_scope=TAIWAN_DAILY_REGULAR_SCOPE, raw_receipt_id=overlay.lineage.raw_receipt_id,
                            volume_semantics="REGULAR_VOLUME_EXCLUDES_ODD_LOT_AND_AFTER_HOURS")
                    if current_series.bar_states[-1].gap_reason:
                        for key in ("open", "high", "low"):
                            current_partial_daily[key] = None
                    current_partial_calculated = {
                        **observation.point, "time": observation.bar_time.date(),
                        "volume_based_observation_usable": observation.volume_based_observation_usable,
                        "indicator_applicability": dict(observation.indicator_applicability),
                        "observation_revision": observation.observation_revision,
                        "limitations": list(observation.limitations),
                    }
    except (DBAPIError, TimeoutError) as exc:
        failure = deadline_failure(exc)
        if failure is None:
            raise
        current_partial_daily = current_partial_calculated = None
        interrupted = {"completed_intervals": list(technical_by_interval), "pending_intervals": [],
                       "pending_observations": ["daily.current_partial"], **failure}
    corporate_event_history = {**(corporate_event_history or {}), "analysis_basis": daily_series.analysis_basis}
    timeframes = {}
    timeframe_corporate_actions = {}
    maximum_indicator_warmup = max((int(method.get("warmup_bars") or 1) for method in methods.values()), default=1)
    with technical_read_phase(db, "indicators"):
        for interval in intervals:
            name = {"1d": "daily", "1w": "weekly", "1mo": "monthly"}.get(interval, interval)
            series = series_by_interval[interval]
            technical = technical_by_interval[interval]
            points = points_by_interval[interval]
            snapshot = _snapshot_for_timeframe(
                points, timeframe=name if interval in {"1d", "1w", "1mo"} else "daily",
                parameters=parameters, method_catalog=methods,
                latest_observation_date=series.bars[-1].end_at.astimezone(TAIWAN_TZ).date() if series.bars else None,
                current_partial_point=current_partial_daily if interval == "1d" else None,
                forming_component=bool(interval in {"1w", "1mo"} and series.bars
                                       and series.bars[-1].finalization.value == "provisional"),
                calculated_points=calculated_by_interval[interval],
                current_partial_calculated=current_partial_calculated if interval == "1d" else None,
                allow_internal_calculation=False,
            )
            if interval in {"1w", "1mo"} and snapshot["current_partial"] and series.bars:
                observation = series.bars[-1]
                snapshot["current_partial"].update(
                    event_time=_json_date(observation.lineage.event_at),
                    received_at=_json_date(observation.lineage.received_at),
                    source=observation.lineage.source,
                    component_digest=observation.lineage.content_hash,
                    decision_usable=False,
                )
            if interval not in {"1d", "1w", "1mo"}:
                # Intraday finalization comes from the existing Technical owner,
                # never from the daily/weekly presentation classifier.
                completed = calculated_by_interval[interval][-1] if calculated_by_interval[interval] else None
                observation = technical.current_partial if scope.include_partial else None
                partial = ({**observation.point, "bar_status": "current_partial",
                            "observation_revision": observation.observation_revision,
                            "indicator_applicability": dict(observation.indicator_applicability),
                            "limitations": list(observation.limitations),
                            "source_capability": "intraday.bars"} if observation else None)
                snapshot = {
                    "timeframe": name,
                    "period": {"status": "current_partial" if partial else "completed" if completed else "missing",
                               "latest_period_start": observation.bar_time.isoformat() if observation else
                                   completed.get("time") if completed else None},
                    "completed": {**completed, "bar_status": "completed", "source_capability": "intraday.bars"} if completed else None,
                    "current_partial": partial, "decision_snapshot": "completed",
                    "available_bars": technical.calculation_bar_count,
                    "completed_bars": technical.decision_bar_count,
                }
            contract = _corporate_contract_for_points(
                {**corporate_event_history, "analysis_basis": series.analysis_basis}, points,
                lookback_bars=maximum_indicator_warmup,
            )
            timeframe_corporate_actions[name] = contract
            # The Technical owner declares method dependencies. A volume-only
            # selection keeps corporate evidence visible without requiring an
            # unrelated price adjustment; strategy/Price Map gates stay separate.
            price_basis_required = technical.availability is None or any(
                method.requires_price_basis for method in technical.availability.methods.values())
            snapshot.update(interval=interval, timeframe=name, input_quality=technical.input_quality,
                            warmup=technical.warmup, corporate_action=_corporate_summary(contract),
                            research_usable=bool(snapshot.get("completed") and technical.input_quality.get("research_usable")),
                            decision_usable=bool((not price_basis_required or contract.get("coverage_status") == "complete")
                                                 and snapshot.get("completed") and technical.decision_usable))
            if not scope.include_partial:
                snapshot["current_partial"] = None
            if interval not in {"1d", "1w", "1mo"}:
                point = snapshot.get("current_partial") or snapshot.get("completed") or {}
                stamp = point.get("time")
                observed = point_date(stamp)
                coverage = series.current_session_coverage
                historical = scope.calculation_to is not None and scope.calculation_to <= datetime.combine(
                    presentation_date, datetime.min.time(), TAIWAN_TZ)
                expected = (taiwan_presentation_session(scope.calculation_to - timedelta(microseconds=1))["trade_date"]
                            if historical else presentation_date)
                same_session = observed is not None and observed == expected
                coverage_known = coverage is not None and coverage.trade_date == expected
                repair = not historical and (not same_session or not coverage_known or coverage.repair_recommended)
                tail_missing = bool(coverage and coverage.missing_ranges
                                    and coverage.missing_ranges[-1].end_at >= coverage.expected_to)
                point_at = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
                later_incomplete = bool(same_session and isinstance(point_at, datetime)
                    and any(item.bucket_start > point_at and item.bucket_end <= requested_at
                            and item.bucket_start.astimezone(TAIWAN_TZ).date() == expected
                            and (getattr(item, "missing_evidence_count", 0) or item.status.value == "missing_evidence")
                            for item in series.bucket_coverage))
                current = same_session and not historical and coverage_known and not tail_missing and not later_incomplete
                snapshot["freshness"] = {
                    "status": "missing" if observed is None else "historical" if historical else
                              "stale" if not same_session else "current" if current else "partial",
                    "is_current": current, "latest_data_date": _json_date(stamp) if not isinstance(stamp, datetime) else stamp.isoformat(),
                    "expected_session_date": expected.isoformat(), "observed_session_date": _json_date(observed),
                    "refresh_recommended": repair or (not historical and later_incomplete),
                }
                if not current:
                    snapshot["decision_usable"] = False
            timeframes[name] = snapshot
        if current_partial_daily is not None and timeframes.get("daily", {}).get("current_partial") is not None:
            partial_contract = _corporate_contract_for_points(
                corporate_event_history, [*daily, current_partial_daily], lookback_bars=maximum_indicator_warmup,
            )
            partial_snapshot = timeframes["daily"]["current_partial"]
            partial_snapshot["corporate_action"] = _corporate_summary(partial_contract)
            partial_snapshot["warnings"] = list(dict.fromkeys([
                *(partial_snapshot.get("warnings") or []), *partial_contract.get("warnings", []),
            ]))
        swing_daily = daily[-SWING_LOOKBACK:]
        swing_corporate_actions = _corporate_contract_for_points(corporate_event_history, swing_daily)
        breakout_corporate_actions = _corporate_contract_for_points(
            corporate_event_history, daily, lookback_bars=2 * parameters.support_resistance_period + BREAKOUT_LIFECYCLE_BARS,
        )
    with technical_read_phase(db, "benchmark", active=include_relative):
        benchmark_points = _benchmark_points(db, to_date=to_date, requested_at=requested_at) if include_relative else []
    with technical_read_phase(db, "sector", active=include_relative):
        sector_benchmark = build_tw_sector_benchmark(
            db,
            stock_id=stock_id,
            requested_at=requested_at,
            comparison_horizons=(_RELATIVE_STRENGTH_HORIZONS
                                 if all(_number(point.get("close")) is not None for point in daily) else None),
            trade_dates=[
                parsed
                for point in daily
                if (parsed := point_date(point.get("time"))) is not None
            ],
        ) if include_relative else None
    with technical_read_phase(db, "advanced"):
        advanced = technical_service.calculate_advanced(
            points=daily,
            canonical_points=canonical_daily,
            benchmark_points=benchmark_points,
            sector_benchmark=sector_benchmark,
            requested_capabilities=requested_capabilities,
            parameters=parameters,
            affected_swing_dates=tuple(swing_corporate_actions["suppression_dates"]),
            breakout_corporate_action_contract=dict(breakout_corporate_actions),
        )
    with technical_read_phase(db, "assemble"):
        swings = advanced["swings"]
        fibonacci = advanced["fibonacci"]
        divergence = advanced["divergence"]
        breakout = advanced["breakout"]
        volume_profile = advanced["volume_profile"]
        anchored_vwap = advanced["anchored_vwap"]
        relative_strength = advanced["relative_strength"]
        profile_corporate_actions = _corporate_contract_for_points(
            corporate_event_history,
            daily,
            lookback_bars=PROFILE_LOOKBACK,
        )
        relative_strength_corporate_actions = _corporate_contract_for_points(
            corporate_event_history,
            daily,
            lookback_bars=61,
        )
        anchor_start = point_date(anchored_vwap.get("anchor_time"))
        anchored_vwap_corporate_actions = build_corporate_action_contract(
            corporate_event_history,
            analysis_start=anchor_start,
            analysis_end=end_date,
        )
        indicator_source_refs = [
            {"type": "resolved_market_data", "name": daily_lineage["dataset_id"]},
            {"type": "derived", "name": "app.market.technical_evidence"},
            {"type": "external_or_cache", "name": "taiwan_corporate_event_history"},
        ]
        technical_source_refs = [
            *indicator_source_refs,
            {"type": "table", "name": "market_index_daily_stat"},
        ]
        capability_contracts = {
            "swings": swing_corporate_actions,
            "fibonacci": swing_corporate_actions,
            "divergence": swing_corporate_actions,
            "breakout": breakout_corporate_actions,
            "volume_profile": profile_corporate_actions,
            "anchored_vwap": anchored_vwap_corporate_actions,
            "relative_strength": relative_strength_corporate_actions,
        }
        advanced_payloads = {
            "swings": swings,
            "fibonacci": fibonacci,
            "divergence": divergence,
            "breakout": breakout,
            "volume_profile": volume_profile,
            "anchored_vwap": anchored_vwap,
            "relative_strength": relative_strength,
        }
        if requested_capabilities is not None and "technical.structure" not in requested_capabilities:
            advanced_payloads = {key: value for key, value in advanced_payloads.items() if value}
            capability_contracts = {key: value for key, value in capability_contracts.items() if key in advanced_payloads}
        for capability_name, payload in advanced_payloads.items():
            _apply_capability_corporate_contract(
                payload,
                contract=capability_contracts[capability_name],
                source_refs=technical_source_refs,
            )
        _qualify_map_capabilities(advanced_payloads, capability_contracts, daily_series, daily_technical)

        indicator_warnings = list(
            dict.fromkeys(
                warning
                for contract in timeframe_corporate_actions.values()
                for warning in contract.get("warnings") or []
            )
        )
        warnings = list(
            dict.fromkeys(
                warning
                for contract in [
                    *timeframe_corporate_actions.values(),
                    *capability_contracts.values(),
                ]
                for warning in contract.get("warnings") or []
            )
        )
        daily_corporate_actions = timeframe_corporate_actions.get("daily") or next(iter(timeframe_corporate_actions.values()))
        status = (
            "partial"
            if any(
                contract.get("coverage_status") != "complete"
                for contract in capability_contracts.values()
            )
            or (include_relative and relative_strength.get("status") != "ready")
            else "ready"
        )
        indicators = {
            "kind": "tw_technical_indicator_snapshot",
            "schema_version": INDICATOR_ALGORITHM_VERSION,
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "bar_series_fingerprint": daily_technical.bar_series_fingerprint,
            "bar_series_revision": daily_technical.bar_series_revision,
            "technical_revision": daily_technical.technical_revision,
            "calculation_role": "backend_authoritative",
            "parameter_contract": _indicator_parameter_contract(parameters, method_ids),
            "status": "ready" if all(tf["decision_usable"] for tf in timeframes.values()) else "partial",
            "decision_usable": next(iter(timeframes.values()))["decision_usable"],
            "coverage_status": "complete" if next(iter(timeframes.values()))["decision_usable"] else "partial",
            "input_quality": daily_technical.input_quality,
            "stock_id": stock_id,
            "as_of": _json_date(end_date) if primary_is_daily_based else (
                daily_series.bars[-1].start_at.isoformat() if daily_series.bars else None),
            "price_basis": daily_corporate_actions.get("price_basis", PRICE_BASIS),
            "currency": "TWD",
            "price_unit": "TWD",
            "volume_unit": "shares",
            "source_capability": source_capability,
            "measurement_lineage": {
                "currency": "TWD",
                "price_unit": "TWD",
                "volume_unit": "shares",
                "source_capability": source_capability,
            },
            "methods": methods,
            "timeframes": timeframes,
            "corporate_action": daily_corporate_actions,
            "corporate_action_coverage_by_timeframe": {
                name: _corporate_summary(contract)
                for name, contract in timeframe_corporate_actions.items()
            },
            "missing": [],
            "warnings": indicator_warnings,
            "source_refs": indicator_source_refs,
            "lineage": daily_lineage,
            "freshness": {
                "status": "current",
                "latest_data_date": _json_date(
                    current_partial_daily.get("time") if current_partial_daily else end_date
                ) if primary_is_daily_based else (daily_series.bars[-1].start_at.isoformat() if daily_series.bars else None),
                "finalized_daily_date": _json_date(end_date) if primary_is_daily_based else None,
                "period_semantics": ("daily/weekly/monthly completed snapshots plus explicit current_partial when observed"
                    if primary_is_daily_based else "intraday completed snapshots plus canonical current_partial when observed"),
            },
        }
        structure_v2 = build_technical_structure_v2(
            indicators=indicators,
            swings=swings,
            fibonacci=fibonacci,
            divergence=divergence,
            breakout=breakout,
            volume_profile=volume_profile,
            anchored_vwap=anchored_vwap,
            relative_strength=relative_strength,
            parameters=parameters,
        ) if requested_capabilities is None or "technical.structure" in requested_capabilities else None
        requested_names = [{"1d": "daily", "1w": "weekly", "1mo": "monthly"}.get(item, item) for item in scope.intervals]
        requested_names = [name for name in requested_names if name in timeframes]
        indicators["timeframes"] = {name: timeframes[name] for name in requested_names}
        selected_name = requested_names[0]
        selected_technical = technical_by_interval[scope.intervals[0]]
        indicators.update(
            input_quality=selected_technical.input_quality,
            decision_usable=timeframes[selected_name]["decision_usable"],
            coverage_status=("missing" if not any(series_by_interval[i].bars for i in scope.intervals if i in series_by_interval)
                             else "complete" if not interrupted and all(
                                 series_by_interval[i].history.requested_coverage_satisfied for i in scope.intervals)
                             else "partial"),
            status=("missing" if not any(technical_by_interval[interval].calculation_bar_count for interval in intervals)
                    else "ready" if all(timeframes[name]["decision_usable"] for name in requested_names) else "partial"),
            corporate_action=timeframe_corporate_actions[selected_name],
            corporate_action_coverage_by_timeframe={name: _corporate_summary(timeframe_corporate_actions[name]) for name in requested_names},
            bar_series_revision=selected_technical.bar_series_revision,
            technical_revision=selected_technical.technical_revision,
            bar_series_fingerprint=selected_technical.bar_series_fingerprint,
        )
        intraday_freshness = [timeframes[name]["freshness"] for name in requested_names if "freshness" in timeframes[name]]
        quantity_gaps = [gap for interval in scope.intervals if interval in technical_by_interval
                         if (gap := (technical_by_interval[interval].input_quality.get("availability") or {}).get("daily_quantity_gap"))]
        if quantity_gaps:
            latest = max(quantity_gaps, key=lambda item: (item["to_date"], item["latest_period_from"]))
            indicators["freshness"]["daily_quantity_gap"] = {
                "from_date": min(item["from_date"] for item in quantity_gaps), "to_date": latest["to_date"],
                "latest_period_from": latest["latest_period_from"],
            }
        if intraday_freshness:
            worst = next((row for row in intraday_freshness if not row["is_current"]), intraday_freshness[0])
            indicators["freshness"].update(worst, refresh_recommended=any(row["refresh_recommended"] for row in intraday_freshness))
            if selected_name in timeframes and "freshness" in timeframes[selected_name]:
                indicators["as_of"] = timeframes[selected_name]["freshness"]["latest_data_date"]
        if indicators["status"] == "missing":
            indicators["missing"] = [source_capability]
            indicators["freshness"]["status"] = "missing"
        if not legacy_full and (requested_capabilities is None or requested_capabilities & {"technical.indicators", "technical.structure"}):
            _attach_technical_read(indicators, scope=scope, instrument_id=stock_id, cutoff=requested_at,
                                   cursor_state=cursor_state, technical_by_interval=technical_by_interval,
                                   corporate_contracts=timeframe_corporate_actions,
                                   current_partials={key: value.get("current_partial") for key, value in timeframes.items()},
                                   max_response_bytes=max_response_bytes)
            if research_seed_windows:
                # The public detail reader takes a single read limit. This
                # internal multi-period research receipt pins each actual one.
                indicators["read_scope"]["calculation_read_limits"] = calculation_limits
                indicators.pop("detail_read", None)
        if interrupted:
            for pending in interrupted["pending_intervals"]:
                name = {"1d": "daily", "1w": "weekly", "1mo": "monthly"}.get(pending, pending)
                indicators["timeframes"][name] = {
                    "timeframe": name, "interval": pending, "period": {"status": "unavailable"},
                    "reason_codes": ["TECHNICAL_INTERVAL_DEADLINE"], "completed": None,
                    "current_partial": None, "decision_usable": False, "research_usable": False,
                }
            status = "partial"
            indicators.update(status="partial", coverage_status="partial", decision_usable=False)
            indicators["warnings"] = [*indicators.get("warnings", []), "TECHNICAL_INTERVAL_DEADLINE"]
            db.info["completed_interval_subset"] = interrupted
        return {
            "kind": "tw_stock_technical_evidence",
            "version": "tw.stock.technical.evidence.v1",
            "status": status,
            "as_of": _json_date(end_date),
            "price_basis": daily_corporate_actions.get("price_basis", PRICE_BASIS),
            "indicators": indicators,
            "swings": swings,
            "fibonacci": fibonacci,
            "divergence": divergence,
            "breakout": breakout,
            "volume_profile": volume_profile,
            "anchored_vwap": anchored_vwap,
            "relative_strength": relative_strength,
            "structure_v2": structure_v2,
            "missing": [],
            "warnings": warnings,
            "source_refs": technical_source_refs,
        }


__all__ = [
    "ADVANCED_ALGORITHM_VERSION",
    "INDICATOR_ALGORITHM_VERSION",
    "PRICE_BASIS",
    "build_anchored_vwap",
    "build_breakout_evidence",
    "build_corporate_action_contract",
    "build_divergence_evidence",
    "build_fibonacci_evidence",
    "build_relative_strength",
    "build_swing_evidence",
    "build_tw_stock_price_map_evidence",
    "build_tw_stock_technical_evidence",
    "build_technical_structure_v2",
    "build_volume_profile",
    "calculate_canonical_indicator_points",
    "classify_latest_period",
    "indicator_method_catalog",
]
