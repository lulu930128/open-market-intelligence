"""Read-only Vegas research snapshots. These never qualify a canonical bar or proposal."""
import gzip
import hashlib
import json
from datetime import date
from math import isfinite
from typing import Literal

from pydantic import BaseModel

from app.config import PROJECT_ROOT
from app.market.tw_vegas import VEGAS_HISTORY, VegasPoint, tunnel_points

HISTORY_ROOT = PROJECT_ROOT / "data" / "vegas-research"
Market = Literal["TW", "US"]


class StudyRow(BaseModel):
    symbol: str
    name: str | None
    sessions: int
    receipt: str
    repairs: dict[str, dict[str, str]]
    close: float
    history: str
    latest: VegasPoint


class Study(BaseModel):
    market: Market
    basis: date
    provider: Literal["yahoo_chart"] = "yahoo_chart"
    price_basis: Literal["adjusted_close_ratio"] = "adjusted_close_ratio"
    universe: int
    checked: int
    rejected: dict[str, int]
    qualified: list[StudyRow]


def calculate_history(bars):
    # OHLC follows adjusted close. Rebase to the latest completed close,
    # including when a newer, unfinished session was in the provider response.
    rows = bars[-VEGAS_HISTORY:]
    anchor = rows[-1][4] / rows[-1][5]
    days, closes, lows = [], [], []
    for day, _, _, low, close, adjusted, _ in rows:
        days.append(date.fromisoformat(day))
        closes.append(adjusted * anchor)
        lows.append(low * adjusted / close * anchor)
    return tunnel_points(days, closes, lows, ())


def valid_bar(values):
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v) for v in values):
        return False
    opening, high, low, close, adjusted, volume = values
    return 0 < low <= min(opening, close) <= max(opening, close) <= high and adjusted > 0 and volume > 0


def read_study(market: Market):
    if market not in ("TW", "US"):
        raise ValueError("Unknown market")
    path = HISTORY_ROOT / market / "latest.json"
    if not path.is_file():
        return None
    study = Study.model_validate_json(path.read_bytes())
    if study.market != market or any(row.latest.day != study.basis for row in study.qualified):
        raise ValueError("Snapshot market or date mismatch")
    return study


def screen_history(market, signal):
    study = read_study(market)
    if not study:
        return None
    matches = [{"symbol": row.symbol, "name": row.name, "sessions": row.sessions,
                "close": row.close, **row.latest.model_dump()}
               for row in study.qualified if row.latest.signal == signal]
    matches.sort(key=lambda row: (-(row["weight"] or 0), row["symbol"]))
    return {**study.model_dump(exclude={"qualified"}), "items": matches,
            "repaired": sum(bool(row.repairs) for row in study.qualified),
            "ready": len(study.qualified),
            "weighted": sum(row.latest.weight is not None for row in study.qualified)}


def history_chart(market, symbol, basis):
    study = read_study(market)
    if not study or study.basis != basis:
        return None
    row = next((r for r in study.qualified if r.symbol == symbol), None)
    if not row or not row.history.isalnum() or len(row.history) != 64:
        return None
    path = HISTORY_ROOT / market / str(basis) / "normalized" / (row.history + ".json.gz")
    content = gzip.decompress(path.read_bytes())
    if hashlib.sha256(content).hexdigest() != row.history:
        raise ValueError("Research history digest mismatch")
    bars = json.loads(content)
    points = calculate_history(bars)
    if points[-1] != row.latest:
        raise ValueError("Research signal mismatch")
    anchor = bars[-1][4] / bars[-1][5]
    candles = []
    for day, opening, high, low, close, adjusted, volume in bars[-260:]:
        factor = adjusted / close * anchor
        candles.append({"time": day, "open": opening * factor, "high": high * factor,
                        "low": low * factor, "close": adjusted * anchor, "volume": volume,
                        "trade_value": None, "transaction_count": None})
    return {"market": market, "symbol": symbol, "basis": basis, "provider": study.provider,
            "receipt": row.receipt, "repairs": row.repairs, "points": points[-260:], "candles": candles}
