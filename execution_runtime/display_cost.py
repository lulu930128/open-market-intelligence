"""Display-only read model. Never used for reservations, protection or dispatch."""

from collections import defaultdict
from datetime import timedelta, timezone
from decimal import Decimal
import json

from market_sessions.us import US_MARKET_TIMEZONE
from .contracts import digest, decimal
from .review import stamp

_TAIPEI = timezone(timedelta(hours=8))


def _metadata_key(account):
    return "display-us-orders.v1/" + digest(account)


def _us_book(con, account):
    row = con.execute("SELECT value FROM metadata WHERE key=?", (_metadata_key(account),)).fetchone()
    return json.loads(row[0]) if row else {}


def capture_us_cost(con, batch, account, now):
    """Remember cumulative US fills, including manual turnover with zero net change.

    Never use the order price or quarantined anonymous ExecReport as a fill.
    This sidecar doesn't alter the canonical totals, replay or dispatch.
    """
    try:
        book = _us_book(con, account)
        changed = False
        complete = any(s.source == "SubAccount.OrderReport" and s.status in ("AVAILABLE", "PARTIAL")
                       and s.row_count == len(batch.us_order_totals) for s in batch.sources)
        for index, row in enumerate(batch.us_order_totals):
            filled = row["cumulative_filled"]
            if not filled or row["account_id"] != account or not row.get("symbol"):
                continue
            ident = digest([row["report_date"], row["broker_order_id"], row["original_order_id"]])
            scope = book.setdefault(row["symbol"], {})
            prior = scope.get(ident, {})
            avg = None
            if (complete and index < len(batch.us_display_averages) and row["action"] == "Buy"
                    and row["action_code"] == "0" and row["sales_status_code"] == "2"
                    and row["quantity"] == filled):
                try:
                    value = decimal(batch.us_display_averages[index])
                    if 0 < value <= decimal(row["price"]) and value.adjusted() >= -12:
                        avg = format(value.normalize(), "f")
                except ValueError:
                    pass
            if (avg is None and prior.get("quantity") == filled
                    and prior["action"] == row["action"] and not row["cancelled"]):
                # An absent optional cell doesn't revoke the same verified
                # cumulative receipt. A contradiction or a new quantity does.
                avg = prior["avg"]
            conflict = bool(prior and (prior.get("conflict") or prior["quantity"] > filled
                            or prior["action"] != row["action"]
                            or (prior["quantity"] == filled and prior["avg"] and avg and prior["avg"] != avg)))
            current = dict(day=row["report_date"], quantity=max(filled, prior.get("quantity", 0)),
                           action=row["action"], avg=avg, conflict=conflict,
                           observed_at=prior["observed_at"] if prior.get("quantity") == filled else now.isoformat())
            if current != prior:
                scope[ident] = current
                changed = True
        if changed:
            con.execute("INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (_metadata_key(account), json.dumps(book, separators=(",", ":"))))
    except Exception:
        # Optional display-only facts cannot block the broker query.
        return


def _us_estimate(con, pos, history, orders, book, account):
    qty = pos["last_verified_quantity"]
    opening = history[-1]
    if (opening["last"] != qty or opening["conflict"] or opening.get("included_sell_quantity")
            or pos.get("disputed_quantity") or pos.get("unattributed_exit_shares")):
        return None
    held = stamp(opening["received_at"])
    if not held <= stamp(pos["last_verified_at"]):
        return None
    # An explicit flat or a first fully attributed acquisition corroborated
    # by a zero opening balance. Never carry prices through a reduction.
    anchor = opening.get("us_opening") or {}
    if anchor.get("shares") != 0:
        return None
    day = anchor["day"]
    flat = None
    if len(history) > 1:
        if history[-2]["last"] != 0 or history[-2]["epoch"] != opening["epoch"]:
            return None
        flat = stamp(history[-2]["received_at"])
    elif opening["pool"] != qty:
        return None
    active = [(eid, count) for eid, (date, count) in orders.items() if date >= day]
    relevant = [(identity, r) for identity, r in book.items() if r["day"] >= day]
    if len(active) != 1 or len(relevant) != 1:
        return None
    (eid, total), (identity, row) = active[0], relevant[0]
    if (row["day"] != day or row["quantity"] != qty or total != qty or row["action"] != "Buy"
            or row["conflict"] or not row["avg"] or decimal(row["avg"]) <= 0):
        return None
    result = con.execute(
        "SELECT o.state,j.payload FROM orders o JOIN journal j USING(execution_id) "
        "WHERE o.execution_id=? AND o.account_id=? AND o.trade_date=? AND j.kind='US_ORDER_TOTAL_OBSERVED' "
        "ORDER BY j.seq DESC LIMIT 1", (eid, account, day)).fetchone()
    if not result:
        return None
    state, event = map(json.loads, result)
    proof = event["evidence"]
    admitted = stamp(state["admitted_at"])
    if (state["state"] != "FILLED" or proof.get("reconciliation_conflict")
            or proof["source"] != "SubAccount.OrderReport" or proof["cancelled"]
            or proof.get("expired") or proof.get("rejected")
            or proof["account_id"] != account or proof["symbol"] != pos["symbol"]
            or proof["action"] != "Buy" or proof["cumulative_filled"] != qty or proof["quantity"] != qty
            or digest([proof["report_date"], proof["broker_order_id"], proof["original_order_id"]]) != identity
            or (flat is not None and not flat <= admitted)
            or not admitted <= stamp(event["observed_at"]) <= held
            or not admitted <= stamp(row["observed_at"]) <= held):
        return None
    return dict(average_cost=format(decimal(row["avg"]), "f"), quantity=qty, currency="USD",
                basis="VERIFIED_ORDER_AVERAGE", as_of=opening["received_at"],
                fill_count=None, order_count=1, fees_included=False)


def _estimate(pos, changes, trades, reports, orders):
    # Require a positive, unambiguous opening after explicit broker flat. A
    # missing row, a manual opening or an allocation transfer isn't that proof.
    qty = pos["last_verified_quantity"]
    if (len(changes) < 2 or changes[-2]["last"] != 0 or changes[-1]["last"] != qty
            or changes[-1]["epoch"] != changes[-2]["epoch"] or changes[-1]["conflict"]
            or changes[-1]["pool"] != qty or not trades or pos.get("disputed_quantity")
            or pos.get("unattributed_exit_shares")):
        return None
    flat, held = (stamp(x["received_at"]) for x in changes[-2:])
    latest = stamp(pos["last_verified_at"])
    if not flat < held <= latest:
        return None
    day = flat.astimezone(_TAIPEI).date().isoformat()
    if held.astimezone(_TAIPEI).date().isoformat() != day:
        return None
    ids = set()
    shares = 0
    amount = Decimal(0)
    by_order = defaultdict(int)
    for trade in trades:
        if trade["day"] < day:
            continue
        if (trade["day"] != day or not trade["fill_id"].startswith("market:")
                or trade["action"] != "Buy" or trade["state"] != "FILLED"
                or not flat <= stamp(trade["admitted_at"]) < held):
            return None
        identity = (trade["broker_key"], trade["fill_id"])
        report = reports.get(identity)
        if not report or not report["verified"] or report["price"] != trade["price"]:
            return None
        if (not flat < report["at"] <= held or report["quantity"] != trade["quantity"]
                or stamp(trade["admitted_at"]).replace(microsecond=0) > report["at"]
                or decimal(trade["price"]) <= 0 or trade["quantity"] <= 0):
            return None
        ids.add(identity)
        shares += trade["quantity"]
        amount += Decimal(trade["price"]) * trade["quantity"]
        by_order[trade["execution_id"]] += trade["quantity"]
    if (not shares or shares != qty or len(ids) != len([t for t in trades if t["day"] >= day])
            or ids != {key for key, report in reports.items() if report["day"] >= day}
            or by_order != {eid: count for eid, (date, count) in orders.items() if date >= day}):
        return None
    return dict(average_cost=format(amount / shares, "f"), quantity=shares, currency="TWD",
                basis="VERIFIED_ENTRY_FILLS", as_of=changes[-1]["received_at"],
                fill_count=len(ids), fees_included=False)


def project_costs(con, positions, market, account):
    """Read from the caller's pinned trade-status transaction."""
    for pos in positions.values():
        pos.update(cost_activity_id=None, display_fill_cost=None)
    try:
        _project(con, positions, market, account)
    except Exception:
        # An unavailable optional projection cannot suppress trade_status.
        return


def _project(con, positions, market, account):
    us_book = _us_book(con, account) if market == "US" else {}
    changes = defaultdict(list)
    for seq, payload in con.execute("SELECT seq,payload FROM journal WHERE kind='POSITION_ALLOCATION' ORDER BY seq"):
        event = json.loads(payload)
        key = tuple(event["key"])
        if key not in positions or event["account_ref"] != positions[key]["account_ref"]:
            continue
        history = changes[key]
        if not history or (event["epoch"], event["last"]) != (history[-1]["epoch"], history[-1]["last"]):
            history.append(dict(event, seq=seq))

    orders, trades, reports = defaultdict(dict), defaultdict(list), defaultdict(dict)
    for row in con.execute(
        "SELECT o.execution_id,o.trade_date,o.state,i.payload,f.broker_key,f.fill_id,f.quantity,f.price "
        "FROM orders o JOIN intents i USING(execution_id) LEFT JOIN fills f USING(execution_id) "
        "WHERE o.account_id=?", (account,)
    ):
        cmd, state = json.loads(row["payload"]), json.loads(row["state"])
        key = cmd["symbol"], cmd.get("condition", "CASH").lower()
        if key not in positions:
            continue
        if state["cumulative_filled"]:
            orders[key][row["execution_id"]] = (row["trade_date"], state["cumulative_filled"])
        if row["fill_id"]:
            trades[key].append(dict(row, day=row["trade_date"], action=cmd["action"],
                                    admitted_at=state["admitted_at"], state=state["state"]))
    if market == "TW":
        for broker, payload in con.execute("SELECT broker_key,payload FROM observations"):
            event = json.loads(payload)
            if (event["key"]["account_id"] != account or event["kind"] != "DEAL"
                    or event.get("order_sequence_only")):
                continue
            key = event["symbol"], event["condition"].lower()
            if key not in positions:
                continue
            day, clock = event["key"]["trade_date"], event["source_time"]
            mid = event.get("market_fill_id")
            identity = broker, "market:" + mid if mid else event["seqno"]
            verified = bool(mid and event["action"] == "Buy"
                            and event["source"] in ("Order.ExecReport", "Account.ExecReport")
                            and clock.isdigit() and len(clock) == 6)
            report = dict(day=day, verified=verified, price=event["price"],
                          quantity=event["quantity"] * (1000 if event["lot"] == "Common" else 1),
                          at=stamp(f"{day}T{clock[:2]}:{clock[2:4]}:{clock[4:]}+08:00") if verified else None)
            if reports[key].setdefault(identity, report) != report:
                reports[key][identity]["verified"] = False
    for key, pos in positions.items():
        qty = pos["last_verified_quantity"]
        if not qty or not changes[key]:
            continue
        book = us_book.get(key[0], {})
        day = stamp(changes[key][-1]["received_at"]).astimezone(
            US_MARKET_TIMEZONE if market == "US" else _TAIPEI).date().isoformat()
        activity = {k: (v["action"], v["quantity"]) for k, v in book.items() if v["day"] >= day}
        recent = {k: v for k, v in orders[key].items() if v[0] >= day}
        pos["cost_activity_id"] = digest([pos["position_id"], qty, changes[key][-1]["seq"],
                                          recent, sorted(k for k, v in reports[key].items() if v["day"] >= day),
                                          activity, sorted((t["broker_key"], t["fill_id"]) for t in trades[key]
                                                           if t["day"] >= day)])
        try:
            if market == "TW" and key[1] == "cash":
                pos["display_fill_cost"] = _estimate(pos, changes[key], trades[key], reports[key], orders[key])
            elif market == "US" and key[1] == "cash":
                pos["display_fill_cost"] = _us_estimate(con, pos, changes[key], orders[key], book, account)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            continue
