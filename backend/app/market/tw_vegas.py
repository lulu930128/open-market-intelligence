"""Completed TW daily Vegas tunnels. All comparisons use the analysis price basis."""
from datetime import date, datetime, time
from math import isfinite, prod
from typing import Literal

from pydantic import BaseModel

from app.market.taiwan_rules import expected_daily_research_date
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_service import TaiwanBarService, analysis_basis_for_window
from app.research.technical.series import ema_sma_seed

VEGAS_HISTORY = 936  # 676 seed + one chart window


class VegasPoint(BaseModel):
    day: date
    ema144: float
    ema169: float
    ema576: float | None
    ema676: float | None
    signal: Literal["pullback", "breakout"] | None
    retest: bool
    weight: int | None
    distance_pct: float | None


class VegasSeries(BaseModel):
    symbol: str
    basis: date
    sessions: int
    points: list[VegasPoint]


def tunnel_points(days, closes, lows, factors):
    lines = [ema_sma_seed(closes, period, round_output=False) for period in (144, 169, 576, 676)]
    points = []
    breakout = None
    for i in range(168, len(days)):
        fast, slow, long_fast, long_slow = (line[i] for line in lines)
        upper, lower = max(fast, slow), min(fast, slow)
        close = closes[i]
        signal = None
        if close <= upper:
            breakout = None
        elif i > 168:
            if closes[i - 1] <= max(lines[0][i - 1], lines[1][i - 1]):
                signal = "breakout"
                breakout = i
            elif lower <= lows[i] <= upper:
                signal = "pullback"

        weight = distance = None
        if long_slow is not None:
            distance = 100 * (min(long_fast, long_slow) / close - 1)
            weight = 0
            if close > long_fast > long_slow:
                weight = 1
            elif 0 <= distance <= 5:
                weight = -1
        # The two chart surfaces display raw candles. Undo only the display
        # scale, after computing both signals and distances on adjusted OHLC.
        scale = prod(value for effective, value in factors if days[i] < effective)
        points.append(VegasPoint(day=days[i], ema144=fast / scale, ema169=slow / scale,
            ema576=long_fast / scale if long_slow is not None else None,
            ema676=long_slow / scale if long_slow is not None else None,
            signal=signal, retest=signal == "pullback" and breakout is not None,
            weight=weight, distance_pct=distance))
    return points


def vegas_series(series, basis: date) -> VegasSeries:
    # Keep the most recent uninterrupted, certified suffix. A gap resets
    # both seeds without disqualifying a later fully warmed short tunnel.
    expected = set(series.expected_sessions)
    unknown = {s.trade_date for s in series.day_states if s.market_open is None}
    by_day = {bar.start_at.astimezone(TAIWAN_TZ).date(): (bar, state)
              for bar, state in zip(series.bars, series.bar_states)}
    days, closes, lows = [], [], []
    for day in reversed(sorted(expected | unknown)):
        if day > basis:
            continue
        if (not days and day != basis) or day in unknown or day not in by_day:
            break
        bar, state = by_day[day]
        view = analysis_basis_for_window(series.analysis_basis, day) or {}
        if (not state.technical_eligible or bar.finalization.value not in ("final", "corrected")
                or view.get("status") != "ready"):
            break
        close, low = float(bar.close_price), float(bar.low_price)
        if not (isfinite(close) and 0 < low <= close):
            break
        days.append(day)
        closes.append(close)
        lows.append(low)
    view = analysis_basis_for_window(series.analysis_basis, days[-1]) if days else {}
    factors = [(date.fromisoformat(e["effective_date"]), float(e["factor"]))
               for e in view.get("event_factors", ())]
    return VegasSeries(symbol=series.instrument.symbol, basis=basis, sessions=len(days),
        points=tunnel_points(days[::-1], closes[::-1], lows[::-1], factors))


def read_tunnel_bars(db, symbol, *, basis, cutoff):
    cutoff = cutoff or datetime.now(TAIWAN_TZ)
    basis = basis or expected_daily_research_date(now=cutoff)
    series = TaiwanBarService(db).read_bars(instrument_id=symbol, interval="1d",
        to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
        include_partial=False, limit=VEGAS_HISTORY, price_view="analysis", analysis_anchor=basis)
    return series


def read_vegas(db, symbol, *, basis=None, cutoff=None):
    cutoff = cutoff or datetime.now(TAIWAN_TZ)
    basis = basis or expected_daily_research_date(now=cutoff)
    return vegas_series(read_tunnel_bars(db, symbol, basis=basis, cutoff=cutoff), basis)
