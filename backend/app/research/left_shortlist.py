"""One cache-only research snapshot. Never calculate an order or reuse a historical RR."""
from collections import Counter
from math import isclose, isfinite
from typing import Literal
from datetime import date

from pydantic import AwareDatetime

from app.market.trading_calendar import latest_completed_taiwan_session_date, TAIWAN_TZ
from app.market.tw_intraday_state import build_tw_intraday_screening_snapshot
from .screening_contract import CLOSED_OBSERVATION_STATES
from .trade_journal import current_left_summaries
from .trade_proposal import FrozenInput


class LeftShortlistRead(FrozenInput):
    projection: Literal["research.left_shortlist.v1"] = "research.left_shortlist.v1"
    execution_ready: Literal[False] = False
    cache_only: Literal[True] = True
    as_of: AwareDatetime
    basis: date
    event_heads: int
    symbol_count: int
    excluded: dict[str, int]
    eligible_count: int
    items: tuple[dict, ...]
    limitations: tuple[str, ...] = (
        "TW OMI_SCREEN LEFT_LONG only. Nearest saved zone per symbol, by absolute distance as a percentage of the observed price.",
        "Research proximity only. Saved geometry is historical. Current RR, costs, holdings, depth and execution eligibility are unverified.",
    )


def _positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def _eligible_zones(head):
    signal = head.screening
    if head.status != "proposed" or not signal or signal.state in CLOSED_OBSERVATION_STATES:
        return (), "INACTIVE_OR_SCHEDULED"
    research = signal.price_research
    if not research or research.status != "available":
        return (), "PRICE_RESEARCH_UNAVAILABLE"
    zones = [s for s in research.scenarios if not s.invalidated and s.qualification != "data_unknown"
             and 0 < s.invalidation <= s.lower_bound <= s.upper_bound]
    return zones, "NO_VALID_ZONE"


def _proximity(head, zones, row, today):
    if not row:
        return None, "NO_RANKABLE_TRADE"
    if row.get("last_trade_recency") in {"delayed", "stale"}:
        return None, "TRADE_" + row["last_trade_recency"].upper()
    if not row.get("short_horizon_usable") or not row.get("has_actual_trade") or (
        row.get("trade_date") != today or row.get("request_session_phase") != "regular"
        or row.get("price_invariant_status") != "balanced" or not row.get("price_as_of")
        or not _positive(row.get("current_price"))
    ):
        return None, "CURRENT_TRADE_UNQUALIFIED"
    reference = head.screening.metrics.get("close")
    if not _positive(reference) or not _positive(row.get("previous_close")) or not isclose(
        reference, row["previous_close"], rel_tol=0, abs_tol=1e-6
    ):
        return None, "REFERENCE_MISMATCH_OR_UNKNOWN"
    price = row["current_price"]
    if not _positive(row.get("low_price")):
        return None, "LOW_UNKNOWN"
    valid = [s for s in zones if row["low_price"] > s.invalidation]
    if not valid:
        return None, "INVALIDATION_TOUCHED"
    def distance(s):
        return max(s.lower_bound - price, price - s.upper_bound, 0.0)
    zone = min(valid, key=lambda s: (distance(s), s.scenario_id))
    return dict(symbol=head.symbol, stock_name=head.stock_name, creation_id=head.creation_id,
        revision_id=head.revision_id, recorded_at=head.recorded_at, event_id=head.screening.event_id,
        state=head.screening.state, reason_codes=head.reason_codes, scenario_id=zone.scenario_id,
        lower=zone.lower_bound, upper=zone.upper_bound, invalidation=zone.invalidation,
        saved_qualification=zone.qualification, scenario_reasons=zone.reason_codes,
        current_price=price, price_as_of=row["price_as_of"], lineage=row["lineage"],
        freshness=row["last_trade_recency"], volume_lots=row.get("cumulative_volume_lots"),
        distance=distance(zone), distance_pct=100 * distance(zone) / price), None


def read_left_shortlist(db, *, now, limit):
    today = now.astimezone(TAIWAN_TZ).date()
    basis = latest_completed_taiwan_session_date(now)
    candidates, excluded, symbols = {}, Counter(), set()
    count = 0
    for head in current_left_summaries(db, as_of=now, basis=basis):
        count += 1
        symbols.add(head.symbol)
        zones, reason = _eligible_zones(head)
        if not zones:
            excluded[reason] += 1
            continue
        candidates.setdefault(head.symbol, []).append((head, zones))
    ranked = []
    ids = sorted(candidates)
    for start in range(0, len(ids), 200):
        batch = ids[start:start+200]
        snapshot = build_tw_intraday_screening_snapshot(db, generated_at=now,
            parameters={"lane": "actual", "limit": len(batch), "universe": {"stock_ids": batch}})
        prices = {row["stock_id"]: row for row in snapshot["rows"]}
        for symbol in batch:
            options = []
            for head, zones in candidates[symbol]:
                item, reason = _proximity(head, zones, prices.get(symbol), today)
                if item:
                    options.append(item)
                else:
                    excluded[reason] += 1
            if options:
                if len(options) > 1:
                    excluded["DUPLICATE_SYMBOL"] += len(options) - 1
                ranked.append(min(options, key=lambda v: (
                    v["distance_pct"], -v["recorded_at"].timestamp(), v["revision_id"])))
    ranked.sort(key=lambda v: (v["distance_pct"], v["symbol"]))
    return LeftShortlistRead(as_of=now, basis=basis, event_heads=count, symbol_count=len(symbols),
        excluded=dict(excluded), eligible_count=len(ranked), items=tuple(ranked[:limit]))
