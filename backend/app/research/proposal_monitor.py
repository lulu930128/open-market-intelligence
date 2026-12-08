"""Read-only research assessment of one Journal revision; never creates Pending."""
from __future__ import annotations

from decimal import Decimal
import json

from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

from app.db.models import utc_now
from app.market.taiwan_rules import expected_daily_price_date
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_swing_screening import (
    SwingScreenRequest, build_tw_swing_screening_snapshot, read_tw_swing_evidence, screen_tw_swing_candidates, assess_tw_swing_inputs,
)
from app.market.tw_trade_eligibility import (
    EligibilityPrice, EligibilityRequest, EvidenceStamp,
    evaluate_tw_trade_eligibility, read_tw_trade_eligibility_evidence,
)
from app.research.candidate_evidence import read_research_price_evidence
from app.research.conditional_candidate import Comparison, Metric, Truth, digest, evaluate
from app.research.screening_management import close_invalidated
from app.research.trade_journal_http_service import evaluate_strategy, read_at


def _left_observation_reaction(db, version, now):
    """Current completed-bar replay is separate from the immutable observation."""
    from datetime import datetime, time
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_technical_service import TaiwanTechnicalService
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.research.screening_contract import MultiStrategySettings
    from app.market.technical_evidence import daily_research_seed_bars
    from app.research.observation_screening import _event_points, _event_context
    from app.research.screening_left_reversal import reaction_evidence
    basis = expected_daily_price_date(now=now)
    unknown = {"status": "data_unknown", "action": "review_only", "reason_codes": ["LEFT_FROZEN_INPUT_UNKNOWN"]}
    try:
        frozen = json.loads(version.evidence.items[0].snapshot_json)["observation"]
        policy = MultiStrategySettings.model_validate(frozen["settings"]["screening"])
    except (KeyError, TypeError, ValueError):
        return unknown, str(basis)
    parameters = get_technical_analysis_parameters()
    if parameters.revision != frozen.get("technical_parameter_revision") or policy.left_reversal is None:
        return {**unknown, "reason_codes": ["LEFT_FROZEN_PARAMETER_REVISION_CHANGED"]}, str(basis)
    bars = TaiwanBarService(db).read_bars(instrument_id=version.symbol, interval="1d",
        to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=now, include_partial=False,
        limit=daily_research_seed_bars(parameters), price_view="analysis", analysis_anchor=basis)
    technical = TaiwanTechnicalService().calculate(bars, parameters=parameters, method_ids=frozenset({"atr_dmi_adx"}))
    context = _event_context(bars, technical)
    if not technical.decision_usable or not context["basis_ready"] or not context["atr_usable"] or not context["calendar_known"]:
        return {**unknown, "reason_codes": [*context["reason_codes"], "LEFT_CURRENT_COMPLETED_INPUT_UNKNOWN"]}, str(basis)
    result = reaction_evidence(points=_event_points(bars, technical), signal=version.strategy.screening,
        parameters=parameters, settings=policy, context=context)
    return result.model_dump(mode="json"), str(basis)


def _screening_progress(db, version, now, market):
    from .observation_summary import describe, display_quote, frozen_nomination_map, needs_frozen_nomination, published_maps
    from .trade_journal_http_service import _proposal_summary

    item = _proposal_summary(version, now)
    saved = frozen_nomination_map(version, now) if needs_frozen_nomination(item) else None
    return describe(item, display_quote(market, now), now,
                    published_maps(db, [version.symbol], now, verify_dependencies=True).get(version.symbol),
                    frozen=saved)


def read_proposal_monitor(db: Session, creation_id: str) -> dict:
    now = utc_now()
    read = read_at(db, creation_id, now)
    version, strategy = read.proposal, read.proposal.strategy
    if version.contract_version == "research.observation.v1":
        observation = {"creation_id": creation_id, "revision_id": version.revision_id,
            "revision": version.revision, "checked_at": now.isoformat(),
            "status": "OBSERVATION_QUALIFIED", "reason_codes": ["TRADE_STRUCTURE_PENDING_CONFIRMATION"],
            "execution_ready": False, "promotion_supported": False,
            "observation_id": digest({"revision_id": version.revision_id, "kind": "frozen_observation"}),
            "cache_policy": "cache_only_no_refresh_no_write", "quote": {},
            "price_condition": "UNKNOWN", "confirmation": "UNKNOWN",
            "setup_evaluation": None, "eligibility": read.eligibility,
            "valid_from_date": None, "valid_until_date": None,
            "limitations": ["Frozen technical observation; trade structure requires separate review."]}
        if strategy.screening is not None and strategy.screening.reversal_evidence is not None:
            reaction, basis = _left_observation_reaction(db, version, now)
            observation.update(left_reaction=reaction, reaction_basis_date=basis,
                observation_id=digest({"revision_id": version.revision_id, "reaction": reaction, "basis": basis}))
        if version.market == "TW":
            from .observation_summary import observation_identity
            summary = _screening_progress(db, version, now, read_research_price_evidence(db, version.symbol, now))
            quote = summary["quote"]
            observation.update(quote=quote, research_summary=summary,
                price_condition=summary["state"] if quote else "UNKNOWN",
                confirmation_basis="saved_daily_observation", limitations=summary["limitations"] + observation["limitations"],
                observation_id=observation_identity(summary, observation.get("left_reaction")))
        return observation
    if version.market == "US":
        from app.us_market.watchlist_research import read_monitor
        return read_monitor(db, version, now)
    horizon, qualified, reference = 15, {"eligible": True, "ineligible": False}.get(strategy.paper_eligibility, "unknown"), None
    for item in version.evidence.items:
        if item.source_ref == "research.stock_nomination.v1":
            snapshot = json.loads(item.snapshot_json)
            horizon = snapshot["request"]["horizon_sessions"]
            qualified = snapshot["eligibility"]["research_eligible"]
            reference = snapshot["eligibility"]["request"].get("reference_price")
    first, last = version.planned_trade_dates[0], version.planned_trade_dates[
        (version.mid_swing.entry_validity_sessions if version.mid_swing else horizon) - 1]
    today = now.astimezone(TAIWAN_TZ).date()
    result = {"creation_id": creation_id, "revision_id": version.revision_id, "revision": version.revision,
        "checked_at": now.isoformat(), "valid_from_date": first.isoformat(), "valid_until_date": last.isoformat(),
        "status": "DATA_UNKNOWN", "reason_codes": [], "price_condition": "UNKNOWN", "confirmation": "UNKNOWN",
        "confirmation_basis": "price_only_aggressive" if strategy.mode == "aggressive" else "completed_daily_f01",
        "quote": {}, "setup_evaluation": None, "eligibility": None,
        "execution_ready": False, "cache_policy": "cache_only_no_refresh_no_write",
        "limitations": ["Research assessment only; no Pending, Native Preview, order or fill.",
                        "A snapshot does not establish an ordered touch/retest or a persisted trigger history.",
                        "REVIEWABLE assesses this research scenario; incomplete events and unknown regulation/borrow/funding/broker eligibility remain explicit."]}

    market = None

    def finish(status, *reasons):
        result.update(status=status, reason_codes=list(reasons))
        # Do not include polling wall time: unchanged revision/evidence/state
        # yields the same observation identity and never appends a Journal row.
        result["observation_id"] = digest(jsonable_encoder({
            "revision_id": version.revision_id, "status": status, "reasons": reasons,
            "quote": {k: result["quote"].get(k) for k in ("trade_date", "quote_time", "trade_state", "source", "price_semantics")},
            "price_evidence": {k: result["quote"]["evidence"].get(k) for k in ("value", "source_at", "revision", "quality")}
                if result["quote"].get("evidence") else None, "price_condition": result["price_condition"],
            "confirmation": result["confirmation"], "confirmation_evidence": result.get("confirmation_evidence"),
            "left_reaction": result.get("left_reaction"),
            "research_hypothesis_warning": result.get("research_hypothesis_warning"),
            "math": result["setup_evaluation"], "eligibility": {
                k: result["eligibility"].get(k) for k in ("research_eligible", "regulation_eligible",
                    "current_price_eligible", "event_coverage_complete", "ineligibility_reason", "event_risk")
            } if result["eligibility"] else None,
        }, custom_encoder={Decimal: str}))
        # Screening progress can use a dated display quote even before a plan's
        # first valid session. Keep the plan result and its stricter checks intact.
        if version.market == "TW" and strategy.screening is not None:
            evidence = market if market is not None else read_research_price_evidence(db, version.symbol, now)
            result["research_summary"] = _screening_progress(db, version, now, evidence)
        return jsonable_encoder(result, custom_encoder={Decimal: str})

    left_followup = strategy.screening is not None and strategy.screening.reversal_evidence is not None
    if today > last and not left_followup:
        return finish("EXPIRED", "VALID_UNTIL_PASSED")
    if today < first:
        return finish("WAITING_PRICE", "VALID_FROM_NOT_REACHED")
    mid_daily = None
    if version.mid_swing is not None:
        from app.research.mid_swing import map_limitations, read_period_maps, _signed_score
        selection = SwingScreenRequest(stock_ids=(version.symbol,), direction="long" if strategy.direction == 1 else "short",
            as_of_trade_date=expected_daily_price_date(now=now), requested_at=now, horizon_sessions=10)
        if strategy.screening is not None:
            from app.research.screening_management import FrozenScreeningRisk
            try:
                policy = FrozenScreeningRisk.model_validate(snapshot.get("screening_settings"))
            except ValueError:
                return finish("DATA_UNKNOWN", "SCREENING_FROZEN_SETTINGS_UNKNOWN")
            selection = selection.model_copy(update={"minimum_turnover_twd": policy.minimum_turnover_twd})
        inputs = read_tw_swing_evidence(db, request=selection)
        mid_daily = assess_tw_swing_inputs(selection, inputs) if strategy.screening is not None else screen_tw_swing_candidates(selection, inputs)
        result.update(research_only=True, promotion_supported=False, holding_clock="simulated_fill_inclusive",
                      stop_policy=version.mid_swing.stop_policy)
        if not inputs or not mid_daily.coverage.complete:
            return finish("DATA_UNKNOWN", "MID_SWING_COMPLETED_DAILY_QUALITY_UNKNOWN")
        current = inputs[0]
        result["confirmation_evidence"] = {"basis_trade_date": selection.as_of_trade_date.isoformat(),
            "technical_revision": current.technical.technical_revision}
        if strategy.screening is None:
            weekly = read_period_maps(db, selection, inputs).get(version.symbol, {}).get("weekly")
            problems = map_limitations(current, weekly, "weekly", selection.as_of_trade_date, now)
            result["confirmation_evidence"].update(weekly_basis_revision=weekly.payload.get("basis_revision") if weekly else None,
                weekly_published_at=weekly.published_at.isoformat() if weekly and weekly.published_at else None)
            if problems:
                return finish("DATA_UNKNOWN", *problems)
            score = _signed_score((weekly.payload.get("technical") or {}).get("score"))
            if score is None or strategy.direction * score < 3:
                return finish("WAITING_RESEARCH", "WEEKLY_DIRECTION_NOT_CONFIRMED")
        else:
            result["confirmation_basis"] = "frozen_screening_structure_and_current_price"
            if strategy.screening.reversal_evidence is not None:
                from app.research.observation_screening import _event_points, _event_context
                from app.research.screening_left_reversal import reaction_evidence
                from app.market.technical_parameters import get_technical_analysis_parameters
                context = _event_context(current.bars, current.technical)
                if context["basis_ready"] and context["atr_usable"] and current.technical.decision_usable:
                    reaction = reaction_evidence(points=_event_points(current.bars, current.technical),
                        signal=strategy.screening, parameters=get_technical_analysis_parameters(), settings=policy, context=context)
                    result["left_reaction"] = reaction.model_dump(mode="json")
                else:
                    result["left_reaction"] = {"status": "data_unknown", "reason_codes": context["reason_codes"], "action": "review_only"}
                result["research_hypothesis_warning"] = close_invalidated(strategy, current.bars.bars[-1].close_price, include_warning=True)
            if close_invalidated(strategy, current.bars.bars[-1].close_price):
                return finish("INVALIDATED", "SCREENING_COMPLETED_CLOSE_BACK_INSIDE")
        completed = current.bars.bars[-1]
        extreme = completed.low_price if strategy.direction == 1 else completed.high_price
        if strategy.direction * (Decimal(str(extreme)) - Decimal(str(strategy.stop_price))) <= 0:
            return finish("INVALIDATED", "COMPLETED_DAILY_STRUCTURAL_STOP_TOUCHED")
    if today > last:
        return finish("EXPIRED", "VALID_UNTIL_PASSED")
    market = read_research_price_evidence(db, version.symbol, now)
    metric = Metric(kind="price", field="last_trade", timeframe="snapshot")
    price = market.values.get(metric.key)
    result["quote"] = {**market.price_evidence, "evidence": price.model_dump(mode="json") if price else None}
    usable = evaluate(Comparison(metric=metric, operator=">", value=0), market.values, now)
    if usable is Truth.UNKNOWN:
        return finish("DATA_UNKNOWN", "CURRENT_ACTUAL_TRADE_UNKNOWN")
    # Invalidation is assessed before entry, including a gap beyond the stop.
    sign = strategy.direction
    if sign * (price.value - Decimal(str(strategy.stop_price))) <= 0:
        if version.mid_swing is not None:
            return finish("DATA_UNKNOWN", "INTRADAY_STOP_OBSERVATION_ENTRY_BRACKET_UNUSABLE")
        return finish("INVALIDATED", "STOP_BREACHED")
    if strategy.entry_rule == "next_open":
        return finish("DATA_UNKNOWN", "UNSUPPORTED_MONITOR_ENTRY_RULE:next_open")
    operator = ">=" if strategy.entry_rule == "at_or_above" else "<="
    condition = evaluate(Comparison(metric=metric, operator=operator, value=Decimal(str(strategy.entry_price))), market.values, now)
    result["price_condition"] = condition.value
    if condition is Truth.FALSE:
        return finish("WAITING_PRICE", "ENTRY_CONDITION_FALSE")
    if strategy.management is not None:
        from app.research.screening_management import entry_quality_failure
        quality_failure = entry_quality_failure(strategy, price.value, policy)
        if quality_failure:
            return finish("WAITING_RESEARCH", quality_failure)
    try:
        # This is the current observed entry scenario, not the frozen entry R/R.
        result["setup_evaluation"] = evaluate_strategy(version.symbol, version.evidence.as_of_trade_date,
            strategy.model_copy(update={"entry_price": float(price.value)}), version.costs, horizon)
    except ValueError as exc:
        return finish("INVALIDATED", "CURRENT_SETUP_INVALID:" + str(exc))
    if strategy.screening is not None:
        minimum = snapshot.get("screening_setup", {}).get("minimum_weighted_gross_rr")
        staged = result["setup_evaluation"].get("staged_target_scenario")
        if minimum is None or not staged:
            return finish("DATA_UNKNOWN", "SCREENING_CURRENT_RR_UNKNOWN")
        if Decimal(str(staged["gross_rr"])) < Decimal(str(minimum)):
            return finish("WAITING_RESEARCH", "SCREENING_CURRENT_RR_BELOW_MINIMUM")
    stamp = EvidenceStamp(source=price.source, as_of=today, available_at=price.available_at,
                          status="current", source_ref=price.revision)
    try:
        request = EligibilityRequest(stock_id=version.symbol, market=market.price_evidence["market"],
            direction="long" if sign == 1 else "short", as_of_trade_date=version.evidence.as_of_trade_date,
            requested_at=now, entry_trade_date=today, horizon_sessions=horizon, quantity=strategy.shares,
            candidate_research_eligible=qualified,
            reference_price=EligibilityPrice.model_validate(reference) if reference else None,
            current_quote=EligibilityPrice(price=price.value, evidence=stamp, qualified=True))
        eligibility = evaluate_tw_trade_eligibility(request, read_tw_trade_eligibility_evidence(request, db=db))
    except ValueError as exc:
        return finish("DATA_UNKNOWN", "ELIGIBILITY_EVIDENCE_UNAVAILABLE:" + str(exc))
    result["eligibility"] = eligibility.model_dump(mode="json")
    if eligibility.research_eligible is False or eligibility.regulation_eligible is False or eligibility.current_price_eligible is False:
        return finish("INVALIDATED", *(r.code for r in eligibility.ineligibility_reason
                                      if r.axis in {"research", "regulation", "quote"}))
    if eligibility.research_eligible is not True or eligibility.current_price_eligible is not True:
        return finish("DATA_UNKNOWN", *(r.code for r in eligibility.ineligibility_reason
                                       if r.axis in {"research", "regulation", "quote", "events"}))
    confirmation = Truth.TRUE
    if strategy.mode == "confirmed" and strategy.screening is None:
        daily = mid_daily or build_tw_swing_screening_snapshot(db, request=SwingScreenRequest(
            stock_ids=(version.symbol,), as_of_trade_date=expected_daily_price_date(now=now), requested_at=now,
            horizon_sessions=horizon, direction=request.direction, mode="confirmed"))
        confirmation = (Truth.UNKNOWN if not daily.coverage.complete else Truth.TRUE
            if any(c.direction == request.direction and c.mode == "confirmed" and c.stage == "research_qualified"
                   for c in daily.candidates) else Truth.FALSE)
        result["confirmation_evidence"] = {**result.get("confirmation_evidence", {}),
            "basis_trade_date": daily.request.as_of_trade_date.isoformat(),
            "technical_revisions": sorted({a.basis.technical_revision for a in daily.assessments if a.basis.technical_revision}),
            "reason_codes": sorted({r.value for a in daily.assessments for r in a.reason_codes})}
    result["confirmation"] = confirmation.value
    if confirmation is Truth.UNKNOWN:
        return finish("DATA_UNKNOWN", "COMPLETED_DAILY_CONFIRMATION_UNKNOWN")
    if confirmation is Truth.FALSE:
        return finish("WAITING_CONFIRMATION", "COMPLETED_DAILY_CONFIRMATION_FALSE")
    return finish("REVIEWABLE", *(r.code for r in eligibility.ineligibility_reason
        if r.axis in {"regulation", "events", "borrow", "funding", "broker"}))
