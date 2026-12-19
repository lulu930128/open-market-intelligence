"""Scoped broker observations. Missing rows never imply liquidation."""

from .inventory import _number
from .review import stamp


def us_order_balance(snapshot, account, generation, day, symbol):
    """Pair only scoped cumulative orders with the subsequent position read."""
    if not snapshot or snapshot[:2] != (generation, day):
        return None
    batch = snapshot[2]
    # An unqualified broker timestamp is fine for cumulative totals. A row
    # that could not even be parsed as a total invalidates this calculation.
    if not any(s.source == "SubAccount.OrderReport" and s.status in ("AVAILABLE", "PARTIAL")
               and s.row_count == len(batch.us_order_totals) for s in batch.sources):
        return None
    orders = {}
    origins = {}
    for e in batch.us_order_totals:
        if e["symbol"] != symbol or e["report_date"] != day:
            continue
        oid, origin = e["broker_order_id"], e["original_order_id"]
        if e["account_id"] != account or origins.setdefault(origin, oid) != oid:
            return None
        previous = orders.setdefault(oid, e)
        if previous != e:
            # Some reports include both the accepted order and its cancellation.
            if previous["cancelled"] == e["cancelled"] or any(
                previous.get(k) != e.get(k) for k in (
                    "original_order_id", "action", "quantity", "price", "settlement_mode",
                    "cumulative_filled", "rejected", "expired",
                )
            ):
                return None
            if e["cancelled"]:
                orders[oid] = e
    net = reserved = 0
    for e in orders.values():
        filled = e["cumulative_filled"]
        net += filled if e["action"] == "Buy" else -filled
        if e["action"] == "Sell" and not (e["cancelled"] or e.get("expired") or e.get("rejected")):
            reserved += e["quantity"] - filled
    return dict(day=day, net=net, reserved=reserved)


def us_position_balance(fact, prior, balance, pending_sell):
    """Preserve Qty as a dispatch ceiling even when it excludes working sells."""
    raw = fact.get("quantity")
    if raw is None:
        return fact, None
    anchor = prior.get("us_opening")
    if balance and fact["limits"]["Shares"] == raw:
        day, net, reserved = balance["day"], balance["net"], balance["reserved"]
        opening = anchor["shares"] if anchor and anchor["day"] == day else 0
        expected = opening + net
        if not reserved and not pending_sell and raw >= net and (not anchor or anchor["day"] != day or raw == expected):
            return fact, dict(day=day, shares=raw - net)
        if reserved and raw + reserved == expected:
            return dict(fact, quantity=expected, included_sell_quantity=reserved,
                        quantity_basis="SubAccount.StockPositionReport.Qty+OrderReport.OPEN_SELL"), anchor
        if raw == expected and (reserved or not pending_sell):
            return fact, anchor
    # A drop with incomplete order evidence must never irreversibly retire
    # protected shares. A later complete receipt can resolve the ambiguity.
    if (pending_sell or (balance and (balance["reserved"] or raw < balance["net"]))
            or prior.get("included_sell_quantity")) and raw < prior.get("last", 0):
        return dict(fact, quantity=None, limits={"Shares": None},
                    reasons=["US_POSITION_RESERVATION_UNRESOLVED"]), anchor
    return fact, anchor


def facts(receipt):
    if (
        not receipt
        or not receipt.get("account_ref")
        or receipt.get("status") not in ("partial", "available", "complete")
    ):
        return {}
    rows = {}
    if receipt.get("market") == "us":
        typed = receipt.get("typed_quantities", {})
        for item in receipt["positions"]:
            symbol, qty = item["symbol"], item["quantity"]
            key = symbol, "cash"
            verified = key not in rows and item["account_verified"] and qty >= 0 and qty == int(qty)
            qty = int(qty) if verified else None
            rows[key] = dict(quantity=qty, limits={"Shares": qty if typed.get(symbol) == qty else None},
                             quantity_basis="SubAccount.StockPositionReport.Qty", reported=qty,
                             positive=bool(qty), reasons=[] if verified else ["US_POSITION_AMBIGUOUS"])
        return rows
    for item in receipt["positions"]:
        if not item["account_verified"] or item.get("market") != "tw":
            continue
        key = item["symbol"], item["position_type"]
        raw = item["raw"]
        limits = {}
        for lot, suffix in (
            ("Common", {"cash": "0", "margin": "3", "short_selling": "4"}[key[1]]),
            ("Odd", "9"),
        ):
            if lot == "Odd" and key[1] != "cash":
                continue
            values = [_number(raw.get(k + suffix), shares=True) for k in ("SALEQTY", "AORDQTY")]
            limits[lot] = min(values) if None not in values else None
        qty = item["quantity"] if item["quantity_verified"] and item["quantity_unit"] == "SHARES" else None
        rows[key] = dict(
            quantity=qty,
            limits=limits,
            average_cost=item.get("average_cost"),
            cost_basis=item.get("cost_basis"),
            quantity_basis=item["quantity_basis"],
            reported=item.get("reported_quantity"),
            positive=item.get("positive_observed"),
            new_odd=bool(item.get("supporting_fill_ids")),
            reasons=item["reason_codes"],
        )
    credit = {}
    for report in receipt.get("inventory_cross_check", []):
        mode = report.get("requested_ftype")
        if (
            mode not in ("M", "M1")
            or report.get("source") != f"Account.Inventory({mode})"
            or not report.get("bound")
            or report.get("status") not in ("partial", "available", "complete")
            or any(report.get(k) != receipt[k] for k in ("account_ref", "session_generation", "trade_date"))
            or not stamp(receipt["inventory_sum_received_at"])
            <= stamp(report["acquisition_started_at"])
            <= stamp(report["received_at"])
            <= stamp(receipt["received_at"])
        ):
            continue
        for item in report["rows"]:
            key = item["symbol"], item["position_type"]
            if key[1] in ("margin", "short_selling"):
                credit.setdefault(key, []).append((mode, item))
    for key, items in credit.items():
        row = rows.setdefault(key, dict(quantity=None, limits={}, reasons=[], positive=False, reported=None))
        counts = {
            item["quantity_shares"] for _, item in items if item["qualified"] and item["account_verified"]
        }
        if (
            len(counts) != 1
            or len({mode for mode, _ in items}) != len(items)
            or not all(item["qualified"] and item["account_verified"] for _, item in items)
            or row["quantity"] not in (None, *counts)
            or (row["positive"] and 0 in counts)
        ):
            row.update(quantity=None, reasons=["CREDIT_SUBTOTAL_UNRESOLVED"])
            continue
        qty = counts.pop()
        # Never infer a multiplier for credit orderable/closeable fields.
        if row["reported"] != qty:
            row["limits"] = {}
        row.update(
            quantity=qty,
            quantity_basis="Inventory.RQTY",
            reasons=[r for r in row["reasons"] if r != "CREDIT_QUANTITY_UNIT_UNVERIFIED"],
        )
    return rows


def exit_side(kind):
    return ("Buy" if kind == "short_selling" else "Sell", kind.upper())


def scope(command):
    return command.symbol, command.condition.lower()


def allocate(quantity, claims, prior, retired):
    """Return individually provable bounds and the joint pool, in shares.

    A disappearance can affect any owner, but occurs once in the joint pool.
    Unmatched new fills remain pending. A later external increase cannot erase
    a prior ambiguous loss. Exact exits shrink their own interval first.
    """
    low, high, additions = {}, {}, {}
    pool = prior.get("pool", 0)
    for owner, amount in claims.items():
        previous = prior.get("nominal", {}).get(owner, 0)
        reduction = max(0, previous - amount)
        pool -= reduction
        low[owner] = max(0, prior.get("backed", {}).get(owner, 0) - reduction)
        high[owner] = max(0, prior.get("upper", {}).get(owner, 0) - reduction)
        additions[owner] = max(0, amount - previous) + prior.get("waiting", {}).get(owner, 0)
    pool = max(0, min(pool, sum(high.values())))
    lost = max(0, pool - quantity)
    pool -= lost
    for k in claims:
        low[k] = max(0, low[k] - lost)
        high[k] = min(high[k], pool)
    # Admit only exact lineage backed by the current scoped total. Do not
    # permanently write off a fill that has not appeared in inventory yet.
    available = min(quantity - pool, sum(additions.values()))
    waiting = {}
    for k, n in additions.items():
        minimum = max(0, available - (sum(additions.values()) - n))
        low[k] += minimum
        high[k] += min(n, available)
        waiting[k] = n - min(n, available)
    pool += available
    for k in claims:
        low[k] = max(low[k], pool - sum(v for j, v in high.items() if j != k))
        high[k] = min(high[k], pool - sum(v for j, v in low.items() if j != k))
    nominal = {}
    for k, n in claims.items():
        # Only proven permanent reductions advance retirement. The interval
        # keeps the rest correlated, so ambiguous shares cannot be reallocated.
        removed = max(0, n - high[k] - waiting[k])
        if removed:
            retired[k] = retired.get(k, 0) + removed
        nominal[k] = n - removed
    return dict(backed=low, upper=high, pool=pool, waiting=waiting, nominal=nominal)
