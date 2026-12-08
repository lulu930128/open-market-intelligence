"""Resolve report demand before pinning a single evidence clock. Replay never acquires."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.dispatch.discord_market_report import build_report_selection, finalize_report
from app.dispatch.market_report_research import research_snapshot
from app.jobs.tw_technical_input_readiness import (
    prepare_taiwan_technical_inputs, repair_analysis_basis_window, repair_research_last_trade,
)


def _attempt(db, receipts, operation, target, call):
    try:
        result = call()
        receipts.append(dict(operation=operation, target=target, result=result))
    except Exception as exc:
        db.rollback()
        from app.research.trade_journal_http_service import JournalHttpError
        receipts.append(dict(operation=operation, target=target, error=type(exc).__name__,
                             reason=exc.code if isinstance(exc, JournalHttpError) else None))


def _annual_demands(research):
    # The annual reports cover a venue, not just the stock that exposed the gap.
    windows = {}
    for group in research["groups"] + research["fixed"]:
        venue = (group["quote"].get("instrument") or {}).get("venue")
        for scenario in group["scenarios"]:
            for gap in (scenario.get("comparison_basis") or {}).get("missing_inputs", []):
                operation = gap.get("operation") or ""
                if not venue or not operation.startswith("annual_"):
                    continue
                first, last = (date.fromisoformat(str(gap[k])) for k in ("from_date", "to_date"))
                for year in range(first.year, last.year + 1):
                    key = venue, operation.removeprefix("annual_"), year
                    lo, hi = windows.get(key, (last, first))
                    windows[key] = max(date(year, 1, 1), min(first, lo)), min(date(year, 12, 31), max(last, hi))
    return windows


def _repair_basis(db, scope, at, receipts):
    instruments = {g["quote"]["instrument"]["venue"]: g["quote"]["instrument"]
                   for g in scope["groups"] + scope["fixed"] if g["quote"].get("instrument")}
    for (venue, family, _year), (start, end) in _annual_demands(scope).items():
        _attempt(db, receipts, "basis", f"{venue}/{family}/{start}/{end}",
                 lambda: repair_analysis_basis_window(instrument=instruments[venue], family=family,
                                                       start=start, end=end, requested_at=at))


def _repair(db, phase, at, bars, receipts):
    from app.jobs.scheduler import collect_taiwan_market_breadth_summary, collect_taiwan_market_index_summary
    from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots

    discovery = build_report_selection(db, phase=phase, local_now=at)
    from app.dispatch.market_report_research import compare_research
    scope = compare_research(research_snapshot(db, at, replay=False), phase, at)
    sections = discovery.model.phase_selection["sections"]
    basis = date.fromisoformat(discovery.model.evidence_axes["daily_sample_cap"])
    db.rollback()
    if phase == "intraday" and any(sections[k]["status"] != "selected" for k in ("index.TAIEX", "index.TPEX", "volume")):
        _attempt(db, receipts, "index", "TW", collect_taiwan_market_index_summary)
    if phase != "postclose" and any(sections[k]["status"] != "selected" for k in ("breadth", "groups", "candidates")):
        _attempt(db, receipts, "breadth", "TW", collect_taiwan_market_breadth_summary)

    if phase == "intraday":
        for symbol in scope["missing_quotes"]:
            _attempt(db, receipts, "last_trade", symbol, lambda: repair_research_last_trade(db, symbol))
    _repair_basis(db, scope, at, receipts)

    # Use the actual presentation for priority only. Durable, oldest-first
    # publication remains responsible for the complete universe across ticks.
    from dataclasses import replace
    from app.dispatch.market_research_text import research_text
    displayed = []
    model = replace(discovery.model, phase_selection={**discovery.model.phase_selection, "research_summary": scope})
    research_text(model, displayed=displayed)
    focus = list(dict.fromkeys(displayed + [g["symbol"] for g in scope["fixed"]]))
    for start in range(0, len(focus), 10):  # existing producer's explicit-target contract
        batch = tuple(focus[start:start + 10])
        _attempt(db, receipts, "daily_map", batch, lambda: produce_taiwan_price_map_snapshots(
            stock_ids=batch, timeframes=("daily",), allow_historical_repair=True))
    # Preserve the daily radar's original chart history repair, independently
    # of whether it supplied any of the research candidates.
    radar = [item["stock_id"] for item in discovery.model.stock_radar]
    for start in range(0, len(radar), 20):
        batch = radar[start:start + 20]
        _attempt(db, receipts, "history", batch, lambda: prepare_taiwan_technical_inputs(
            db, stock_ids=batch, to_date=basis, bars=bars))
    # Preserve the immutable source. Only its ordinary nomination owner can
    # reassess blocked inputs or publish a successor after a historical repair.
    from app.jobs.tw_program_nomination import enqueue_analysis
    targets = {(s["creation_id"], s["revision_id"]) for g in scope["groups"] + scope["fixed"]
               for s in g["scenarios"] if s.get("map_demand") == "input_unresolved"}
    for creation, revision in sorted(targets):
        def admit():
            job = enqueue_analysis(db, creation, revision)
            return {"id": job["id"], "status": job["status"]}
        _attempt(db, receipts, "screening_inputs", creation, admit)
    gaps = _gaps(scope)
    remaining = sorted(set(gaps["price_map"]) - set(focus))
    if remaining:
        # Advance the actual full-universe publication walk, including recovery.
        _attempt(db, receipts, "daily_map_rotation", "taiwan_price_map_snapshots",
                 lambda: produce_taiwan_price_map_snapshots(timeframes=("daily",), batch_size=50,
                                                          allow_historical_repair=True))
    return focus, gaps


def _gaps(research):
    missing = {"quotes": set(research["missing_quotes"]), "basis": set(), "price_map": set(), "screening_inputs": set()}
    for group in research["groups"] + research["fixed"]:
        for scenario in group["scenarios"]:
            if (scenario.get("comparison_basis") or {}).get("status") in {"unknown", "changed"}:
                missing["basis"].add(group["symbol"])
            if scenario.get("map_demand") == "input_unresolved":
                missing["screening_inputs"].add(group["symbol"])
            if scenario.get("map_requested") and not (scenario.get("price_map") or {}).get("usable"):
                missing["price_map"].add(group["symbol"])
    return {key: sorted(values) for key, values in missing.items()}


def _missing_sections(phase, selection, research):
    sections = selection["sections"]
    expected = {"index.TAIEX": "selected", "index.TPEX": "selected"}
    if phase == "preopen":
        expected["daily_rankings"] = "historical_reference"
    elif phase == "postclose":
        expected.update(breadth="selected", daily_rankings="daily_sample")
    else:
        expected.update(breadth="selected", groups="selected", volume="selected")
    missing = [key for key, status in expected.items() if sections.get(key, {}).get("status") != status]
    if research.get("journal_read") != "ok":
        missing.append("research_not_read")
    return missing


def prepare_discord_market_report_history(
    db, phase: str, local_now: datetime, evidence_time_mode: str = "live", bars: int = 90,
) -> dict:
    if bars != 90 or local_now.tzinfo is None or evidence_time_mode not in {"live", "replay"}:
        raise ValueError("Invalid report history scope.")
    local_now = local_now.astimezone(ZoneInfo("Asia/Taipei"))
    receipts = []
    replay = evidence_time_mode == "replay"
    focus, before = ([], {}) if replay else _repair(db, phase, local_now, bars, receipts)
    db.rollback()
    cutoff = local_now if replay else datetime.now(local_now.tzinfo)
    if cutoff.date() != local_now.date():
        raise ValueError("Report preparation crossed the scheduled trading date.")
    selection = finalize_report(db, phase=phase, local_now=cutoff, evidence_time_mode=evidence_time_mode)
    phase_data = selection.model.phase_selection
    research = phase_data["research_summary"]
    missing = _missing_sections(phase, phase_data, research)
    partial_sections = []
    if phase != "preopen" and (selection.model.breadth or {}).get("status") == "partial":
        partial_sections.append("breadth")
    gaps = _gaps(research)
    unresolved = sorted(set().union(*gaps.values()))
    repaired = {key: sorted(set(before.get(key, [])) - set(values)) for key, values in gaps.items()}
    failed = [r["operation"] for r in receipts if r.get("error") or
              (r.get("result") or {}).get("status") in {"error", "failed", "partial"}]
    status = "partial" if missing or partial_sections or unresolved or failed else "ready"
    receipt = dict(status=status, scheduled_for=local_now.isoformat(), evidence_cutoff=cutoff.isoformat(),
        selected=focus, attempted=[r["target"] for r in receipts], repaired=sorted(set().union(*repaired.values()) - set(unresolved)),
        recovered_by_kind=repaired, unresolved_by_kind=gaps, unresolved=unresolved,
        journal_count=len(research["groups"]),
        missing_sections=missing, partial_sections=partial_sections, failed=failed, results=receipts, replay=replay)
    research["preparation"] = receipt
    return {**receipt, "selection": selection}
