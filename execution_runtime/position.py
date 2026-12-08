"""Scoped broker observations. Missing rows never imply liquidation."""

from .inventory import _number
from .review import stamp


def facts(receipt):
    if (
        not receipt
        or not receipt.get("account_ref")
        or receipt.get("status") not in ("partial", "available", "complete")
    ):
        return {}
    rows = {}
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
