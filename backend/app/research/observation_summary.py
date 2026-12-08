"""One read-time interpretation for the journal, monitor and dispatch.

The signal belongs to the saved basis. A later trade can locate price, but
cannot establish daily volume, a retest path, or execution eligibility.
"""
import json
from datetime import date, datetime
from decimal import Decimal
from math import isfinite

from fastapi.encoders import jsonable_encoder

from app.market.trading_calendar import TAIWAN_TZ
from .candidate_evidence import read_research_prices


def _visible(value, at):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return False
    return isinstance(value, datetime) and value.tzinfo is not None and value <= at


def display_quote(market, at):
    if market is None:
        return {}
    meta = market.price_evidence
    item = next(iter(market.values.values()), None)
    if (not item or not meta.get("facts_usable") or not meta.get("actual_trade_occurred") or meta.get("price_semantics") != "actual_trade"
            or not all(_visible(t, at) for t in (item.source_at, item.received_at, item.available_at))
            or any(t and not _visible(t, at) for t in (meta.get("fetched_at"), meta.get("quote_time")))
            or not isfinite(float(item.value)) or float(item.value) <= 0):
        return {}
    status = (meta.get("freshness") or {}).get("status")
    delayed = item.quality != "usable" or status not in ("live", "current")
    stamp = item.source_at.astimezone(TAIWAN_TZ)
    if str(meta.get("trade_date")) != str(stamp.date()):
        return {}
    source_label = {"twse_mis_live_breadth": "證交所基本市況報導", "twse_mis_snapshot": "證交所基本市況報導",
                    "kgi_superpy_quote_all": "凱基行情", "fugle_intraday_quote": "富果盤中行情"}.get(meta.get("source"))
    return jsonable_encoder({**meta, "source_label": source_label, "evidence": item.model_dump(mode="json"),
        "display_only": True, "delayed": delayed, "trade_at": stamp,
        "label": f"{float(item.value):g}（{stamp:%m/%d %H:%M:%S} {'延遲參考' if delayed else '成交'}）"})


def _zones(payload):
    zones = []
    if payload.get("structure_input_usable") and payload.get("decision_usable"):
        for key, name in (("nearest_downside", "下方"), ("nearest_upside", "上方")):
            zone = payload.get(key) or {}
            if zone.get("lower_bound") is not None and zone.get("upper_bound") is not None:
                zones.append(f"{name} {zone['lower_bound']:g}–{zone['upper_bound']:g}")
    return zones


def _confirmed_corporate_basis(saved, symbol, day, recorded_at):
    """The successor must itself have qualified this publication, including adjustments."""
    assessment = saved.get("assessment") or {}
    basis = assessment.get("basis") or {}
    publication = saved.get("price_map") or {}
    payload = publication.get("payload") or {}
    corporate = payload.get("corporate_action") or {}
    try:
        requested = datetime.fromisoformat(basis["requested_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return (assessment.get("status") == "qualified" and assessment.get("stock_id") == symbol
            and basis.get("trade_date") == day and _visible(requested, recorded_at)
            and basis.get("price_map_basis_revision") == payload.get("basis_revision")
            and basis.get("price_map_published_at") == publication.get("published_at")
            and _visible(publication.get("published_at"), requested)
            and corporate.get("coverage_status") == "complete"
            and (not corporate.get("affected_dates") or corporate.get("adjustment_applied") is True))


def needs_frozen_nomination(item):
    return (item.workflow_origin == "PROGRAM_NOMINATION" and item.status != "scheduled"
            and item.screening and item.screening.price_research
            and item.screening.price_research.status == "data_unknown"
            and item.screening.state not in {"invalidated", "expired"})


def frozen_nomination_maps(db, groups, at):
    """A successor plan can contain a verified map newer than its inherited screening diagnostic."""
    from .trade_journal import read_frozen_proposals
    ids = [item.revision_id for group in groups if group.market == "TW" for item in group.scenarios
           if needs_frozen_nomination(item)]
    return {version.revision_id: saved for version in read_frozen_proposals(db, ids, at)
            if (saved := frozen_nomination_map(version, at))}


def frozen_nomination_map(version, at):
    """Check the exact saved version, including on detail reads that already have it."""
    result = None
    for evidence in version.evidence.items:
        if evidence.source_ref != "research.stock_nomination.v1":
            continue
        saved = json.loads(evidence.snapshot_json)
        publication = saved.get("price_map") or {}
        payload = publication.get("payload") or {}
        research = saved.get("price_research") or {}
        revision = payload.get("basis_revision")
        basis = str(version.evidence.as_of_trade_date)
        if (not revision or revision != research.get("basis_revision") or research.get("status") != "available"
                or payload.get("stock_id") != version.symbol or payload.get("requested_timeframe") != "daily"
                or (payload.get("reference") or {}).get("trade_date") != basis
                or not _visible(publication.get("published_at"), min(at, version.recorded_at))):
            continue
        zones = _zones(payload)
        if zones:
            result = dict(basis_date=basis, revision=revision, scope="frozen_nomination",
                published_at=publication["published_at"], status=publication.get("status"), zones=zones, usable=True,
                corporate_basis_verified=_confirmed_corporate_basis(saved, version.symbol, basis, version.recorded_at))
    return result


def published_maps(db, symbols, at, *, verify_dependencies=False):
    """Independently verify today's publication. Never patch frozen scenario JSON."""
    from app.market.price_map_snapshot_repository import (
        published_snapshot_matches, read_input_revisions, read_price_map_external_revision,
        read_price_map_snapshots, snapshot_storage_available,
    )
    from app.market.technical_parameters import get_technical_analysis_parameters
    if not symbols or not snapshot_storage_available(db):
        return {}
    params = external = None
    revisions = read_input_revisions(db, list(symbols))
    output = {}
    for symbol, row in read_price_map_snapshots(db, list(symbols), "daily").items():
        if not row.payload_json or not row.basis_date:
            continue
        # A detailed monitor can prove equivalence on a dirty header. Never
        # reconstruct a full daily history for every symbol on a list read.
        if not verify_dependencies and row.input_revision != revisions.get(symbol, 0):
            continue
        if external is None:
            params = get_technical_analysis_parameters()
            external = read_price_map_external_revision()
        if not verify_dependencies and row.corporate_revision != external:
            continue
        payload = json.loads(row.payload_json)
        if not published_snapshot_matches(db, row, payload=payload, input_revision=revisions.get(symbol, 0),
                parameter_revision=params.revision, corporate_revision=external, basis_date=row.basis_date,
                cutoff=at, parameters=params):
            continue
        zones = _zones(payload)
        output[symbol] = dict(basis_date=str(row.basis_date), revision=payload.get("basis_revision"),
            published_at=row.published_at.isoformat() + ("Z" if row.published_at.tzinfo is None else ""),
            status=row.status, zones=zones, usable=bool(zones))
    return output


def comparison_basis(quote, basis, at):
    from app.market.tw_corporate_events import taiwan_analysis_event_history
    from app.market_data.contracts import InstrumentKey

    trade_day = date.fromisoformat(quote["trade_date"])
    if trade_day < basis or not quote.get("instrument"):
        return {"status": "unknown"}
    history = taiwan_analysis_event_history(instrument=InstrumentKey.model_validate(quote["instrument"]),
        start=basis, anchor=trade_day, available_at=at)
    status = ("changed" if history["results"] else "unknown" if not history["result_complete"]
              or history["missing_price_basis_event_types"] or history["unresolved_events"] else "aligned")
    return {"status": status, "anchor_trade_date": str(basis), "trade_date": str(trade_day),
            "revision": history["dependency_fingerprint"], "missing_inputs": history["missing_inputs"],
            "event_ids": [event.get("event_id") for event in history["results"]]}


def describe(item, quote, at, published=None, *, basis_cache=None, frozen=None):
    signal = item.screening
    right = signal.right_trend if signal else None
    phase = right.phase if right else None
    direction = item.direction
    long = direction == "long"
    basis = str(signal.basis_date if signal else item.as_of_trade_date)
    why = signal.label if signal else "已列入個股研究"
    state, position = "NO_QUOTE", "缺可核對的成交，無法定位"
    follow = "查看原研究條件與下一筆成交"
    issues = []

    def issue(code, scope, message):
        issues.append(dict(code=code, scope=scope, message=message))

    alignment = None
    if quote:
        state, position = "OBSERVED", "已有成交報價，依原情境追蹤"
    watch_kind = "observation"
    reference_level = None
    if right:
        watch_kind = "window"
        edge = right.upper if long else right.lower
        side = "上緣" if long else "下緣"
        verb = "高於" if long else "低於"
        why += f" · 基準日{'接近區間邊界' if phase == 'NEAR_TRIGGER' else '追蹤區間'} {right.lower:g}–{right.upper:g}"
        window = right.measurements.get("window_breakout_trigger")
        separate = window is not None and window != right.trigger
        local = f"局部延續 {right.trigger:.12g}，" if separate else ""
        follow = (f"{local}看收盤是否{verb}完整窗口 {window:.12g}，再核對量能與收盤位置"
                  if window is not None else f"局部延續 {right.trigger:g}，完整窗口門檻待核")
        if quote:
            price = Decimal(str(quote["evidence"]["value"]))
            def beyond(level):
                return price > Decimal(str(level)) if long else price < Decimal(str(level))
            cache = basis_cache if basis_cache is not None else {}
            key = (item.symbol, basis, quote["trade_date"])
            if key not in cache:
                cache[key] = comparison_basis(quote, date.fromisoformat(basis), at)
            alignment = cache[key]
            if (right.price_basis not in {"raw_unadjusted", "completed_reference_adjusted"}
                    or not right.basis_revision or alignment["status"] != "aligned" or direction == "neutral"):
                reason = "期間有公司行動，門檻須重新對齊" if alignment["status"] == "changed" else "價格基準或公司行動覆蓋待核"
                state, position = "NOT_COMPARABLE", reason + "，暫不比較"
            elif (price < Decimal(str(right.lower)) if long else price > Decimal(str(right.upper))):
                state = "ADVERSE_CROSS"
                position = ("低於下緣" if long else "高於上緣") + "，逆向越界"
                follow = "依原策略核對失效條件，單筆成交尚不能判定失效"
            elif window is not None and beyond(window):
                state, position = "CROSSED_WAIT_CLOSE", "成交越過完整窗口門檻，待核對收盤"
            elif window is not None and price == Decimal(str(window)):
                state, position = "AT_TRIGGER", "成交碰到完整窗口門檻，尚未越過"
            elif beyond(right.trigger):
                state, position = "LOCAL_ONLY", "成交越過局部延續價，完整窗口未確認"
            elif price == Decimal(str(edge)) or beyond(edge):
                state, position = "AT_EDGE", f"已到{side} {edge:g}，尚未越過延續門檻"
            else:
                state, position = "WAIT_EDGE", f"尚未到{side} {edge:g}"
        unmet = [name for key, name in (("price_confirmation", "價格"), ("volume_confirmation", "量能"),
                                        ("close_location", "收盤位置")) if right.conditions.get(key) == "fail"]
        if unmet:
            issue("baseline_conditions", "basis", "基準日未達" + "、".join(unmet) + "條件")
        if phase == "CLOSE_CONFIRMED":
            why += "，基準日收盤已確認"
            if state == "NO_QUOTE":
                follow = "待可核對成交，再追蹤原結構的延續或失效"
            elif state == "NOT_COMPARABLE":
                follow = "先核對價格基準，再判斷原結構的延續或失效"
            elif state != "ADVERSE_CROSS":
                follow = "基準日已確認，" + follow
        if phase == "DATA_UNKNOWN" or right.proximity_status in {"unreliable", "data_unknown"} or right.upper <= right.lower:
            why = signal.label + " · 原區間可靠性不足"
            state, position, follow = "DATA_UNKNOWN", "區間資料不足", "先核對結構與價格基準"
    elif signal and signal.reversal_evidence:
        watch_kind = "reversal"
        follow = "核對後續完成日能否守住訊號低點並回升" if long else "核對後續完成日能否壓在訊號高點下並轉弱"
        level = signal.metrics.get("confirmation_level")
        if isinstance(level, (int, float)):
            reference_level = level
            follow += f"，原研究確認位 {level:g}"
    elif signal and signal.consolidation:
        watch_kind = "range"
        box = signal.consolidation
        lo, hi = (box.measurements.get(k) for k in ("envelope_lower", "envelope_upper"))
        if lo is not None and hi is not None:
            why += f" · 整理區 {lo:g}–{hi:g}"
        follow = "觀察收盤是否脫離整理區及後續回測，單筆成交不能判定回測成立"
    elif signal and signal.event_subtype:
        watch_kind = "event"
        follow = "追蹤事件後量價能否延續，對照完成日與原事件量能"
    elif signal:
        follow = (signal.counter_evidence or ["依原事件條件核對下一個完成交易日"])[0]
    if signal and (signal.state in {"invalidated", "expired"} or phase == "INVALIDATED"):
        state = "EXPIRED" if signal.state == "expired" else "INVALIDATED"
        position = "原情境已到期" if state == "EXPIRED" else "原研究結構已失效"
        follow = "停止沿用原條件，查看後續研究"
    if item.status == "scheduled":
        state, position, follow = "SCHEDULED", "版本尚未生效", "待生效後重讀"
    price_map = signal.price_research if signal else None
    from .screening_contract import observation_map_demand
    demand = observation_map_demand(signal.state if signal else None, price_map.status if price_map else None,
                                    price_map.reason_codes if price_map else ())
    current_map = published if published and published["basis_date"] == basis else None
    if frozen and frozen["basis_date"] == basis and demand == "input_unresolved" and frozen.get("corporate_basis_verified"):
        # Resolve only the corporate gap attested by this successor. A usable
        # map says nothing about missing bars, source identity or technicals.
        remaining = [code for code in price_map.reason_codes
                     if code not in {"CORPORATE_ACTION_UNKNOWN", "CORPORATE_ACTION_AFFECTED"}]
        if len(remaining) < len(price_map.reason_codes) and (not remaining or observation_map_demand(
                signal.state, price_map.status, remaining) == "publication_required"):
            demand = "publication_required"
            issue("corporate_assessment", "basis", "原公司行動疑義已由此提案同版評估核對，僅適用該基準日")
    if frozen and frozen["basis_date"] == basis and demand == "publication_required":
        current_map, demand = frozen, "frozen_nomination"
        issue("frozen_nomination", "provenance", "沿用此提案保存的同基準價區，非最新重算")
    if demand == "input_unresolved":
        current_map = None
        issue("input_unresolved", "current", "原研究的日線、技術或來源資格仍待重算，單獨更新價位圖不足以確認")
    if demand == "strategy_condition_unresolved":
        current_map = None
        issue("strategy_condition_unresolved", "current", "原策略尚無可用方向或結構，補圖不能代替條件成立")
    if demand == "not_required_closed":
        current_map = None
    if price_map and price_map.status == "data_unknown" and demand != "not_required_closed":
        mismatch = any(code in {"SNAPSHOT_REVISION_STALE", "SNAPSHOT_BASIS_MISMATCH"} for code in price_map.reason_codes)
        reason = "版本或基準不符" if mismatch else "資料不足"
        note = f"原研究保存的舊圖{reason}，不沿用舊圖的支撐、壓力或目標。"
        if current_map and current_map["usable"]:
            note += "此限制只適用於舊圖，本次列出的價區已另行核對。"
        issue("original_map", "provenance", note)
    if demand == "publication_required" and not (current_map and current_map["usable"]):
        issue("map_pending", "current", "尚無可核對的同基準價位圖")
    return jsonable_encoder(dict(map_demand=demand, input_reasons=list(price_map.reason_codes) if price_map else [], map_requested=demand == "publication_required", basis_state=phase or (signal.state if signal else None), comparison_basis=alignment, price_map=current_map, creation_id=item.creation_id, revision_id=item.revision_id,
        evidence_hash=item.evidence_hash, event_id=signal.event_id if signal else None,
        basis_date=basis, checked_at=at, direction=direction, why=why, quote=quote, state=state,
        position=position, watch_kind=watch_kind, reference_level=reference_level, next_condition=follow, issues=issues, limitations=[i["message"] for i in issues], execution_ready=False,
        href=f"/research?market=TW&proposal_id={item.creation_id}&revision_id={item.revision_id}"))


def enrich_groups(db, groups, at, *, quotes=None, mark=None):
    tw = [g.symbol for g in groups if g.market == "TW"]
    if quotes is None:
        quotes = {s: display_quote(v, at) for s, v in read_research_prices(db, tw, at).items()} if tw else {}
    if mark:
        mark("quotes")
    maps = published_maps(db, tw, at)
    if mark:
        mark("maps")
    saved = frozen_nomination_maps(db, groups, at)
    if mark:
        mark("frozen")
    cache = {}
    return tuple(g.model_copy(update={"scenarios": tuple(
        item.model_copy(update={"research_summary": describe(item, quotes.get(g.symbol, {}), at, maps.get(g.symbol), basis_cache=cache, frozen=saved.get(item.revision_id))})
        for item in g.scenarios)}) if g.market == "TW" else g for g in groups)


def observation_identity(summary, reaction=None):
    from .conditional_candidate import digest
    evidence = summary["quote"].get("evidence", {})
    price_map = summary.get("price_map") or {}
    return digest({"revision": summary["revision_id"], "evidence": summary["evidence_hash"],
        "state": summary["state"], "alignment": (summary.get("comparison_basis") or {}).get("revision"), "quote": {k: evidence.get(k) for k in ("revision", "source", "source_at", "value")},
        "map": price_map.get("revision"), "map_usable": price_map.get("usable"), "reaction": reaction})
