"""Project the Native account receipt without borrowing strategy inventory or quote clocks."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from itertools import chain
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.db.models import PortfolioHolding, PortfolioReceipt
from app.portfolio import service
from app.portfolio.receipts import encode, iso, utc, write_once

_SIDES = {"cash": "long", "margin": "long", "short_selling": "short"}
_TRANSIENT = {"subscriptions", "ticks", "quote_transport", "session_connected", "session_current",
              "environment", "loaded_source"}


def _input(db, snapshot):
    unavailable = (snapshot.get("status") == "unavailable" or snapshot.get("session_connected") is False
                   or snapshot.get("session_current") is False or not snapshot.get("snapshot_id"))
    if unavailable:
        payload = {key: snapshot.get(key) for key in (
            "account_ref", "startup_id", "session_generation", "snapshot_id", "acquisition_id",
            "reason_code", "reason_codes", "session_current", "session_connected", "received_at",
            "acquisition_started_at", "evidence",
        )}
        payload["status"] = "unavailable"
        last = db.query(PortfolioReceipt.revision).filter_by(
            market="tw", observation_accepted=True
        ).order_by(PortfolioReceipt.revision.desc()).first()
        payload["last_success_revision"] = last[0] if last else None
        return "unavailable:" + hashlib.sha256(encode(payload).encode()).hexdigest(), payload
    return "native:" + str(snapshot["snapshot_id"]), {
        k: v for k, v in snapshot.items() if k not in _TRANSIENT
    }


def snapshot_projected(db: Session, snapshot: dict) -> bool:
    operation_id, payload = _input(db, snapshot)
    existing = db.query(PortfolioReceipt.evidence_json).filter_by(operation_id=operation_id).scalar()
    return existing == encode(payload)


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return utc(dt) if dt.tzinfo else None
    except ValueError:
        return None


def _ordered(previous, current):
    if current["startup_id"] == previous["startup_id"]:
        return (current["session_generation"] >= previous["session_generation"]
                and (current["session_generation"], current["snapshot_seq"]) >
                (previous["session_generation"], previous["snapshot_seq"])
                and _timestamp(current["acquisition_started_at"]) >= _timestamp(previous["acquisition_started_at"]))
    old, new = (_timestamp(item.get("startup_started_at")) for item in (previous, current))
    return bool(old and new and new > old and
                _timestamp(current["acquisition_started_at"]) > _timestamp(previous["acquisition_started_at"]))


def _valid_header(payload):
    start = _timestamp(payload.get("acquisition_started_at"))
    end = _timestamp(payload.get("received_at"))
    if "inventory_sum_received_at" in payload:
        received = _timestamp(payload["inventory_sum_received_at"])
        if not (start and received and end and start <= received <= end):
            return False
    return (
        payload.get("contract_version") == "omi.native.inventory.v1"
        and payload.get("market") == "tw" and payload.get("source") == "Account.InventorySum(B)"
        and payload.get("requested_ftype") == "B" and payload.get("account_ref") not in (None, "", "unbound", "SELECTED")
        and payload.get("status") in ("partial", "available", "complete", "empty")
        and bool(payload.get("startup_id")) and isinstance(payload.get("positions"), list)
        and all(type(payload.get(k)) is int and payload[k] >= 0 for k in ("session_generation", "snapshot_seq"))
        and start and end and end >= start
    )


def _group(rows, account, snapshot):
    groups = {}
    errors = []
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("symbol"), str) or not item["symbol"].strip():
            errors.append("INVALID_POSITION_IDENTITY")
            continue
        key = service.normalize_symbol("tw", item["symbol"]), item.get("position_type")
        if key[1] not in _SIDES:
            errors.append("INVALID_POSITION_TYPE")
            continue
        groups.setdefault(key, []).append(item)
    qualified, unresolved = {}, {}
    for key, items in groups.items():
        first = items[0]
        valid = (first.get("account_verified") is True and first.get("account_ref", account) == account
                 and first.get("market") == "tw" and first.get("side") == _SIDES[key[1]]
                 and first.get("quantity_verified") is True and first.get("quantity_unit") == "SHARES")
        consistent = all(item == first for item in items)
        if (consistent and key[1] in ("margin", "short_selling")
                and first.get("account_verified") is True and first.get("account_ref", account) == account
                and first.get("market") == "tw" and first.get("side") == _SIDES[key[1]]
                and first.get("reported_quantity_verified") is True
                and "CREDIT_QUANTITY_UNIT_UNVERIFIED" in (first.get("reason_codes") or [])
                and type(first.get("reported_quantity")) is int and first["reported_quantity"] > 0):
            unresolved[key] = dict(symbol=key[0], position_type=key[1], side=_SIDES[key[1]],
                quantity=None, quantity_unit=None, reported_quantity=first["reported_quantity"],
                quantity_basis=first.get("quantity_basis"), lot_size=first.get("lot_size"),
                reason_codes=first["reason_codes"], snapshot_id=snapshot["snapshot_id"],
                received_at=snapshot.get("inventory_sum_received_at") or snapshot["received_at"],
                source_as_of=snapshot.get("source_as_of"))
            errors.append(f"{key[0]}/{key[1]}:CREDIT_QUANTITY_UNIT_UNVERIFIED")
            continue
        if not valid or not consistent:
            errors.append(f"{key[0]}/{key[1]}:UNVERIFIED_OR_CONFLICTING_ROW")
            continue
        try:
            qty = service.numeric(first.get("quantity"), whole=True, allow_zero=True)
        except service.PortfolioError:
            errors.append(f"{key[0]}/{key[1]}:INVALID_QUANTITY")
            continue
        cost = None
        if qty and first.get("average_cost") is not None and first.get("cost_basis"):
            try:
                service.numeric(first["average_cost"])
                cost = service.numeric(Decimal(str(first["average_cost"])) * Decimal(qty))
            except service.PortfolioError:
                errors.append(f"{key[0]}/{key[1]}:INVALID_COST")
        qualified[key] = dict(quantity=int(qty), quantity_unit="SHARES", cost_amount=cost,
                              received_at=first.get("subtotal_received_at") or snapshot.get("inventory_sum_received_at") or snapshot["received_at"],
                              quantity_basis=first.get("quantity_basis"), supporting_fill_ids=first.get("supporting_fill_ids", []),
                              cost_basis=first.get("cost_basis") if cost else None,
                              reason_codes=first.get("reason_codes", []))
    _resolve_credit_subtotals(snapshot, qualified, errors, unresolved)
    return qualified, errors, unresolved


def _subtotal_cost(report, item):
    """Use only the verified subtotal's per-share cost, never collateral or reported PnL."""
    fields = item["fields"]
    expected = ("STOCK", "OTYPE", "RQTY", "CURRENCY", "PRICE_RATE", "PRICE")
    matches = [
        row for packet in report.get("packets", []) if packet.get("success") is True
        for section in ("Detail1", "Detail2", "Detail3") for row in packet.get(section) or []
        if row.get("account_verified") is True
        and all(row.get("fields", {}).get(k) == fields.get(k) for k in expected)
    ]
    if len(matches) != 1 or fields.get("CURRENCY") != "TWD" or not item["quantity_shares"]:
        return None
    try:
        if service.numeric(fields.get("PRICE_RATE")) != 1:
            return None
        service.numeric(fields.get("PRICE"))
        return service.numeric(Decimal(str(fields["PRICE"])) * item["quantity_shares"])
    except service.PortfolioError:
        return None


def _resolve_credit_subtotals(snapshot, qualified, errors, unresolved):
    """4316 M/M1 subtotal RQTY is in shares. D/D1 may omit lots and cannot be summed."""
    subtotals = {}
    for report in snapshot.get("inventory_cross_check") or []:
        mode = report.get("requested_ftype")
        if (mode not in ("M", "M1") or report.get("source") != f"Account.Inventory({mode})"
                or report.get("bound") is not True or report.get("status") not in ("partial", "available", "complete")
                or not snapshot.get("trade_date")
                or any(report.get(k) != snapshot[k] for k in ("trade_date", "account_ref", "session_generation"))):
            continue
        start, end = (_timestamp(report.get(k)) for k in ("acquisition_started_at", "received_at"))
        if not start or not end or not (
            _timestamp(snapshot["acquisition_started_at"]) <= start <= end <= _timestamp(snapshot["received_at"])
        ):
            continue
        if "inventory_sum_received_at" in snapshot and _timestamp(snapshot["inventory_sum_received_at"]) > start:
            continue
        for item in report.get("rows", []):
            key = item.get("symbol"), item.get("position_type")
            if key[0] and key[1] in ("margin", "short_selling"):
                subtotals.setdefault(key, []).append((report, item))

    for key, candidates in subtotals.items():
        codes = set()
        quantities = set()
        invalid = False
        for report, item in candidates:
            mode = report["requested_ftype"]
            fields = item.get("fields") or {}
            qty = item.get("quantity_shares")
            if (mode in codes or item.get("qualified") is not True or item.get("account_verified") is not True
                    or item.get("quantity_basis") != "Inventory.RQTY" or item.get("quantity_unit") != "SHARES"
                    or type(qty) is not int or qty < 0 or fields.get("STOCK") != key[0]
                    or fields.get("OTYPE") != ("4" if key[1] == "short_selling" else "3")
                    or not str(fields.get("RQTY", "")).isdigit() or int(fields["RQTY"]) != qty):
                invalid = True
                break
            codes.add(mode)
            quantities.add(qty)
        qty = next(iter(quantities)) if len(quantities) == 1 else None
        ambiguous = (invalid or qty is None or (key in unresolved and qty == 0)
                     or (key in qualified and qualified[key]["quantity"] != qty))
        if ambiguous:
            # A conflicting zero must not close an existing position.
            qualified.pop(key, None)
            errors.append(f"{key[0]}/{key[1]}:CREDIT_SUBTOTAL_UNRESOLVED")
            continue
        report, item = max(candidates, key=lambda pair: _timestamp(pair[0]["received_at"]))
        costs = {_subtotal_cost(r, i) for r, i in candidates}
        cost = next(iter(costs)) if len(costs) == 1 else None
        prior = unresolved.pop(key, {})
        if prior:
            errors.remove(f"{key[0]}/{key[1]}:CREDIT_QUANTITY_UNIT_UNVERIFIED")
        qualified[key] = dict(
            quantity=qty, quantity_unit="SHARES", quantity_basis="Inventory.RQTY",
            source=report["source"], received_at=report["received_at"], source_as_of=report.get("source_as_of"),
            account_basis=item.get("account_basis", "SELECTED_SESSION"), packet_correlation=report.get("packet_correlation"),
            row_account_echo=item.get("row_account_echo"),
            snapshot_id=snapshot["snapshot_id"], reported_quantity=prior.get("reported_quantity"),
            reported_basis=prior.get("quantity_basis"), reported_at=prior.get("received_at"),
            lot_size=prior.get("lot_size"), cost_amount=cost, cost_basis="Inventory.PRICE" if cost else None,
            cost_price=item["fields"].get("PRICE") if cost else None,
            reason_codes=prior.get("reason_codes", []) + (["CREDIT_COST_UNVERIFIED"] if qty and not cost else []),
        )


def _latest_accepted(db, receipt):
    return db.query(PortfolioReceipt).filter(
        PortfolioReceipt.market == "tw", PortfolioReceipt.account_ref == receipt.account_ref,
        PortfolioReceipt.kind == "inventory", PortfolioReceipt.revision < receipt.revision,
        PortfolioReceipt.observation_accepted.is_(True),
    ).order_by(PortfolioReceipt.revision.desc()).first()


def _matching_fills(db, row, observed, receipt, snapshot, corrected_at):
    """Require later, account-bound executions whose net change agrees with a fresh broker row."""
    if not corrected_at or row.quantity == observed["quantity"]:
        return []
    prior = db.query(PortfolioReceipt.evidence_json).filter(
        PortfolioReceipt.account_ref == receipt.account_ref, PortfolioReceipt.market == "tw",
        PortfolioReceipt.observation_accepted.is_(True),
        or_(func.json_array_length(PortfolioReceipt.evidence_json, "$.fill_evidence") > 0,
            func.json_array_length(PortfolioReceipt.evidence_json, "$.fill_issues") > 0,
            PortfolioReceipt.evidence_json.contains('"FILL_')),
        PortfolioReceipt.recorded_at >= corrected_at, PortfolioReceipt.revision < receipt.revision,
    ).order_by(PortfolioReceipt.revision)
    fills = {}
    correction_day = corrected_at.astimezone(ZoneInfo("Asia/Taipei")).date().isoformat()

    def relevant(records):
        # A rejected report invalidates earlier evidence for this key and day.
        # A clean reread can supply it again. Other issuers remain independent.
        by_day = {}
        for record in records:
            issues = record.get("fill_issues") or []
            unscoped = {code for code in record.get("fill_reason_codes") or [] if code.startswith("FILL_")}
            unscoped.difference_update(issue.get("reason_code") for issue in issues)
            affected = unscoped | {
                issue.get("reason_code") for issue in issues
                if issue.get("symbol") in (None, row.symbol)
                and issue.get("position_type") in (None, row.position_type)
            }
            # Missing or unverified reports cannot retract a previously
            # identified execution. Only an actual contradictory identity
            # invalidates earlier witnesses for this key and report date.
            if "FILL_IDENTITY_CONFLICT" in affected and record.get("trade_date"):
                by_day.pop(record["trade_date"], None)
            if any(str(code).startswith("FILL_") for code in affected):
                continue
            for fill in record.get("fill_evidence") or []:
                if (fill.get("account_ref") == row.account_ref and fill.get("symbol") == row.symbol
                        and fill.get("position_type") == row.position_type
                        and fill.get("session_generation") == record.get("session_generation")):
                    by_day.setdefault(fill.get("trade_date"), []).append(fill)
        return chain.from_iterable(by_day.values())

    records = (json.loads(value) for (value,) in prior)
    for fill in relevant(chain(records, [snapshot])):
        day = fill.get("trade_date") or ""
        execution = _timestamp(fill.get("execution_at"))
        if day < correction_day or (day == correction_day and (not execution or execution <= corrected_at)):
            continue
        reported = _timestamp(fill.get("report_at"))
        qty = fill.get("quantity_shares")
        key = fill.get("fill_id")
        if (not key or fill.get("source") not in ("Order.ExecReport", "Account.ExecReport")
                or not reported or reported > _timestamp(snapshot["acquisition_started_at"])
                or reported.astimezone(ZoneInfo("Asia/Taipei")).date().isoformat() != day
                or (execution and execution > reported)
                or fill.get("quantity_unit") != "SHARES" or type(qty) is not int or qty <= 0
                or fill.get("action") not in ("Buy", "Sell")):
            return []
        adds = fill["action"] == ("Sell" if row.side == "short" else "Buy")
        delta = qty if adds else -qty
        if fills.setdefault(key, delta) != delta:
            return []
    return sorted(fills) if row.quantity + sum(fills.values()) == observed["quantity"] else []


def _merge(db, row, observed, receipt, snapshot, corrected_at):
    evidence = json.loads(row.evidence_json or "{}")
    manual = set(evidence.get("manual_fields", []))
    received = _timestamp(observed.get("received_at") or snapshot["received_at"])
    source_time = _timestamp(observed.get("source_as_of", snapshot.get("source_as_of")))
    # A bound broker clock can prove a later state. A new local receipt ID cannot.
    later = (snapshot.get("source_as_of_verified") is True and source_time is not None
             and corrected_at is not None and corrected_at < source_time <= received)
    # Once a manual close has been observed as zero, the field agrees. A
    # later nonzero packet still needs ordering evidence to prove reopening.
    if evidence.get("closure_barrier") and observed["quantity"]:
        manual.add("quantity")
    started = _timestamp(snapshot.get("acquisition_started_at"))
    acquired = (corrected_at and started and corrected_at < started <= received
                and snapshot.get("session_current") is not False and snapshot.get("trade_date")
                and snapshot.get("inventory_sum_received_at") and not source_time)
    if acquired and "quantity" in manual:
        manual.discard("quantity")
        evidence.pop("closure_barrier", None)
        evidence["quantity_handoff"] = {"basis": "ORDERED_BOUND_ACQUISITION",
            "snapshot_id": snapshot["snapshot_id"], "previous_quantity": row.quantity,
            "corrected_at": iso(corrected_at)}
    if later:
        evidence.pop("closure_barrier", None)
        manual.clear()
        evidence["handoff_source_as_of"] = iso(source_time)
    elif "quantity" in manual:
        fills = _matching_fills(db, row, observed, receipt, snapshot, corrected_at)
        if fills:
            manual.clear()
            evidence.pop("closure_barrier", None)
            evidence["handoff_fill_ids"] = fills
    if "quantity" in manual and row.quantity == observed["quantity"]:
        if not row.quantity:
            evidence["closure_barrier"] = True
        manual.remove("quantity")
    quantity_conflict = "quantity" in manual
    if not quantity_conflict:
        changed = row.quantity != observed["quantity"]
        row.quantity = observed["quantity"]
        row.is_active = row.quantity > 0
        if (changed and not acquired) or row.cost_amount is None or observed["cost_amount"] == row.cost_amount:
            manual.discard("cost_amount")
        if "cost_amount" not in manual:
            row.cost_amount = observed["cost_amount"]
            evidence["cost_basis"] = observed["cost_basis"]
        row.source = "kgi_native"
        row.source_updated_at = source_time or received
        row.confirmed_at = received
    conflict = quantity_conflict or ("cost_amount" in manual and observed["cost_amount"] is not None)
    if observed.get("quantity_basis") == "Inventory.RQTY" and row.position_type != "cash":
        evidence["last_verified_subtotal"] = observed
    evidence.update(snapshot_id=snapshot["snapshot_id"], broker_observation=observed,
                    manual_fields=sorted(manual), source_as_of=iso(source_time),
                    quantity_source=row.source, cost_source="manual" if "cost_amount" in manual else
                    ("kgi_native" if row.cost_amount is not None else None))
    row.observed_at = received
    row.reconciliation_status = "conflict" if conflict else "observed"
    row.revision = receipt.revision
    row.evidence_json = encode(evidence)
    return conflict


def apply_native_snapshot(db: Session, snapshot: dict[str, Any]) -> dict:
    operation, payload = _input(db, snapshot)
    account = str(payload.get("account_ref") or "unbound")

    def apply(receipt):
        result = dict(market="tw", source="kgi_native", account_ref=account, revision=receipt.revision,
                      snapshot_id=payload.get("snapshot_id"), source_updated_at=payload.get("received_at"),
                      received_at=payload.get("received_at"), source_as_of=payload.get("source_as_of"),
                      acquisition_started_at=payload.get("acquisition_started_at"),
                      status="unavailable", complete=False, observation_accepted=False,
                      updated_count=0, created_count=0, closed_count=0, unresolved_count=0,
                      warnings=list(payload.get("reason_codes") or []))
        if payload.get("reason_code"):
            result["warnings"].append(payload["reason_code"])
        if not _valid_header(payload):
            result["warnings"].append("INVENTORY_UNAVAILABLE_OR_INVALID")
        else:
            previous = _latest_accepted(db, receipt)
            if previous and not _ordered(json.loads(previous.evidence_json), payload):
                result.update(status="conflict", unresolved_count=1)
                result["warnings"].append("OUT_OF_ORDER_SNAPSHOT")
            else:
                _project(db, receipt, payload, result)
        db.flush()
        active = service.effective_holdings(db, market="tw", account_ref=account).all()
        result.update(holding_count=len(active), missing_cost_basis_count=sum(h.cost_amount is None for h in active))
        return result

    return write_once(db, operation_id=operation, kind="inventory", market="tw",
                      account_ref=account, payload=payload, apply=apply)


def _project(db, receipt, payload, result):
    account = receipt.account_ref
    started = _timestamp(payload["acquisition_started_at"])
    scope = db.query(PortfolioReceipt).filter_by(
        kind="replace", market="tw", account_ref=account,
    ).order_by(PortfolioReceipt.revision.desc()).first()
    if scope and started <= utc(scope.recorded_at):
        result.update(status="conflict", unresolved_count=1)
        result["warnings"].append("OBSERVATION_PREDATES_REPLACEMENT")
        return
    existing = {(h.symbol, h.position_type): h for h in
                service.effective_holdings(db, market="tw", account_ref=account, is_active=None)}
    qualified, errors, unresolved = _group(payload["positions"], account, payload)
    result["unresolved_observations"] = list(unresolved.values())
    # The SDK quiet period is not a watermark. Only an explicitly scoped,
    # independently qualified completeness signal can authorize removal by omission.
    complete = (payload.get("complete") is True and payload.get("scope_complete_verified") is True
                and payload["status"] in ("complete", "available", "empty") and not errors)
    result["warnings"].extend(errors)
    result["unresolved_count"] = len(errors)
    result.update(complete=complete, observation_accepted=True)
    receipt.observation_accepted = True
    for key, row in existing.items():
        if key in unresolved:
            correction = _timestamp(json.loads(row.evidence_json or "{}").get("corrected_at"))
            if not correction or started > correction:
                service.remember(receipt, row)
                service.record_unit_conflict(row, unresolved[key], receipt.revision)
                result["warnings"].append(f"{row.symbol}/{row.position_type}:QUANTITY_UNIT_CONFLICT")
            continue
        if key in qualified or not row.is_active:
            continue
        evidence = json.loads(row.evidence_json or "{}")
        if complete and row.source == "kgi_native" and not evidence.get("manual_fields"):
            qualified[key] = dict(quantity=0, cost_amount=None, cost_basis=None,
                                  reason_codes=["VERIFIED_COMPLETE_SCOPE_ABSENCE"])
        elif (row.reconciliation_status not in ("not_observed", "conflict")
              and (not evidence.get("corrected_at") or started > _timestamp(evidence["corrected_at"]))):
            service.remember(receipt, row)
            row.reconciliation_status = "not_observed"
            row.revision = receipt.revision
    for (symbol, kind), observed in qualified.items():
        row = existing.get((symbol, kind))
        if row is None:
            if not observed["quantity"]:
                continue
            _, name = service._symbol_master_record(db, "tw", symbol)
            row = PortfolioHolding(market="tw", account_ref=account, symbol=symbol, symbol_name=name,
                                   position_type=kind, side=_SIDES[kind], currency="TWD",
                                   is_active=False, quantity=0, source="kgi_native")
            if scope:
                # A previously omitted identity is covered by the user's complete list.
                row.source = "manual"
                row.confirmed_at = row.source_updated_at = scope.recorded_at
                row.evidence_json = encode(dict(manual_fields=["quantity"], corrected_at=iso(scope.recorded_at),
                                                correction_revision=scope.revision))
            db.add(row)
        else:
            service.remember(receipt, row)
        evidence = json.loads(row.evidence_json or "{}")
        corrected = _timestamp(evidence.get("corrected_at"))
        if corrected and started <= corrected:
            result["warnings"].append(f"{symbol}/{kind}:OBSERVATION_PREDATES_CORRECTION")
            result["unresolved_count"] += 1
            continue
        active = row.is_active
        if _merge(db, row, observed, receipt, payload, corrected):
            result["warnings"].append(f"{symbol}/{kind}:MANUAL_BROKER_CONFLICT")
            result["unresolved_count"] += 1
        if active and not row.is_active:
            result["closed_count"] += 1
        if not active and row.is_active:
            result["created_count"] += 1
        result["updated_count"] += 1
    if result["unresolved_count"]:
        result["status"] = "conflict" if any("CONFLICT" in w for w in result["warnings"]) else "partial"
    elif not complete:
        result["status"] = "partial"
    else:
        result["status"] = "applied" if result["updated_count"] else "no_change"
