"""Typed, ephemeral broker read projections; no reducer, cache, ledger or IO."""
from dataclasses import dataclass

from .contracts import BrokerKey, QueryBatch, SourceRead, decimal


def deal_echo_key(item):
    """Within one exact broker key, match an order echo without minting a fill ID."""
    return item.seqno, item.quantity, item.source_time, decimal(item.price)


@dataclass(frozen=True)
class BrokerFact:
    source: str
    source_at: str
    received_at: str
    current_read: bool
    kind: str
    quantity_shares: int | None
    remaining_shares: int | None
    cumulative_shares: int | None
    price: str | None
    broker_status: str | None
    price_type: str | None = None


@dataclass(frozen=True)
class BrokerFill:
    broker_key: BrokerKey
    fill_id: str
    execution_id: str | None
    ownership: str
    space_id: str
    symbol: str
    action: str
    condition: str
    lot: str
    quantity_shares: int | None
    price: str | None
    quality: str
    evidence: tuple[BrokerFact, ...]
    observed_report_shares: int | None = None
    identity_basis: str | None = None


@dataclass(frozen=True)
class BrokerOrder:
    broker_key: BrokerKey
    execution_id: str | None
    ownership: str
    space_id: str
    symbol: str | None
    action: str | None
    condition: str | None
    lot: str | None
    quantity_shares: int | None
    price: str | None
    broker_status: str | None
    execution_state: str | None
    known_filled_shares: int | None
    fill_history_complete: bool
    quality: str
    facts: tuple[BrokerFact, ...]
    price_type: str | None = None


@dataclass(frozen=True)
class CashHolding:
    symbol: str
    reported_total_shares: int
    odd_shares: int
    holding_upper_bound_shares: int
    sellable_shares: int | None = None
    quality: str = "PARTIAL"
    closeable_shares: int | None = None
    orderable_shares: int | None = None
    odd_closeable_shares: int | None = None
    odd_orderable_shares: int | None = None


@dataclass(frozen=True)
class CreditHolding:
    symbol: str
    reported_quantity: int
    reported_quantity_verified: bool
    reported_closeable_quantity: int | None
    reported_orderable_quantity: int | None
    quantity_basis: str
    reason_codes: tuple[str, ...]
    quantity_verified: bool = False
    lot_size: int | None = None
    lot_size_verified: bool = False
    reported_total_shares: int | None = None
    odd_shares: None = None
    holding_upper_bound_shares: None = None
    sellable_shares: None = None
    quality: str = "PARTIAL"
    closeable_shares: None = None
    orderable_shares: None = None
    odd_closeable_shares: None = None
    odd_orderable_shares: None = None


@dataclass(frozen=True)
class InventoryPart:
    quality: str
    source: str | None
    source_as_of: str | None
    queried_at: str | None
    received_at: str | None
    items: tuple[CashHolding | CreditHolding, ...] | None
    complete: bool
    reasons: tuple[str, ...]
    quantity_unit: str = "SHARES"
    time_basis: str = "UNKNOWN"
    direction: str | None = None
    empty_confirmed: bool | None = None
    account_verified: bool = False
    account_basis: str = "UNKNOWN"
    row_count: int | None = None
    fields_present: tuple[str, ...] = ()


@dataclass(frozen=True)
class CreditInventoryPart(InventoryPart):
    quantity_unit: str = "UNVERIFIED"
    account_ref: str | None = None
    snapshot_id: str | None = None
    session_generation: int | None = None


@dataclass(frozen=True)
class BrokerInventory:
    cash: InventoryPart
    margin: InventoryPart
    short_selling: InventoryPart


@dataclass(frozen=True)
class UnallocatedOrderEvent:
    event_id: str
    trade_date: str
    source: str
    source_time: str | None
    received_at: str
    kind: str
    symbol: str
    seqno: str
    execution_id: str | None = None


@dataclass(frozen=True)
class BrokerReadback:
    contract: str
    trade_date: str
    session_generation: int
    queried_at: str
    received_at: str
    quality: str
    sources: tuple[SourceRead, ...]
    reviews: tuple[dict, ...]
    broker_orders: tuple[BrokerOrder, ...]
    fills: tuple[BrokerFill, ...]
    fill_history_complete: bool
    inventory: BrokerInventory
    unparsed_reports: tuple[dict, ...]
    invalid_trade_count: int
    unallocated_order_events: tuple[UnallocatedOrderEvent, ...] = ()


def _credit_part(name, payload, receipt):
    # A desk read acquires B only. It cannot borrow a prior 4316 subtotal
    # or the portfolio's manual quantity as this acquisition's share count.
    if receipt.get("inventory_sum_received_at") != payload.get("received_at"):
        receipt = {}
    observed = {p["symbol"]: p for p in receipt.get("positions", ()) if p["position_type"] == name}
    items = []
    reasons = list(payload["reasons"])
    for row in payload["items"] or ():
        raw = row["reported_total_shares"]
        item = observed.get(row["symbol"], {})
        if receipt and not item.get("account_verified"):
            payload["account_verified"] = False
        verified = bool(item.get("account_verified") and item.get("reported_quantity_verified")
                        and item.get("reported_quantity") == raw)
        codes = list(item.get("reason_codes", ()))
        if not verified:
            codes.append("CREDIT_REPORTED_QUANTITY_UNVERIFIED")
        if raw or row.get("closeable_shares") or row.get("orderable_shares"):
            codes.append("CREDIT_QUANTITY_UNIT_UNVERIFIED")
        reasons.extend(codes)
        zero = bool(verified and raw == 0 and item.get("quantity_verified"))
        items.append(CreditHolding(
            symbol=row["symbol"], reported_quantity=raw, reported_quantity_verified=verified,
            reported_closeable_quantity=row.get("closeable_shares"),
            reported_orderable_quantity=row.get("orderable_shares"),
            quantity_basis="InventorySum.FType=B", reason_codes=tuple(dict.fromkeys(codes)),
            lot_size=item.get("lot_size"), lot_size_verified=bool(item.get("lot_size_verified")),
            quantity_verified=zero, reported_total_shares=0 if zero else None))
    payload.update(quantity_unit="UNVERIFIED", items=None if payload["items"] is None else tuple(items),
                   reasons=tuple(dict.fromkeys(reasons)), account_ref=receipt.get("account_ref"),
                   snapshot_id=receipt.get("snapshot_id"), session_generation=receipt.get("session_generation"))
    return CreditInventoryPart(**payload)


def inventory_projection(value, *, error=None):
    if value is not None and "categories" in value:
        def part(name):
            payload = dict(value["categories"][name])
            payload["fields_present"] = tuple(payload["fields_present"])
            if name != "cash":
                return _credit_part(name, payload, value.get("credit_receipt") or {})
            if value.get("report_error"):
                payload["reasons"] = [*payload["reasons"], value["report_error"]]
            payload["items"] = (tuple(CashHolding(**row) for row in payload["items"])
                                if payload["items"] is not None else None)
            payload["reasons"] = tuple(payload["reasons"])
            return InventoryPart(**payload)
        return BrokerInventory(part("cash"), part("margin"), part("short_selling"))
    unknown = CreditInventoryPart("UNKNOWN", "Account.InventorySum(B)", None, None, None, None, False,
                            (error or "INVENTORY_CATEGORY_NOT_REPORTED",))
    if value is None:
        cash = InventoryPart("UNKNOWN", "Account.InventorySum(B)", None, None, None, None,
                             False, (error or "CASH_INVENTORY_UNAVAILABLE",))
    else:
        reasons = ("SOURCE_AS_OF_UNKNOWN", "SELLABLE_SHARES_UNKNOWN", "REPORT_COMPLETENESS_UNKNOWN")
        if value.get("report_error"):
            reasons += (value["report_error"],)
        cash = InventoryPart("PARTIAL", value["source"], value["source_as_of"], value["queried_at"],
            value["received_at"], tuple(CashHolding(**row) for row in value["reported"]), False, reasons)
    return BrokerInventory(cash, unknown, unknown)


def project(*, trade_date, generation, queried_at, received_at, batch: QueryBatch,
            observations, managed, reviews, inventory, inventory_error=None, order_lineage=None):
    """Exact broker keys only. SDK status/cumulative never manufacture a Deal.

    `observations` includes existing durable callback/report evidence and this
    read's normalized SDK rows. There is no persistence or economic matching.
    """
    grouped, unallocated = {}, {}
    for item, stamp, current in observations:
        if item.is_unallocated_order_event:
            execution_id = (order_lineage or {}).get((item.sdk_session_ref, item.key.trade_date, item.seqno))
            unallocated.setdefault(item.event_id, UnallocatedOrderEvent(item.event_id, item.key.trade_date,
                item.source, item.source_time or None, stamp, item.kind, item.symbol, item.seqno, execution_id))
            continue
        grouped.setdefault(item.key, {})[item.event_id] = (item, stamp, current)
    orders, fills = [], []
    for key, values in grouped.items():
        records = sorted(values.values(), key=lambda row: (row[0].source_time, row[0].kind == "DEAL"))
        owned = managed.get(key)
        unit = owned["shares_per_unit"] if owned else (1000 if records[0][0].lot == "Common" else 1)
        space = owned["space_id"] if owned else "USER_SPACE"
        execution_id = owned["execution_id"] if owned else None
        ownership = "MANAGED" if owned else "EXTERNAL"
        identities = {(o.symbol, o.action, o.condition, o.lot) for o, _, _ in records}
        identity_conflict = len(identities) != 1 or bool(owned and identities != {owned["identity"]})

        def fact(row):
            item, stamp, current = row
            raw = item.source_time
            source_at = f"{item.key.trade_date}T{raw[:2]}:{raw[2:4]}:{raw[4:]}+08:00"
            return BrokerFact(item.source, source_at, stamp, current, item.kind,
                item.quantity * unit if item.quantity is not None else None,
                item.remaining * unit if item.remaining is not None else None,
                item.cumulative * unit if item.cumulative is not None else None,
                None if item.price_type == "MKT" else item.price, item.broker_status,
                "MARKET" if item.price_type == "MKT" else None)

        deals = {}
        dated_trades = {deal_echo_key(o) for o, _, _ in records if o.market_fill_id}
        for row in records:
            item = row[0]
            if item.kind == "DEAL":
                if not item.market_fill_id and deal_echo_key(item) in dated_trades:
                    # Preserve the order-level echo in the order facts. It
                    # cannot identify one of several exchange executions.
                    continue
                deals.setdefault(item.fill_key, []).append(row)
        known_total = 0
        conflict = identity_conflict
        for fill_id, rows in deals.items():
            first = rows[0][0]
            same = not identity_conflict and not any(o.order_sequence_only for o, _, _ in rows) and first.quantity is not None and first.quantity > 0 and decimal(first.price) > 0 and all(
                       (o.quantity, decimal(o.price), o.source_time, o.symbol, o.action, o.condition, o.lot) ==
                       (first.quantity, decimal(first.price), first.source_time, first.symbol, first.action,
                        first.condition, first.lot) for o, _, _ in rows)
            conflict |= not same
            if same:
                known_total += first.quantity * unit
            report_parts = {(o.quantity, o.price, o.source_time) for o, _, _ in rows if
                            o.source in {"Account.ExecReport", "Order.ExecReport"} and o.quantity is not None}
            fills.append(BrokerFill(key, fill_id, execution_id, ownership, space, first.symbol, first.action,
                first.condition, first.lot, first.quantity * unit if same else None,
                first.price if same else None, "KNOWN" if same else "UNKNOWN", tuple(fact(row) for row in rows),
                sum(q * unit for q, _, _ in report_parts) if report_parts and not identity_conflict else None,
                "MARKET_EXECUTION_NUMBER" if first.market_fill_id else "ORDER_SEQUENCE"))
        snapshots = [o for o, _, _ in records if o.kind == "SNAPSHOT"]
        order_facts = [o for o, _, _ in records if o.kind in {"ACCEPTED", "PENDING", "REJECTED", "SNAPSHOT"}]
        latest = (order_facts or [records[-1][0]])[-1]
        last = records[-1][0]
        # A Deal-only observation can identify an order, but not its total size.
        quantity = latest.quantity * unit if order_facts and not conflict else None
        orders.append(BrokerOrder(key, execution_id, ownership, space, latest.symbol, latest.action,
            latest.condition, latest.lot, quantity, None if latest.price_type == "MKT" else latest.price,
            snapshots[-1].broker_status if snapshots else last.kind,
            owned["state"] if owned else None, None if conflict else known_total,
            batch.fill_history_complete, "UNKNOWN" if conflict else "PARTIAL", tuple(fact(row) for row in records),
            "MARKET" if latest.price_type == "MKT" else None))
    for key in sorted(batch.cached_keys - grouped.keys(), key=lambda k: (k.trade_date, k.order_id)):
        # The cache can expose an ID without a dated/status-bearing snapshot.
        # Keep that fact visible, without inventing event time, size or fills.
        owned = managed.get(key)
        orders.append(BrokerOrder(key, owned["execution_id"] if owned else None,
            "MANAGED" if owned else "EXTERNAL", owned["space_id"] if owned else "USER_SPACE",
            None, None, None, None, None, None, None, owned["state"] if owned else None,
            None, False, "UNKNOWN", ()))
    inv = inventory_projection(inventory, error=inventory_error)
    quality = "PARTIAL" if inventory is not None or any(s.status != "UNAVAILABLE" and
        s.source != "Journal.BROKER_OBSERVATION" for s in batch.sources) else "UNKNOWN"
    return BrokerReadback("omi.execution-desk.v1", trade_date, generation, queried_at, received_at,
        quality, batch.sources, tuple(reviews), tuple(orders), tuple(fills), batch.fill_history_complete,
        inv, tuple({"source": d.source, "row_index": d.row_index, "reason": d.reason,
                    "trade_date": d.trade_date, "fields": d.fields} for d in batch.diagnostics),
        batch.invalid_trade_count, tuple(unallocated.values()))
