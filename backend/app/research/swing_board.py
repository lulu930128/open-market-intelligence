"""Rank pre-nomination observations, independently of trade-plan eligibility."""
from app.market.swing_opportunities import ranges


def range_events(points):
    return [{"sessions": box["sessions"], "state": box["state"]} for box in ranges(points)
            if box["sessions"] >= 60]


def candidates(market, basis, source):
    tw = market == "TW"
    universe = source.get("universe_stock_ids", []) if tw else source.get("scenarios", [])
    count = len(universe) if tw else source.get("total_symbols", 0)
    current = source.get("basis_trade_date") == str(basis)
    ranked, reviewed, measured = [], 0, 0
    assessed = {}
    for entry in universe if current else []:
        if tw:
            item = source["deferred"].get(entry, {})
            a = item.get("observation_assessment") or {}
            if (not item.get("prefilter_passed") or item.get("source_change_pending")
                    or item.get("detail_outcome") not in {"valid_completed", "valid_no_setup"}
                    or a.get("stock_id") != entry or a.get("basis_date") != str(basis)
                    or not a.get("decision_usable")):
                continue
            symbol, name = entry, a.get("stock_name")
            active = [s for s in a["signals"] if s["state"] not in {"invalidated", "expired"}]
            boxes = a.get("range_events")
        else:
            if entry["status"] not in {"qualified", "technical_rejected"} or entry.get("score") is None:
                continue
            symbol, name = entry["symbol"], None
            boxes = entry.get("range_events")
        assessed[symbol] = (a if tw else entry).get("swing_features")
        reviewed += 1
        measured += int(boxes is not None)
        for side, sign in (("long", 1), ("short", -1)):
            if tw:
                signals = [s for s in active if s["direction"] == sign]
                families = sorted({s["family"] for s in signals})
                maturity = max(({"confirmed": 55, "retest_held": 55, "near_trigger": 45,
                                 "triggered": 35, "watching": 15}.get(s["state"], 0) for s in signals), default=0)
                support = min(25, 10 * max(0, len(families)-1))
                conflict = any(s["direction"] == -sign and s["plan_ready"] for s in active)
                ready = any(s["plan_ready"] for s in signals)
                if not ready and maturity < 35 and not any(
                        b["state"] == ("above" if sign == 1 else "below") for b in boxes or []):
                    continue
                factors = dict(maturity=maturity, confirmation=support, plan_input=10 if ready else 0,
                               conflict=-15 if conflict else 0)
            else:
                signed = entry["score"] * sign
                if signed < 25:
                    continue
                families = ["technical"]
                ready = any(x["status"] == "nominated" for x in entry.get("analyses", []))
                factors = dict(direction=round(signed * .75, 2), plan_input=10 if ready else 0)
            aligned = [b for b in boxes or [] if b["state"] == ("above" if sign == 1 else "below")]
            factors["range"] = 10 if aligned else 0
            if not families and not aligned:
                continue
            score = sum(factors.values())
            if score > 0:
                ranked.append(dict(symbol=symbol, name=name, direction=side, score=score, factors=factors,
                                   families=families, stage="review" if ready else "early",
                                   range_events=boxes))
    ranked.sort(key=lambda r: (-r["score"], r["symbol"], r["direction"]))
    return dict(market=market, basis=str(basis), source_basis=source.get("basis_trade_date"),
                quality=source.get("quality_status") if current else "unavailable", universe=count,
                reviewed=reviewed, range_evaluated=measured, items=ranked, assessed=assessed,
                execution_ready=False, limitations=["RESEARCH_PRIORITY_NOT_RETURN", "MARKET_SPECIFIC_SCORE"])


def score_board(board, rows):
    from math import tanh
    from app.research.swing_context import cross_section

    board["regime"] = cross_section(rows)
    board["version"] = "swing.v2"
    board["legacy_prices"] = sum(r["price_source"] == "raw" for r in rows.values())
    if board["legacy_prices"]:
        board["limitations"].append("LEGACY_RAW_PRICE_NO_ACTION_ADJUSTMENT")
    board["limitations"].extend(["CURRENT_SECTOR_CLASSIFICATION", "SAMPLE_NOT_MARKET_INDEX"])
    if board["market"] == "US":
        board["limitations"].append("SIGNED_VOLUME_IS_NOT_INSTITUTIONAL_FLOW")
    for original, item in enumerate(board["items"], 1):
        row = rows.get(item["symbol"], {})
        sign = 1 if item["direction"] == "long" else -1
        item.update(legacy_rank=original, legacy_score=item["score"], leader=None)
        for k in ("sector", "sector_rs", "rs20", "acceleration", "flow", "flow_kind", "sector_positive_pct", "price_source"):
            item[k] = row.get(k)
        factors = item["factors"]
        if item["rs20"] is not None:
            relative = sign*item["rs20"]
            delta = sign*item["acceleration"]
            item["leader"] = relative >= 5 and delta > 0
            factors.update(relative=round(12*tanh(relative/10), 4), acceleration=round(9*tanh(delta/5), 4))
            if item["sector_rs"] is not None:
                factors["industry"] = round(4*tanh(sign*item["sector_rs"]/6), 4)
        item["score"] = round(sum(factors.values()), 4)
        item["strategies"] = sorted(set(item["families"] + (["range"] if factors["range"] else [])
                                        + (["leadership"] if item["leader"] else [])))
    # Merge independent research queues, reserving every third slot for early discovery.
    ranked = sorted(board["items"], key=lambda i: (-i["score"], i["symbol"], i["direction"]))
    lanes = {k: [r for r in ranked if r["stage"] == k] for k in ("review", "early")}
    for lane in lanes.values():
        for n, row in enumerate(lane, 1):
            row["lane_rank"] = n
    if all(lanes.values()):
        def slot(row):
            n = row["lane_rank"]
            return 3*n if row["stage"] == "early" else n+(n-1)//2
        ranked.sort(key=slot)
    for n, row in enumerate(ranked, 1):
        row["rank"] = n
    board["items"] = ranked
    return board


def page(board, previous, limit, stage, offset):
    def key(r):
        return r["symbol"], r["direction"]
    prior = {key(r): r for r in previous["items"]} if previous else {}
    valid = previous and previous["quality"] not in (None, "unavailable")
    board["previous_basis"] = previous["basis"] if valid else None
    selected = [r for r in board["items"] if stage == "all" or r["stage"] == stage]
    items = selected[offset:offset+limit]
    for r in items:
        old = prior.get(key(r))
        change = old["rank"]-r["rank"] if old else None
        event = ("無前期" if not valid else "本期出現" if not old else
                 ("升為重點" if r["stage"] == "review" else "轉回觀察") if old["stage"] != r["stage"]
                 else "上升" if change > 0 else "下降" if change < 0 else "持平")
        now = set(r["strategies"])
        before = set(old["strategies"]) if old else set()
        r.update(change=change, event=event, prior_stage=old["stage"] if old else None,
                 strategy_changes={k: ("無前期" if not valid else "延續" if k in now & before
                                      else "出現" if k in now else "未續列") for k in sorted(now | before)})
    keys = {key(r) for r in board["items"]}
    dropped = [dict(symbol=s, direction=d, strategies=r["strategies"], event="未續列")
               for (s,d),r in prior.items() if (s,d) not in keys and (stage == "all" or r["stage"] == stage)]
    if board["quality"] in (None, "unavailable") or not valid:
        dropped = []
    end = offset + limit
    return dict(board, candidates=len(selected), items=items, offset=offset,
                next_offset=end if end < max(len(selected), len(dropped)) else None,
                dropped=dropped[offset:end], dropped_count=len(dropped),
                previous_quality=previous["quality"] if valid else None)


def project(market, basis, source, limit, stage="all"):
    board = candidates(market, basis, source)
    board.pop("assessed")
    return page(score_board(board, {}), None, limit, stage, 0)
