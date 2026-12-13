"""Sanitized inventory evidence and observation-only quote demand."""

from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
import json
import marshal
from pathlib import Path
import re
import sys

from .contracts import digest


_CATEGORIES = (("cash", "0", "long"), ("margin", "3", "long"), ("short_selling", "4", "short"))
_FIELDS = {"Symbol", "QUNIT", "RLPRICE", "ASSET", "ASSET_REAL", "NETPL", "NETPL_TWD", "CURRENCY"} | {
    name + suffix for name in ("NETQTY", "SALEQTY", "AORDQTY", "ORI_PRICE", "ORI_GPRICE", "AVG_PRICE",
                               "R_QTY", "I_MATQTY", "O_MATQTY", "I_ORDQTY", "O_ORDQTY")
    for suffix in ("0", "9", "3", "4")
}
_SYMBOL = re.compile(r"[A-Z0-9]+")
_DETAIL_FIELDS = {"STOCK", "OTYPE", "TDATE", "EDATE", "QTY", "QTY0", "QUNIT", "RQTY", "PRICE",
                  "ORI_PRICE", "PRICE_RATE", "RLPRICE", "ADJPRICE", "ASSET", "ASSETREAL", "COST",
                  "CRDBAMT", "CRSFAMT", "CRDBAMT0", "CRSFAMT0", "NETPL", "NETPL_TWD", "CURRENCY"}
_IDENTITY = {"Account", "BrokerID", "BrokerId"}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def selected_account_ref(broker, account):
    if not account:
        return None
    identity = json.dumps([broker, account], separators=(",", ":")).encode()
    return "kgi-tw-" + sha256(identity).hexdigest()


def sdk_identity(query):
    function = getattr(query, "__func__", query)
    return _method_identity(getattr(function, "__module__", None), getattr(function, "__code__", None))


@lru_cache
def _method_identity(module, code):
    installed = None
    relative_path = file_hash = None
    package = getattr(sys.modules.get("kgisuperpy"), "__file__", None)
    if package and str(module).startswith("kgisuperpy."):
        try:
            metadata = list(Path(package).parent.parent.glob("kgisuperpy-*.dist-info"))
            if len(metadata) == 1:
                installed = metadata[0].name.removeprefix("kgisuperpy-").removesuffix(".dist-info")
            if code:
                path = Path(code.co_filename).resolve()
                relative_path = path.relative_to(Path(package).resolve().parent).as_posix()
                file_hash = sha256(path.read_bytes()).hexdigest()
        except (OSError, ValueError):
            pass
    return {"module": module, "distribution_version": installed,
            "package_relative_path": relative_path, "source_file_sha256": file_hash,
            "loaded_method_sha256": sha256(marshal.dumps(code)).hexdigest() if code else None}


def inventory_request_evidence(query, mode):
    transport = getattr(getattr(getattr(query, "__self__", None), "_Order", None), "RetrieveWsInventorySum", None)
    return {"requested_ftype": mode, "argument_position": 1, "sdk": sdk_identity(query),
            "retrieve_method": sdk_identity(transport) if callable(transport) else None,
            "wire_ftype_verified": False, "broker_echo_verified": False}


def _cell(key, value):
    if value is None:
        return None
    text = str(value)
    if key in ("Symbol", "STOCK", "CURRENCY", "OTYPE"):
        return text if _SYMBOL.fullmatch(text) else None
    if key in ("TDATE", "EDATE") and re.fullmatch(r"[0-9./-]+", text):
        return text
    # A malformed numeric cell can contain a free-form SDK diagnostic.
    if text in ("", "NaN", "nan", "None", "<NA>") or _NUMBER.fullmatch(text.strip()):
        return text
    return "INVALID"


def _scoped_row(row, account, broker, allowed=_FIELDS):
    present = sorted(set(row) & _IDENTITY)
    verified = all(row[key] == account if key == "Account" else str(row[key]) == broker for key in present)
    fields = {key: _cell(key, row[key]) for key in sorted(allowed.intersection(row))}
    return {"identity_fields_present": present, "account_verified": bool(verified), "fields": fields,
            "field_types": {key: type(row[key]).__name__ for key in fields}}


def _number(value, *, shares=False):
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite() or number < 0:
        return None
    if shares:
        return int(number) if number == number.to_integral_value() else None
    return str(number) if number > 0 else None


def _position(row, category, suffix, side):
    raw = row["fields"]
    reasons = []
    quantity = _number(raw.get("NETQTY" + suffix), shares=True)
    positive = bool(quantity)
    odd = None
    if category == "cash":
        odd = _number(raw.get("NETQTY9"), shares=True)
        positive = positive or bool(odd)
        if quantity and odd:
            reasons.append("CASH_ODD_OVERLAP_UNKNOWN")
            quantity = None
        elif quantity is None or odd is None:
            quantity = None
        elif odd:
            quantity = odd
    if quantity is None:
        reasons.append("QUANTITY_UNRESOLVED")
    if not row["account_verified"]:
        reasons.append("INVENTORY_ACCOUNT_MISMATCH")
    basis = "AVG_PRICE" + suffix
    cost = _number(raw.get(basis))
    if odd:
        cost = None
    if positive and cost is None:
        reasons.append("COST_UNKNOWN")
    return {"symbol": raw["Symbol"], "market": "tw", "position_type": category, "side": side,
            "quantity": quantity, "quantity_unit": "SHARES", "quantity_basis": "InventorySum.FType=B",
            "lot_size": _number(raw.get("QUNIT"), shares=True),
            "average_cost": cost, "cost_basis": basis if cost else None,
            "account_verified": row["account_verified"], "quantity_verified": row["account_verified"] and quantity is not None,
            "positive_observed": row["account_verified"] and positive,
            "odd_lot_only": bool(odd) and quantity == odd,
            "reason_codes": reasons, "raw": raw}


def inventory_evidence(rows, columns, packets, *, broker, account, bound, mode="B"):
    """Only the returned frame contributes positions. The uncorrelated SDK buffer is evidence."""
    frame = [_scoped_row(row, account, broker) for row in rows]
    evidence = {"frame_columns": sorted(set(columns) & (_FIELDS | _IDENTITY)),
                "frame_rows": frame, "packets": [], "packet_correlation": "unverified"}
    reasons = ["SDK_BATCH_COMPLETENESS_UNAVAILABLE", "SOURCE_AS_OF_UNKNOWN"]
    packet_rows = []
    if packets is None:
        reasons.append("SDK_BUFFER_UNAVAILABLE")
    else:
        for packet in packets:
            details = packet.get("Detail") if isinstance(packet, dict) else None
            successful = isinstance(packet, dict) and packet.get("Code") == "MS0000"
            scoped = _scoped_row(packet, account, broker, set()) if isinstance(packet, dict) else {}
            items = [_scoped_row(row, account, broker) for row in details if isinstance(row, dict)] if isinstance(details, list) else []
            if not successful or not isinstance(details, list) or len(items) != len(details):
                reasons.append("SDK_PACKET_INVALID")
            packet_rows.extend((successful and scoped["account_verified"], item) for item in items)
            evidence["packets"].append({**scoped, "success": successful, "rows": items})
        if len(packet_rows) != len(frame):
            reasons.append("SDK_PACKET_FRAME_ROW_COUNT_MISMATCH")
    if not bound:
        reasons.append("INVENTORY_SESSION_SCOPE_UNVERIFIED")
    grouped = {}
    for index, row in enumerate(frame):
        symbol = row["fields"].get("Symbol")
        if not symbol:
            reasons.append("INVENTORY_SYMBOL_INVALID")
            continue
        success, packet = packet_rows[index] if index < len(packet_rows) else (False, None)
        for category, suffix, side in _CATEGORIES:
            item = _position(row, category, suffix, side)
            if not bound:
                item.update(account_verified=False, quantity_verified=False, positive_observed=False)
                item["reason_codes"].append("INVENTORY_SESSION_SCOPE_UNVERIFIED")
            if packets is not None:
                keys = ("NETQTY0", "NETQTY9") if category == "cash" else ("NETQTY" + suffix,)
                if not success or not packet["account_verified"] or packet["fields"].get("Symbol") != symbol:
                    item.update(account_verified=False, positive_observed=False, quantity_verified=False)
                    item["reason_codes"].append("SDK_PACKET_SCOPE_UNVERIFIED")
                elif any(_number(packet["fields"].get(k), shares=True)
                         != _number(row["fields"].get(k), shares=True) for k in keys):
                    item.update(quantity_verified=False)
                    item["reason_codes"].append("SDK_PACKET_FRAME_QUANTITY_MISMATCH")
                if packet and item["average_cost"] != _number(packet["fields"].get("AVG_PRICE" + suffix)) and not (
                        category == "cash" and _number(row["fields"].get("NETQTY9"), shares=True)):
                    item.update(average_cost=None, cost_basis=None)
                    item["reason_codes"].append("SDK_PACKET_FRAME_COST_MISMATCH")
            item["lot_size_verified"] = bool(packet and success and item["quantity_verified"]
                                             and item["lot_size"] and item["lot_size"] ==
                                             _number(packet["fields"].get("QUNIT"), shares=True))
            grouped.setdefault((symbol, category), []).append(item)
    positions = []
    for same in grouped.values():
        item = same[0]
        if len(same) > 1:
            item["lot_size_verified"] = all(p["lot_size_verified"] and p["lot_size"] == item["lot_size"]
                                             for p in same)
            item["positive_observed"] = any(p["positive_observed"] for p in same)
            item["account_verified"] = all(p["account_verified"] for p in same)
            if not all(p["quantity_verified"] and p["quantity"] == item["quantity"] for p in same):
                item.update(quantity=None, quantity_verified=False)
                item["reason_codes"].append("INVENTORY_DUPLICATE_CONFLICT")
            if any(p["average_cost"] != item["average_cost"] for p in same):
                item.update(average_cost=None, cost_basis=None)
                item["reason_codes"].append("INVENTORY_COST_CONFLICT")
        item.update(reported_quantity=item["quantity"], reported_quantity_verified=item["quantity_verified"],
                    quantity_basis=f"InventorySum.FType={mode}")
        # The public A/B convention is generic, but the installed 4310 transport
        # documents it specifically for cash. A positive credit balance has no
        # verified share scale. Explicit zero is invariant under either scale.
        credit = item["position_type"] != "cash"
        if credit and item["positive_observed"]:
            item["reason_codes"].append("CREDIT_QUANTITY_UNIT_UNVERIFIED")
        if mode == "A" or (credit and item["quantity"] != 0):
            item.update(quantity=None, quantity_verified=False, quantity_unit=None)
        positions.append(item)
    return positions, evidence, list(dict.fromkeys(reasons))


def resolve_cash_overlap(receipt):
    """Infer only a mirrored, entirely same-day odd balance with exact deals."""
    for row in receipt["positions"]:
        if (row["position_type"] != "cash" or not row["account_verified"]
                or set(row["reason_codes"]) - {"CASH_ODD_OVERLAP_UNKNOWN", "QUANTITY_UNRESOLVED", "COST_UNKNOWN"}
                or "CASH_ODD_OVERLAP_UNKNOWN" not in row["reason_codes"]):
            continue
        raw = row["raw"]
        qty = _number(raw.get("NETQTY0"), shares=True)
        if not qty or not all(_number(raw.get(field + suffix), shares=True) == expected
                for suffix in ("0", "9") for field, expected in (
                    ("NETQTY", qty), ("R_QTY", 0), ("I_MATQTY", qty), ("O_MATQTY", 0))):
            continue
        fills = {}
        invalid = any(issue.get("symbol") == row["symbol"] for issue in receipt["fill_issues"])
        for fill in receipt["fill_evidence"]:
            if fill["symbol"] != row["symbol"] or fill["position_type"] != "cash":
                continue
            identity = fill["fill_id"]
            if (not identity or fills.setdefault(identity, fill) != fill
                    or any(fill[k] != receipt[k] for k in ("account_ref", "trade_date", "session_generation"))
                    or fill["lot"] not in ("Odd", "Odd_AfterMarket") or fill["action"] != "Buy"
                    or fill["quantity_unit"] != "SHARES"
                    or datetime.fromisoformat(fill["report_at"]) > datetime.fromisoformat(receipt["acquisition_started_at"])):
                invalid = True
        if invalid or sum(f["quantity_shares"] for f in fills.values()) != qty:
            continue
        cost = _number(raw.get("AVG_PRICE0"))
        row.update(quantity=qty, quantity_verified=True, reported_quantity=qty, reported_quantity_verified=True,
                   odd_lot_only=True, average_cost=cost, cost_basis="AVG_PRICE0" if cost else None,
                   quantity_basis="InventorySum.B+ExecReport.MIRRORED_ODD", supporting_fill_ids=sorted(fills),
                   reason_codes=["MIRRORED_ODD_INFERRED_FROM_DAY_BALANCES_AND_DEALS"])


def compare_inventory_lots(receipt, positions):
    """Keep a conditional lots interpretation separate from accepted shares."""
    by_key = {(p["symbol"], p["position_type"]): p for p in receipt["positions"]}
    for item in positions:
        other = by_key.get((item["symbol"], item["position_type"]))
        matched = bool(other and item["reported_quantity_verified"] and other["reported_quantity_verified"]
                       and item["lot_size_verified"] and other["lot_size_verified"]
                       and item["lot_size"] == other["lot_size"])
        if not matched:
            item["reason_codes"].append("A_B_SCOPE_OR_UNIT_UNVERIFIED")
        if item["odd_lot_only"] or (other and other["odd_lot_only"]):
            matched = False
            item["reason_codes"].append("ODD_LOT_SCALE_UNVERIFIED")
        candidate = item["reported_quantity"] * item["lot_size"] if matched else None
        item.update(candidate_quantity_shares=candidate, candidate_basis="IF_REPORTED_IN_LOTS",
                    qualified=bool(matched and item["position_type"] == "cash"
                                   and other["quantity_verified"] and candidate == other["quantity"]))
        if matched and other["quantity_verified"] and candidate != other["quantity"]:
            item["reason_codes"].append("A_B_QUANTITY_MISMATCH")


def credit_inventory_evidence(rows, packets, *, broker, account, bound, mode):
    """4316 groups Detail1 across packets, then Detail2, then Detail3. Keep every line separate."""
    sections = ("Detail1", "Detail2", "Detail3")
    reasons = ["SDK_BATCH_COMPLETENESS_UNAVAILABLE", "SOURCE_AS_OF_UNKNOWN"]
    raw = []
    for packet in packets:
        packet = packet if isinstance(packet, dict) else {}
        code = str(packet.get("Code"))
        selected = {**_scoped_row(packet, account, broker, set()), "success": code == "MS0000",
                    "code": code if re.fullmatch(r"MS[0-9]{4}", code) else None, "null_sections": []}
        for section in sections:
            lines = packet.get(section)
            if section in packet and lines is None:
                selected["null_sections"].append(section)
                lines = []  # pd.DataFrame(None) is empty in the installed wrapper.
            selected[section] = [_scoped_row(r, account, broker, _DETAIL_FIELDS)
                                 for r in lines if isinstance(r, dict)] if isinstance(lines, list) else []
            if not isinstance(lines, list) or len(selected[section]) != len(lines):
                selected["success"] = False
        if not selected["success"]:
            reasons.append("SDK_PACKET_INVALID")
        raw.append(selected)
    ordered = [(index, section, item) for section in sections for index, packet in enumerate(raw)
               for item in packet[section]]
    if len(ordered) != len(rows):
        reasons.append("SDK_PACKET_FRAME_ROW_COUNT_MISMATCH")
    def key(fields):
        if mode in ("M1", "M"):
            return fields.get("STOCK"), fields.get("OTYPE")
        # Details can legitimately share an instrument and category. Identical
        # sanitized details cannot be distinguished without private order keys.
        return tuple(sorted(fields.items()))
    packet_counts = Counter(key(item["fields"]) for _, _, item in ordered)
    frames = [_scoped_row(row, account, broker, _DETAIL_FIELDS) for row in rows]
    frame_counts = Counter(key(frame["fields"]) for frame in frames)
    projected = []
    for i, frame in enumerate(frames):
        fields = frame["fields"]
        index, section, packet = ordered[i] if i < len(ordered) else (None, None, None)
        category = {"0": "cash", "3": "margin", "4": "short_selling"}.get(fields.get("OTYPE"))
        shares = _number(fields.get("RQTY"), shares=True)
        issues = []
        verified = bool(bound and packet and raw[index]["account_verified"]
                        and frame["account_verified"] and packet["account_verified"])
        if not verified:
            issues.append("INVENTORY_ACCOUNT_UNVERIFIED")
        if frame_counts[key(fields)] > 1 or packet_counts[key(fields)] > 1:
            issues.append("CREDIT_DUPLICATE_OR_INDISTINGUISHABLE")
        if packet is None or not raw[index]["success"]:
            issues.append("SDK_PACKET_INVALID")
        elif any(packet["fields"].get(k) != fields.get(k) for k in ("STOCK", "OTYPE")) or (
                _number(packet["fields"].get("RQTY"), shares=True) != shares):
            issues.append("SDK_PACKET_FRAME_POSITION_MISMATCH")
        if not fields.get("STOCK") or not category or shares is None:
            issues.append("CREDIT_POSITION_UNRESOLVED")
        echo = bool(packet and "Account" in packet["identity_fields_present"]
                    and "Account" in frame["identity_fields_present"])
        projected.append({**frame, "account_verified": verified, "symbol": fields.get("STOCK"),
                          "account_basis": ("SELECTED_SDK_SESSION_BINDING" if verified else "UNVERIFIED"),
                          "row_account_echo": echo,
                          "position_type": category, "quantity_shares": shares, "quantity_unit": "SHARES",
                          "quantity_basis": "Inventory.RQTY", "qualified": not issues, "reason_codes": issues,
                          "packet_index": index, "packet_section": section})
    return projected, raw, list(dict.fromkeys(reasons))


def _bound_inventory_subtotals(receipt, mode="M"):
    """Only unique, bound 4316 subtotals acquired within this exact snapshot."""
    unique = {}
    for report in receipt.get("inventory_cross_check", []):
        if (report["requested_ftype"] != mode or report["source"] != f"Account.Inventory({mode})"
                or not report["bound"] or report["status"] != "partial"
                or any(report[k] != receipt[k] for k in ("trade_date", "account_ref", "session_generation"))
                or not datetime.fromisoformat(receipt["inventory_sum_received_at"])
                <= datetime.fromisoformat(report["acquisition_started_at"])
                <= datetime.fromisoformat(report["received_at"])
                <= datetime.fromisoformat(receipt["received_at"])):
            continue
        for item in report["rows"]:
            key = item["symbol"], item["position_type"]
            if key in unique or not item["qualified"] or not item["account_verified"]:
                unique[key] = None
            else:
                unique[key] = (report, item)
    return {key: value for key, value in unique.items() if value}


def inventory_price_demands(receipt, previous):
    """An omission in an incomplete report retains a lower-priority, explicitly unconfirmed need."""
    needs = {}
    if previous and all(previous[key] == receipt[key] for key in ("account_ref", "session_generation", "trade_date")):
        for item in previous.get("price_demands", ()):
            needs[item["symbol"], item["position_type"]] = {**item, "reason": "last_observed"}
    observed = set()
    for row in receipt["positions"]:
        key = row["symbol"], row["position_type"]
        us = receipt.get("market") == "us"
        activity = us and row.get("same_day_buy_observed")
        if row["account_verified"] and (row["positive_observed"] or activity):
            if key in observed and not row["positive_observed"]:
                continue
            observed.add(key)
            # Keep the existing small-cash quote lane preference. This is
            # subscription routing only, never a conversion of reported units.
            small_cash = (not us and row["position_type"] == "cash" and row["quantity_verified"]
                          and 0 < row["quantity"] < (row["lot_size"] or 1000))
            needs[key] = {"symbol": row["symbol"], "position_type": row["position_type"],
                          "odd_lot": row["odd_lot_only"] or small_cash,
                          "reason": "actual_held" if row["positive_observed"] else "reported_buy",
                          "snapshot_id": receipt["snapshot_id"]}
        elif key not in observed and row["account_verified"] and row["quantity_verified"] and row["quantity"] == 0:
            needs.pop(key, None)
    # Observe later positive subtotals even if B omits or disputes them.
    # This does not create a position or resolve sellable quantity.
    for mode in ("M", "M1"):
        for key, (report, item) in _bound_inventory_subtotals(receipt, mode).items():
            if key in observed or not item["quantity_shares"] or (mode == "M1" and key[1] == "cash"):
                continue
            observed.add(key)
            unit = _number(item["fields"].get("QUNIT"), shares=True) or 1000
            needs[key] = {"symbol": key[0], "position_type": key[1],
                          "odd_lot": key[1] == "cash" and item["quantity_shares"] < unit,
                          "reason": "actual_held", "snapshot_id": receipt["snapshot_id"],
                          "source": report["source"]}
    return list(needs.values())


def us_monitor_receipt(*, account_id, generation, day, received_at, items, diagnostics, previous, error):
    """StockPositionReport has no as-of/completion guarantee or sellable quantity.

    A non-zero reported balance (including a negative balance) needs observation.
    A reported same-day purchase merits a quote even with a zero balance, but
    does not establish a holding. Neither input is an execution allocation.
    """
    ref = digest(["KGI", "US", account_id])
    receipt = {"market": "us", "source": "SubAccount.StockPositionReport", "account_ref": ref,
               "session_generation": generation, "trade_date": day, "received_at": received_at,
               "snapshot_id": digest([ref, generation, day, received_at, items, error]),
               "status": "unavailable" if error else "partial", "complete": False,
               "error": error, "rejected_rows": len(diagnostics), "positions": []}
    for item in items:
        balance = Decimal(item["reported_quantity"])
        receipt["positions"].append({
            "symbol": item["symbol"], "position_type": "cash", "account_verified": True,
            "positive_observed": bool(balance), "quantity_verified": True, "quantity": balance,
            "odd_lot_only": False, "same_day_buy_observed": item.get("same_day_buy_observed", False),
        })
    receipt["price_demands"] = inventory_price_demands(receipt, previous)
    return receipt


def fill_issue(reason, symbol=None, condition=None):
    category = {"CASH": "cash", "0": "cash", "MARGIN": "margin", "3": "margin",
                "SHORT_SELLING": "short_selling", "4": "short_selling"}.get(str(condition))
    return {"reason_code": reason, "symbol": _cell("Symbol", symbol), "position_type": category}


def inventory_fill_evidence(receipt, reports, broker):
    """Use identified deals from the same session's existing ExecReport read.

    ReportTime is a broker report clock. It cannot order a same-day trade
    against a manual correction or establish an InventorySum watermark.
    """
    if not reports or reports[0] != receipt["session_generation"]:
        reason = "SAME_SESSION_EXEC_REPORT_UNAVAILABLE"
        return [], [reason], [fill_issue(reason)]
    _, status, rows, rejected = reports
    issues = list(rejected)
    reasons = ["EXEC_REPORT_COMPLETENESS_UNKNOWN"]
    if status != "AVAILABLE":
        reasons.append("EXEC_REPORT_" + status)
        if status == "UNAVAILABLE":
            issues.append(fill_issue("EXEC_REPORT_UNAVAILABLE"))
    units = {(row["symbol"], row["position_type"]): row["lot_size"] for row in receipt["positions"]
             if row["account_verified"] and row["reported_quantity_verified"] and row["lot_size_verified"]}
    candidates, conflicts = {}, set()
    for deal, account_present, branch in rows:
        if not account_present or (branch is not None and str(branch) != broker):
            issues.append(fill_issue("FILL_ACCOUNT_UNVERIFIED", deal.symbol, deal.condition))
            continue
        if deal.key.trade_date != receipt["trade_date"] or not deal.market_fill_id:
            issues.append(fill_issue("FILL_DATE_OR_MARKET_ID_UNVERIFIED", deal.symbol, deal.condition))
            continue
        identity = digest([receipt["account_ref"], deal.key.trade_date, deal.key.order_id, deal.market_fill_id])
        if identity in candidates and candidates[identity] != deal:
            conflicts.add(identity)
            for conflict in (candidates[identity], deal):
                issues.append(fill_issue("FILL_IDENTITY_CONFLICT", conflict.symbol, conflict.condition))
        candidates[identity] = deal
    result = []
    for identity, deal in candidates.items():
        if identity in conflicts:
            continue
        category = {"CASH": "cash", "MARGIN": "margin", "SHORT_SELLING": "short_selling"}.get(deal.condition)
        if not category or not deal.quantity or deal.quantity < 0 or not _SYMBOL.fullmatch(deal.symbol):
            issues.append(fill_issue("FILL_TERMS_UNVERIFIED", deal.symbol, deal.condition))
            continue
        # Match the existing TW ExecReport read projection. For Common,
        # independently require this instrument's reported lot size too.
        common = deal.lot == "Common"
        if common and units.get((deal.symbol, category)) != 1000:
            issues.append(fill_issue("FILL_SHARE_UNIT_UNVERIFIED", deal.symbol, deal.condition))
            continue
        unit = 1000 if common else 1
        t = deal.source_time
        reported = f"{deal.key.trade_date}T{t[:2]}:{t[2:4]}:{t[4:]}+08:00"
        if datetime.fromisoformat(reported) > datetime.fromisoformat(receipt["acquisition_started_at"]):
            issues.append(fill_issue("FILL_REPORT_AFTER_ACQUISITION_START", deal.symbol, deal.condition))
            continue
        result.append({"fill_id": identity, "source": deal.source, "account_ref": receipt["account_ref"],
                       "session_generation": receipt["session_generation"], "trade_date": deal.key.trade_date,
                       "symbol": deal.symbol, "position_type": category, "action": deal.action,
                       "quantity_shares": deal.quantity * unit, "quantity_unit": "SHARES",
                       "lot": deal.lot, "deal_qty": deal.quantity, "shares_per_unit": unit,
                       "unit_basis": "OrdLot.Common+InventorySum.QUNIT" if common else "OrdLot.Odd",
                       "report_at": reported, "execution_at": None, "reason_codes": ["BROKER_REPORT_TIME_ONLY"]})
    reasons.extend(issue["reason_code"] for issue in issues)
    return result, list(dict.fromkeys(reasons)), issues

def apply_cash_subtotals(receipt):
    """4316 M is an independent, scoped share subtotal. D rows are never summed."""
    subtotals = _bound_inventory_subtotals(receipt)
    for row in receipt["positions"]:
        key = row["symbol"], row["position_type"]
        if key[1] != "cash" or not row["account_verified"] or key not in subtotals:
            continue
        report, item = subtotals[key]
        qty = item["quantity_shares"]
        if (row["quantity_verified"] and qty != row["quantity"]) or (qty == 0 and row["positive_observed"]):
            row.update(quantity=None, quantity_verified=False)
            row["reason_codes"].append("CASH_SUBTOTAL_CONFLICT")
            continue
        if not row["quantity_verified"] and "CASH_ODD_OVERLAP_UNKNOWN" not in row["reason_codes"]:
            continue
        cost = _number(item["fields"].get("PRICE"))
        if cost:
            row.update(average_cost=cost, cost_basis="Inventory.PRICE")
        reasons = [reason for reason in row["reason_codes"] if reason not in
                   ("CASH_ODD_OVERLAP_UNKNOWN", "QUANTITY_UNRESOLVED", "COST_UNKNOWN")]
        if qty and row["average_cost"] is None:
            reasons.append("COST_UNKNOWN")
        row.update(quantity=qty, quantity_verified=True, quantity_unit="SHARES", quantity_basis="Inventory.RQTY",
                   subtotal_received_at=report["received_at"], reason_codes=reasons,
                   odd_lot_only=qty > 0 and _number(row["raw"].get("NETQTY9"), shares=True) == qty)
