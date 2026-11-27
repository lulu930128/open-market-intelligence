"""Session-specific fixed research projection. Market and strategy owners qualify the evidence."""
from datetime import timezone
import logging

from fastapi.encoders import jsonable_encoder

from app.market.technical_evidence import build_tw_stock_technical_evidence
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.tw_workspace_research import project_technical_input_quality
from app.market.tw_corporate_events import get_taiwan_stock_event_history
from app.market.tw_swing_screening import (
    SwingScreenRequest, _daily_reasons, _qualified_institutional, _structure_reasons,
    assess_tw_swing_inputs, read_tw_swing_evidence,
)
from app.research import observation_screening
from app.research import mid_swing
from app.research.screening_contract import RESEARCH_CATEGORIES

logger = logging.getLogger(__name__)


def direction_results(assessment):
    families = assessment.get("families", {})
    signals = assessment.get("signals", [])
    categories = [(key, family, sign) for (family, sign), key in RESEARCH_CATEGORIES.items()]
    categories.extend([("volume_anomaly", "volume", None), ("accumulation_launch", "accumulation_launch", None)])
    result = {}
    for category, family, sign in categories:
        group = families.get(family, {})
        detail = group.get("directions", {}).get(str(sign), group)
        match = [s for s in signals if _category(s) == category]
        reasons = detail.get("reasons", []) or assessment.get("missing", [])
        if match:
            status = "OBSERVED"
            reasons = list(dict.fromkeys(code for s in match for code in s["reason_codes"]))
        elif not assessment.get("decision_usable") or detail.get("status") in {None, "data_blocked", "data_unknown"}:
            status = "DATA_BLOCKED"
        elif detail.get("status") == "disabled":
            status = "DISABLED"
        else:
            status = "NO_SETUP"
        result[category] = {"status": status, "reason_codes": reasons or [status],
            "signals": [{key: s.get(key) for key in ("event_id", "label", "state", "plan_ready",
                "metrics", "counter_evidence", "price_research")} for s in match]}
    return result


def _category(signal):
    return signal.get("research_category") or signal.get("event_subtype") or (
        "volume_anomaly" if signal.get("family") == "volume" else None)


def _structure_summary(structure):
    if not structure:
        return structure
    lineage = structure.get("lineage") or {}
    # Retain the exact owner digest and dated reason groups without copying the full historical series.
    quality = project_technical_input_quality({"canonical_limitations": lineage.get("limitations", [])})
    other = quality.get("canonical_limitations", [])
    return {**structure, "lineage": {**lineage, "limitations": other[:8],
        "ungrouped_limitation_count": len(other), "limitations_summary": quality.get("canonical_limitations_summary")}}


def _fundamentals(db, symbol, basis, cutoff):
    from app.db.models import RawFetchResult
    from app.market.service import list_stock_financial_metric_history, list_stock_monthly_revenue_history
    groups = {
        "monthly_revenue": (list_stock_monthly_revenue_history(db, symbol, to_date=basis, limit=12, ascending=False),
                            ("period", "monthly_revenue", "year_over_year_pct")),
        "quarterly_financials": (list_stock_financial_metric_history(db, symbol, limit=12, ascending=False),
                                 ("period", "eps", "roe", "roa")),
    }
    ids = {row.raw_result_id for rows, _ in groups.values() for row in rows}
    fetched = dict(db.query(RawFetchResult.id, RawFetchResult.fetched_at).filter(RawFetchResult.id.in_(ids)).all()) if ids else {}
    result = {}
    for name, (rows, fields) in groups.items():
        result[name] = {"status": "unavailable", "source": name, "reason_codes": ["VISIBLE_RELEASE_AND_RECEIPT_REQUIRED"]}
        for row in rows:
            released = getattr(row, "released_at", None) or row.report_date
            receipt = fetched.get(row.raw_result_id)
            if receipt and receipt.tzinfo is None:
                receipt = receipt.replace(tzinfo=timezone.utc)
            if released and released <= basis and receipt and receipt <= cutoff:
                missing = [field for field in fields if getattr(row, field) is None]
                result[name] = {"status": "partial" if missing else "available", "source": name, "source_id": row.source_id,
                    "missing": missing, "reason_codes": ["FUNDAMENTAL_FIELDS_MISSING"] if missing else [],
                    "raw_result_id": row.raw_result_id, "released_at": released, "received_at": receipt,
                    **{k: getattr(row, k, None) for k in fields}}
                break
    return result


def evaluate(db, *, stock_id, basis, cutoff, policy, historical):
    request = SwingScreenRequest(stock_ids=(stock_id,), as_of_trade_date=basis, requested_at=cutoff,
        minimum_turnover_twd=policy.screening.minimum_turnover_twd)
    inputs = read_tw_swing_evidence(db, request=request)
    if not inputs:
        missing = ["ACTIVE_STOCK_EVIDENCE_MISSING"]
        return {"status": "DATA_BLOCKED", "reason_codes": missing, "basis": str(basis), "cutoff": cutoff.isoformat(),
            "policy_revision": policy.revision, "source_refs": ["stock_master"], "directions": direction_results({"missing": missing}),
            "observations": [], "research_only": True, "execution_ready": False}
    item = inputs[0]
    screen = observation_screening._evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
        parameters=get_technical_analysis_parameters(), policy=policy, swing_inputs=inputs)
    screen["research_evaluation_context"] = {"selection_scope": "fixed_postclose",
        "mode": "historical_reconstruction" if historical else "current_basis",
        "basis_trade_date": str(basis), "knowledge_cutoff": cutoff.isoformat(), "settings_revision": policy.revision}
    directions = direction_results(screen)
    problems = list(screen["missing"])
    read_errors = {}

    def read_context(name, operation):
        try:
            return operation()
        except Exception as exc:
            # This phase has only read cached evidence. Keep the other independent owners' observations.
            db.rollback()
            read_errors[name] = type(exc).__name__
            logger.exception("Fixed research %s evidence unavailable for %s on %s", name, stock_id, basis)
            return {"status": "unavailable", "source": name, "reason_codes": [name.upper() + "_READ_FAILED"]}
    problems.extend(r.value for r in (*_daily_reasons(request, item), *_structure_reasons(request, item)))
    events = read_context("events", lambda: get_taiwan_stock_event_history(stock_id, market=item.market,
        date_to=basis, max_results=10, now=cutoff))
    actions = read_context("corporate_actions", lambda: get_taiwan_stock_event_history(stock_id,
        market=item.market, date_to=basis, years=10, event_types={"ex_dividend"}, max_results=200, now=cutoff))
    tech = read_context("technical", lambda: build_tw_stock_technical_evidence(db=db, stock_id=stock_id, corporate_event_history=actions,
        to_date=basis, knowledge_cutoff=cutoff, technical_scope={"include_partial": False}))
    indicators = tech.get("indicators") or {}
    frames = indicators.get("timeframes", {})
    for frame in ("daily", "weekly", "monthly"):
        if frames.get(frame, {}).get("decision_usable") is not True:
            problems.append(frame.upper() + "_TECHNICAL_NOT_USABLE")
    if str((frames.get("daily", {}).get("completed") or {}).get("time"))[:10] != str(basis):
        problems.append("DAILY_TECHNICAL_BASIS_MISMATCH")
    for row in directions.values():
        if row["status"] == "DATA_BLOCKED":
            problems.extend(row["reason_codes"])
    qualification = assess_tw_swing_inputs(request, inputs).assessments[0]
    pm = item.price_map
    geometry = pm.payload if pm else {}
    reasons = list(dict.fromkeys(problems))
    period_maps = read_context("period_maps", lambda: mid_swing.read_period_maps(db, request, inputs)).get(stock_id, {})
    period_geometry = {}
    for timeframe in ("weekly", "monthly"):
        evidence = period_maps.get(timeframe)
        limitations = mid_swing.map_limitations(item, evidence, timeframe, basis, cutoff) if item.technical else [
            timeframe.upper() + "_TECHNICAL_NOT_USABLE"]
        payload = evidence.payload if evidence else {}
        period_geometry[timeframe] = {"status": evidence.status if evidence else "missing", "usable": not limitations,
            "reason_codes": limitations, "published_at": evidence.published_at if evidence else None,
            **{k: payload.get(k) for k in ("reference", "basis_revision", "nearest_downside", "nearest_upside", "source_refs")}}
    result = {"stock_name": screen["stock_name"], "basis": str(basis), "cutoff": cutoff.isoformat(),
        "research_only": True, "execution_ready": False, "input_revision": screen["input_revision"],
        "policy_revision": policy.revision, "technical_revision": screen["technical_parameter_revision"],
        "context": screen["research_evaluation_context"], "directions": directions,
        "status": "DATA_BLOCKED" if reasons else "OBSERVED" if screen["signals"] else "NO_SETUP",
        "reason_codes": reasons or ([] if screen["signals"] else ["NO_QUALIFIED_DIRECTION_SETUP"]),
        "qualification": qualification.model_dump(mode="json", exclude={"basis": {"source_refs"}}),
        "source_refs": list(qualification.basis.source_refs[-3:]),
        "source_ref_count": len(qualification.basis.source_refs),
        "read_scope": indicators.get("read_scope"),
        "technical": {**{k: tech.get(k) for k in ("as_of", "status", "price_basis", "source_refs", "volume_profile",
            "anchored_vwap", "relative_strength", "breakout", "warnings", "missing", "reason_codes")},
            "structure_v2": _structure_summary(tech.get("structure_v2"))},
        "timeframes": {name: {**{k: frame.get(k) for k in ("period", "completed", "decision_usable",
            "research_usable", "freshness", "warmup", "corporate_action", "warnings", "missing")},
            "availability": frame.get("input_quality", {}).get("availability")} for name, frame in frames.items()},
        "price_map": {"status": pm.status if pm else "missing", "published_at": pm.published_at if pm else None,
            "reason_codes": [r.value for r in _structure_reasons(request, item)],
            "period_maps": period_geometry,
            **{k: geometry.get(k) for k in ("basis_revision", "reference", "nearest_downside", "nearest_upside",
                "method_applicability", "source_refs", "missing", "limitations")}},
        "institutional": _qualified_institutional(request, item).model_dump(mode="json"),
        "read_errors": read_errors,
        "fundamentals": read_context("fundamentals", lambda: _fundamentals(db, stock_id, basis, cutoff)),
        "events": {k: events.get(k) for k in ("status", "reason_codes", "cache_status", "coverage_evidence_status", "cache_fetched_at",
            "uncovered_event_types", "total_count", "results", "sources", "result_complete")},
        "observations": []}
    if screen["signals"] and screen["decision_usable"]:
        saved = observation_screening.save_observation(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
            assessment=screen, directions=("long", "short", "neutral"))
        for row in saved["candidates"]:
            proposal = row["proposal"]["proposal"]
            signal = proposal["strategy"]["screening"]
            plan_limits = [r.value for r in (*qualification.reason_codes,
                *qualification.excluded_directions.get(row["direction"], ()))]
            plan_limits = list(dict.fromkeys([*plan_limits, *reasons]))
            if not signal["plan_ready"]:
                plan_status = "NO_SETUP"
            elif qualification.status != "qualified" or plan_limits:
                plan_status = "QUALIFICATION_BLOCKED"
            elif not policy.automatic_analysis:
                plan_status = "AUTOMATIC_ANALYSIS_DISABLED"
            else:
                plan_status = "AWAITING_ANALYSIS"
            result["observations"].append({"creation_id": proposal["creation_id"], "revision_id": proposal["revision_id"],
                "category": _category(signal), "plan_ready": signal["plan_ready"], "plan_status": plan_status,
                "reason_codes": plan_limits})
    result["direction_summary"] = {status: [key for key, row in directions.items() if row["status"] == status]
        for status in ("OBSERVED", "NO_SETUP", "DATA_BLOCKED", "DISABLED")}
    return jsonable_encoder(result)
