"""Session-specific fixed research projection. Market and strategy owners qualify the evidence."""
from datetime import timezone
import logging

from fastapi.encoders import jsonable_encoder

from app.market.technical_evidence import build_tw_stock_technical_evidence
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.stock_price_map import reconstruct_tw_price_map
from app.market.tw_workspace_research import project_technical_input_quality
from app.market.tw_corporate_events import get_taiwan_stock_event_history
from app.market.tw_swing_screening import (
    SwingScreenRequest, _daily_reasons, _qualified_institutional, _structure_reasons,
    assess_tw_swing_inputs, read_tw_swing_evidence,
)
from app.research import observation_screening
from app.research import mid_swing
from app.research.screening_contract import FIXED_SELECTION_LIMITS, RESEARCH_CATEGORIES, SHORT_PRICE_ADVISORY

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


def quarter_quality(quality):
    # This fixed-report field projects a quarter; the monthly revenue has its own evidence.
    continuity = quality.get("revenue_continuity")
    if not isinstance(continuity, dict):
        return quality
    revenue_issues = set(continuity.get("issues") or ())
    return {**{key: value for key, value in quality.items() if key not in ("continuity", "revenue_continuity")},
            "issues": [issue for issue in quality["issues"] if issue not in revenue_issues]}


def _visible_quarter(db, stock_id, basis, cutoff):
    from app.db.models import FinancialMetricQuarterly as Q, RawFetchResult as Raw
    from app.market.financial_contract import build_legacy_financial_contract, read_reported_quarter_filing
    from calendar import monthrange
    from datetime import date

    result = {"source": "quarterly_financials", "status": "unavailable", "reason_codes": ["VISIBLE_RECEIPT_REQUIRED"]}
    # The quarterly table contains source-reported aggregates, not normalized filing facts.
    pairs = db.query(Q, Raw.fetched_at).join(Raw, (Raw.id == Q.raw_result_id) & (Raw.source_id == Q.source_id)).filter(
        Q.stock_id == stock_id, Raw.fetched_at <= cutoff.astimezone(timezone.utc).replace(tzinfo=None),
        Raw.error_message.is_(None)).order_by(Q.fiscal_year.desc(), Q.quarter.desc(), Raw.fetched_at.desc())
    for row, fetched in pairs:
        released = row.released_at or row.report_date
        month = row.quarter * 3
        if (date(row.fiscal_year, month, monthrange(row.fiscal_year, month)[1]) > basis
                or (released and released > basis) or (row.filed_at and row.filed_at > basis)):
            continue
        contract = build_legacy_financial_contract(stock_id=stock_id, financial_history=[row],
            revenue_history=[], mode="current_comparable", as_of=cutoff)
        latest = contract["as_reported"]["latest"]
        fields = ("period", "eps", "roe", "roa")
        missing = [key for key in fields if latest[key] is None]
        return {**result, "status": "partial" if missing else contract["as_reported"]["status"],
            "as_reported_status": contract["as_reported"]["status"],
            "received_at": fetched if fetched.tzinfo else fetched.replace(tzinfo=timezone.utc),
            "released_at": released, "filed_at": row.filed_at, "raw_result_id": row.raw_result_id,
            "source_id": row.source_id, "contract_version": contract["contract_version"],
            "mode": contract["mode"], "decision_usable": contract["quality"]["decision_usable"],
            "semantic_validity": contract["quality"]["semantic_validity"],
            "missing": missing, "reason_codes": [*(["FUNDAMENTAL_FIELDS_MISSING"] if missing else []),
                *(["PUBLICATION_DATE_UNKNOWN"] if not released else [])],
            "normalized_status": contract["normalized"]["status"], "derived_status": contract["derived"]["status"],
            "valuation_status": contract["valuation"]["status"], "quality": quarter_quality(contract["quality"]),
            "as_reported": {key: contract["as_reported"][key] for key in ("status", "amount_unit", "per_share_unit")},
            **latest, "official_filing": read_reported_quarter_filing(db, stock_id=stock_id,
                fiscal_year=row.fiscal_year, quarter=row.quarter, as_of=cutoff)}
    return result


def _fundamentals(db, symbol, basis, cutoff):
    from app.db.models import RawFetchResult
    from app.market.service import list_stock_monthly_revenue_history

    rows = list_stock_monthly_revenue_history(db, symbol, to_date=basis, limit=12, ascending=False)
    ids = {row.raw_result_id for row in rows}
    fetched = dict(db.query(RawFetchResult.id, RawFetchResult.fetched_at).filter(RawFetchResult.id.in_(ids)).all()) if ids else {}
    revenue = {"status": "unavailable", "source": "monthly_revenue", "reason_codes": ["VISIBLE_RELEASE_AND_RECEIPT_REQUIRED"]}
    for row in rows:
        receipt = fetched.get(row.raw_result_id)
        if receipt and receipt.tzinfo is None:
            receipt = receipt.replace(tzinfo=timezone.utc)
        released = getattr(row, "released_at", None) or row.report_date
        if released and released <= basis and receipt and receipt <= cutoff:
            fields = ("period", "monthly_revenue", "year_over_year_pct")
            missing = [key for key in fields if getattr(row, key) is None]
            revenue.update(status="partial" if missing else "available", source_id=row.source_id,
                missing=missing, reason_codes=["FUNDAMENTAL_FIELDS_MISSING"] if missing else [],
                raw_result_id=row.raw_result_id, released_at=released, received_at=receipt,
                **{key: getattr(row, key) for key in fields})
            break
    return {"monthly_revenue": revenue, "quarterly_financials": _visible_quarter(db, symbol, basis, cutoff)}


def evaluate(db, *, stock_id, basis, cutoff, policy, historical):
    request = SwingScreenRequest(stock_ids=(stock_id,), as_of_trade_date=basis, requested_at=cutoff,
        minimum_turnover_twd=policy.screening.minimum_turnover_twd)
    inputs = read_tw_swing_evidence(db, request=request, **({"include_published_map": False} if historical else {}))
    if not inputs:
        missing = ["ACTIVE_STOCK_EVIDENCE_MISSING"]
        return {"status": "DATA_BLOCKED", "reason_codes": missing, "basis": str(basis), "cutoff": cutoff.isoformat(),
            "policy_revision": policy.revision, "source_refs": ["stock_master"], "directions": direction_results({"missing": missing}),
            "observations": [], "research_only": True, "execution_ready": False}
    item = inputs[0]
    parameters = get_technical_analysis_parameters()
    if historical:
        maps = {tf: reconstruct_tw_price_map(db, stock_id, basis, cutoff, parameters, timeframe=tf)
                for tf in ("daily", "weekly", "monthly")}
        item = item.model_copy(update={"price_map": maps["daily"]})
        inputs = (item,)
    screen = observation_screening._evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
        parameters=parameters, policy=policy, swing_inputs=inputs,
        research_mode="historical_reconstruction" if historical else "current_basis")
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
        to_date=basis, knowledge_cutoff=cutoff, technical_scope={"include_partial": False}, research_seed_windows=True))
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
    period_maps = maps if historical else read_context("period_maps", lambda: mid_swing.read_period_maps(db, request, inputs)).get(stock_id, {})
    period_geometry = {}
    for timeframe in ("weekly", "monthly"):
        evidence = period_maps.get(timeframe)
        limitations = mid_swing.map_limitations(item, evidence, timeframe, basis, cutoff) if item.technical else [
            timeframe.upper() + "_TECHNICAL_NOT_USABLE"]
        payload = evidence.payload if evidence else {}
        period_geometry[timeframe] = {"status": evidence.status if evidence else "missing", "usable": not limitations,
            "reason_codes": limitations, "published_at": evidence.published_at if evidence else None,
            "computed_at": evidence.computed_at if evidence else None, "knowledge_cutoff": evidence.knowledge_cutoff if evidence else None,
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
            "computed_at": pm.computed_at if pm else None, "knowledge_cutoff": pm.knowledge_cutoff if pm else None,
            "reason_codes": [r.value for r in _structure_reasons(request, item)],
            "period_maps": period_geometry,
            **{k: geometry.get(k) for k in ("basis_revision", "reference", "nearest_downside", "nearest_upside",
                "method_applicability", "source_refs", "missing", "limitations")}},
        "institutional": {**_qualified_institutional(request, item).model_dump(mode="json"),
            "expected_trade_dates": [str(day) for day in item.bars.expected_sessions[-5:]] if item.bars else []},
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
            elif (set(plan_limits) - FIXED_SELECTION_LIMITS or
                  qualification.status != "qualified" and not plan_limits):
                plan_status = "QUALIFICATION_BLOCKED"
            elif not policy.automatic_analysis:
                plan_status = "AUTOMATIC_ANALYSIS_DISABLED"
            else:
                plan_status = "AWAITING_ANALYSIS"
            result["observations"].append({"creation_id": proposal["creation_id"], "revision_id": proposal["revision_id"],
                "evidence_hash": proposal.get("evidence_hash"),
                "category": _category(signal), "plan_ready": signal["plan_ready"], "plan_status": plan_status,
                "reason_codes": plan_limits,
                "research_warnings": [SHORT_PRICE_ADVISORY] if "SHORT_PRICE_CAP" in plan_limits else []})
    result["direction_summary"] = {status: [key for key, row in directions.items() if row["status"] == status]
        for status in ("OBSERVED", "NO_SETUP", "DATA_BLOCKED", "DISABLED")}
    return jsonable_encoder(result)
