"""Daily / explicit Mid-Swing research -> existing F03/F04 -> F05 Journal."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from collections import Counter
from decimal import Decimal
import json
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import FixedResearchResult, utc_now
from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market.trading_calendar import TAIWAN_TZ, next_taiwan_trading_day
from app.market.tw_swing_screening import (
    SwingScreenRequest, SwingPriceMapEvidence, read_tw_swing_evidence, screen_tw_swing_candidates, assess_tw_swing_inputs,
)
from app.market.tw_swing_prefilter import (
    SwingDiscoveryCheckpoint, SwingDiscoveryRequest, build_tw_swing_discovery_snapshot,
)
from app.market.taiwan_rules import taiwan_daily_price_release_at
from app.market.tw_trade_eligibility import (
    EligibilityPrice, EligibilityRequest, EvidenceStamp,
    evaluate_tw_trade_eligibility, read_tw_trade_eligibility_evidence,
)
from app.research.screening_contract import FIXED_SELECTION_LIMITS, SHORT_PRICE_ADVISORY
from app.research import trade_journal
from app.research import mid_swing
from app.research.trade_journal_http_service import JournalHttpError, _proposal_read, evaluate_strategy
from app.research.trade_proposal import (
    EvidenceItem, FrozenInput, MidSwingWindow, PaperCosts, PaperStrategy, PaperTarget,
    ProposalEvidence, canonical_json, content_hash,
)




class StockNomination(FrozenInput):
    market: Literal["TW", "US"] = Field(default="TW", exclude_if=lambda value: value == "TW")
    stock_ids: tuple[str, ...] = Field(min_length=1, max_length=5)
    direction: Literal["long", "short", "both"] = "both"
    horizon_sessions: Literal[10, 15, 20, 40] = 10
    strategy_profile: Literal["daily", "mid_swing", "multi_strategy"] = Field(default="daily", description="daily is US-only; TW uses current frozen multi_strategy observations or explicit mid_swing.", exclude_if=lambda value: value == "daily")
    risk: mid_swing.MidSwingRisk | None = Field(default=None, exclude_if=lambda value: value is None)
    entry_validity_sessions: int = Field(default=5, ge=1, le=20, strict=True, exclude_if=lambda value: value == 5)
    as_of_trade_date: date
    requested_at: AwareDatetime
    nomination_origin: Literal["USER_NOMINATION", "AI_NOMINATION", "OMI_SCREEN"] = "USER_NOMINATION"
    quantity: int = Field(default=1000, gt=0, strict=True)
    costs: PaperCosts = Field(default_factory=lambda: PaperCosts(version="research.nomination.costs.v1"))

    @model_validator(mode="after")
    def profile_scope(self):
        if self.market == "TW" and self.strategy_profile == "daily":
            raise ValueError("TW_DAILY_SELECTOR_RETIRED_USE_CURRENT_OBSERVATION_OR_MID_SWING")
        if self.strategy_profile in {"mid_swing", "multi_strategy"}:
            if self.market != "TW" or self.horizon_sessions not in {20, 40} or self.risk is None:
                raise ValueError("MID_SWING_REQUIRES_TW_20_OR_40_AND_RISK_BUDGET")
            if "quantity" in self.model_fields_set:
                raise ValueError("MID_SWING_QUANTITY_IS_RISK_DERIVED")
        elif self.horizon_sessions not in {10, 15} or self.risk is not None or "entry_validity_sessions" in self.model_fields_set:
            raise ValueError("DAILY_PROFILE_REQUIRES_10_OR_15_WITHOUT_MID_SWING_INPUTS")
        return self




@dataclass(frozen=True)
class PreparedObservationInputs:
    """Internal handoff from canonical observation reread to Journal CAS."""
    creation_id: str
    dependency_fingerprint: str
    input_revision: int
    external_revision: str
    historical_map: SwingPriceMapEvidence | None = None


def fixed_plan_attached(db, *, basis, stock_id, creation_id, evidence_hash):
    """Only a persisted, plan-ready fixed attachment extends a shared observation."""
    bindings = db.scalar(select(func.json_extract(FixedResearchResult.summary_json, "$.fixed_plan_bindings")).where(
        FixedResearchResult.basis == basis, FixedResearchResult.stock_id == stock_id,
        FixedResearchResult.status != "PAUSED"))
    return bool(evidence_hash and bindings and json.loads(bindings).get(creation_id) == evidence_hash)


def create_nominations(db: Session, request: StockNomination, *, automatic: bool = False,
                       discovery_context: dict | None = None,
                       screen_request: SwingScreenRequest | None = None,
                       observation_source: dict | None = None,
                       prepared_inputs: PreparedObservationInputs | None = None) -> dict:
    if prepared_inputs and (not observation_source or prepared_inputs.creation_id != observation_source["creation_id"]
                            or request.strategy_profile != "multi_strategy"):
        raise ValueError("PROGRAM_NOMINATION_OBSERVATION_CHANGED")
    if observation_source is not None and (request.market != "TW" or not automatic):
        raise ValueError("PROGRAM_NOMINATION_REQUIRES_AUTOMATIC_TW_ANALYSIS")
    if request.market == "US":
        from app.us_market.watchlist_research import create_nominations as create_us_nominations
        if "quantity" not in request.model_fields_set:
            request = request.model_copy(update={"quantity": 1})
        return create_us_nominations(db, request, automatic=automatic, discovery_context=discovery_context)
    now = utc_now()
    is_multi = request.strategy_profile == "multi_strategy"
    if is_multi and observation_source is None:
        raise JournalHttpError(422, "MULTI_STRATEGY_REQUIRES_FROZEN_OBSERVATION", "Select a frozen screening observation for program analysis.")
    if request.requested_at > now:
        raise JournalHttpError(422, "FUTURE_KNOWLEDGE_TIME", "Knowledge time cannot be in the future.")
    try:
        selection = screen_request or SwingScreenRequest(stock_ids=request.stock_ids, direction=request.direction, as_of_trade_date=request.as_of_trade_date, requested_at=request.requested_at, horizon_sessions=10)
    except ValueError as exc:
        raise JournalHttpError(422, "INVALID_NOMINATION", str(exc)) from exc
    rows, prepared = [], []
    fixed_research = False
    reconstructed = bool(prepared_inputs and prepared_inputs.historical_map is not None)
    entry_date = next_taiwan_trading_day(request.as_of_trade_date if reconstructed else now.astimezone(TAIWAN_TZ).date())
    # A Journal plan can start only after it has been recorded. Keep the
    # original entry session in replay, even when it is already in the past.
    historical_only = reconstructed and entry_date <= now.astimezone(TAIWAN_TZ).date()
    with db.begin():
        if observation_source is not None:
            versions = trade_journal.list_versions(db, creation_id=observation_source["creation_id"], as_of=now)
            source = versions[-1] if versions else None
            if (source is None or source.deleted_at is not None or source.contract_version != "research.observation.v1"
                    or source.evidence_hash != observation_source["evidence_hash"]
                    or request.stock_ids != (source.symbol,)
                    or request.direction != ("long" if source.strategy.direction == 1 else "short")):
                raise ValueError("PROGRAM_NOMINATION_OBSERVATION_CHANGED")
            if is_multi:
                from app.research.screening_frozen_settings import observation_policy
                screening_signal = source.strategy.screening
                if screening_signal is None or not screening_signal.plan_ready:
                    raise ValueError("SCREENING_SIGNAL_NOT_PLAN_READY")
                frozen = json.loads(source.evidence.items[0].snapshot_json)
                from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
                original = frozen["observation"]
                fixed_research = (original.get("research_evaluation_context") or {}).get("selection_scope") == "fixed_postclose"
                if prepared_inputs and prepared_inputs.dependency_fingerprint != original.get("dependency_fingerprint", ""):
                    raise ValueError("SCREENING_INPUT_CHANGED_BEFORE_PLAN")
                checked_revision = prepared_inputs.input_revision if prepared_inputs else original["input_revision"]
                checked_external = prepared_inputs.external_revision if prepared_inputs else original["external_revision"]
                if (read_input_revisions(db, [source.symbol]).get(source.symbol, 0) != checked_revision
                        or read_price_map_external_revision() != checked_external):
                    raise ValueError("SCREENING_INPUT_CHANGED_BEFORE_PLAN")
                screening_settings = observation_policy(source).screening
                if (request.as_of_trade_date != source.evidence.as_of_trade_date
                        or screening_settings.revision != screening_signal.settings_revision):
                    raise ValueError("SCREENING_SOURCE_PROVENANCE_MISMATCH")
                plan = screening_settings.plan
                if (request.horizon_sessions != plan.holding_sessions
                        or request.entry_validity_sessions != plan.entry_validity_sessions
                        or request.risk.risk_budget_twd != Decimal(str(plan.risk_budget_twd))
                        or request.risk.lot_size != plan.lot_size
                        or request.risk.max_notional_twd != Decimal(str(plan.max_notional_twd))):
                    raise ValueError("SCREENING_FROZEN_PLAN_SETTINGS_MISMATCH")
                selection = selection.model_copy(update={"minimum_turnover_twd": screening_settings.minimum_turnover_twd})
        inputs = read_tw_swing_evidence(db, request=selection, **({"include_published_map": False} if reconstructed else {}))
        if prepared_inputs and prepared_inputs.historical_map is not None:
            inputs = tuple(item.model_copy(update={"price_map": prepared_inputs.historical_map}) for item in inputs)
        period_maps = mid_swing.read_period_maps(db, request, inputs) if not is_multi else {}
        screen = assess_tw_swing_inputs(selection, inputs) if is_multi else screen_tw_swing_candidates(selection, inputs)
        by_id = {item.stock_id: item for item in inputs}
        for assessment in screen.assessments:
            item = by_id.get(assessment.stock_id)
            directions = ("long", "short") if request.direction == "both" else (request.direction,)
            for direction in directions:
                reasons = [r.value for r in assessment.reason_codes]
                reasons.extend(r.value for r in assessment.excluded_directions.get(direction, ()))
                if is_multi and not fixed_research and FIXED_SELECTION_LIMITS.intersection(reasons):
                    fixed_research = fixed_plan_attached(db, basis=source.evidence.as_of_trade_date,
                        stock_id=source.symbol, creation_id=source.creation_id, evidence_hash=source.evidence_hash)
                row = {"stock_id": assessment.stock_id, "direction": direction,
                       "status": "DATA_BLOCKED", "reason_codes": reasons, "proposal": None}
                row.update(strategy_profile=request.strategy_profile, horizon_sessions=request.horizon_sessions,
                           decision_usable=False, research_only=True, promotion_supported=False)
                if fixed_research and "SHORT_PRICE_CAP" in reasons:
                    row["research_warnings"] = [SHORT_PRICE_ADVISORY]
                rows.append(row)
                if is_multi and (screening_signal.reversal_evidence is not None or screening_signal.right_trend is not None or screening_signal.consolidation is not None):
                    from app.research.screening_setup import build_price_research
                    from app.market.tw_swing_screening import _daily_reasons, _structure_reasons
                    price_limits = [r.value for r in (*_daily_reasons(selection, item), *_structure_reasons(selection, item))] if item else ["LEFT_PRICE_MAP_UNKNOWN"]
                    row["price_research"] = build_price_research(item, screening_signal, screening_settings,
                        blocked=price_limits, fixed_research=fixed_research).model_dump(mode="json")
                creation_id = None
                existing_read = None
                if automatic:
                    creation_id = str(uuid5(NAMESPACE_URL, canonical_json([
                        ["omi.research.program", observation_source] if observation_source else "omi.research.swing", assessment.stock_id, direction,
                        "support_rebound" if direction == "long" else "resistance_rejection",
                        request.as_of_trade_date.isoformat(),
                        [mid_swing.STRATEGY_VERSION, request.horizon_sessions, request.risk.model_dump(mode="json"),
                         request.entry_validity_sessions],
                    ])))
                    if is_multi:
                        from app.research.screening_setup import plan_identity_parts
                        # One plan per event and parameter version, even when
                        # subsequent daily observations re-confirm the event.
                        creation_id = str(uuid5(NAMESPACE_URL, canonical_json([
                            "tw.screening.plan.v1", assessment.stock_id, direction,
                            screening_signal.family, screening_signal.event_id,
                            screening_signal.settings_revision,
                            frozen["observation"]["technical_parameter_revision"],
                            *plan_identity_parts(screening_signal),
                        ])))
                    if historical_only:
                        creation_id = str(uuid5(NAMESPACE_URL, canonical_json(["tw.screening.historical_research.v1",
                            observation_source, item.price_map.payload.get("dependency_fingerprint") or
                            item.price_map.payload["basis_revision"], entry_date.isoformat()])))
                    if trade_journal.expired(db, creation_id):
                        row.update(status="DELETED", reason_codes=["RESEARCH_SCREEN_EXPIRED"], deduplicated=True)
                        continue
                    versions = trade_journal.list_versions(db, creation_id=creation_id, as_of=now)
                    if versions:
                        if versions[-1].deleted_at is not None:
                            row.update(status="DELETED", reason_codes=["PROPOSAL_DELETED"], deduplicated=True)
                            continue
                        if historical_only:
                            historical = json.loads(versions[-1].evidence.items[0].snapshot_json)
                            row.update(status="HISTORICAL_RESEARCH", historical_ref={
                                "creation_id": versions[-1].creation_id, "revision_id": versions[-1].revision_id},
                                research_warnings=historical.get("research_warnings", []),
                                deduplicated=True, reason_codes=["HISTORICAL_ENTRY_SESSION_PASSED"])
                            continue
                        read = _proposal_read(versions[-1], now).model_dump(mode="json")
                        row.update(status="WAITING_PRICE" if (read["eligibility"] or {}).get("research_eligible") is True
                                   else "WAITING_RESEARCH", proposal=read, deduplicated=True)
                        # Reuse the immutable Journal head, but qualify this
                        # scan through the same current-evidence gates as a new
                        # nomination. Deduplication is not current eligibility.
                        existing_read = read
                        row["status"] = "WAITING_RESEARCH"
                # Missing Price Map, daily/corporate/receipt/technical evidence
                # stays blocked. Optional flow/liquidity limitations remain visible.
                optional = {"NO_SETUP", "LIQUIDITY_UNKNOWN", "INSTITUTIONAL_UNKNOWN",
                            "INSTITUTIONAL_COUNTER_EVIDENCE"}
                optional |= {"SHORT_PRICE_CAP", "LIQUIDITY_BELOW_MINIMUM"}
                if item is None or any(r not in optional for r in reasons):
                    continue
                if is_multi and not fixed_research and set(reasons) & FIXED_SELECTION_LIMITS:
                    row["research_outcome"] = "valid_no_setup"
                    continue
                selection_only = fixed_research and bool(reasons) and set(reasons) <= FIXED_SELECTION_LIMITS
                if selection_only:
                    # The general selector can return before it checks the structure.
                    from app.market.tw_swing_screening import _structure_reasons
                    structural = _structure_reasons(selection, item)
                    if structural:
                        row["reason_codes"] = [*reasons, *(r.value for r in structural)]
                        continue
                if not is_multi:
                    weekly = period_maps.get(item.stock_id, {}).get("weekly")
                    problems = mid_swing.map_limitations(item, weekly, "weekly",
                        request.as_of_trade_date, request.requested_at)
                    if problems:
                        row["reason_codes"] = [*reasons, *problems]
                        continue
                    if mid_swing._signed_score((weekly.payload.get("technical") or {}).get("score")) is None:
                        row["reason_codes"] = [*reasons, "WEEKLY_DIRECTION_SCORE_UNKNOWN"]
                        continue
                    if set(reasons) & {"SHORT_PRICE_CAP", "LIQUIDITY_BELOW_MINIMUM"}:
                        row["research_outcome"] = "valid_no_setup"
                        continue
                if automatic and not is_multi and not any(c.stock_id == item.stock_id and c.direction == direction
                                         and c.stage == "research_qualified" for c in screen.candidates):
                    row["reason_codes"] = [*reasons, "NO_QUALIFIED_DIRECTION_SETUP"]
                    row["research_outcome"] = "valid_no_setup"
                    continue
                candidate = next((c for c in screen.candidates
                    if c.stock_id == item.stock_id and c.direction == direction), None)
                if not is_multi and candidate is None:
                    row["reason_codes"] = [*reasons, "COMPLETED_DAILY_TIMING_SETUP_MISSING"]
                    row["research_outcome"] = "valid_no_setup"
                    continue
                basis = assessment.basis
                published = (item.price_map.knowledge_cutoff or item.price_map.published_at) if item.price_map else None
                receipts = [t for t in (basis.source_received_at, basis.source_fetched_at) if t is not None]
                if basis.source_event_at is None or not receipts or published is None:
                    row["reason_codes"] = [*reasons, "SOURCE_TIME_UNKNOWN"]
                    continue
                try:
                    if is_multi:
                        from app.research.screening_setup import build_setup
                        mid_setup = build_setup(item, screening_signal, screening_settings.plan, request.risk,
                            quality=screening_settings.quality, directions=screening_settings.directions)
                    else:
                        mid_setup = (mid_swing.build_setup(item, direction, period_maps.get(item.stock_id, {}),
                            request.risk, request.as_of_trade_date, request.requested_at))
                    if mid_setup:
                        entry, stop, tp1, tp2 = mid_setup["prices"]
                        zones, quantity = mid_setup["selected_zones"], mid_setup["shares"]
                    fractions = ([q / quantity for q in mid_setup["risk"]["exit_shares"]])
                    if direction == "short" and max(entry, float(item.bars.bars[-1].close_price)) >= selection.short_price_cap:
                        if is_multi and not fixed_research and not FIXED_SELECTION_LIMITS.intersection(reasons):
                            fixed_research = fixed_plan_attached(db, basis=source.evidence.as_of_trade_date,
                                stock_id=source.symbol, creation_id=source.creation_id, evidence_hash=source.evidence_hash)
                        if not fixed_research:
                            raise ValueError("SHORT_PRICE_CAP")
                        row["research_warnings"] = [SHORT_PRICE_ADVISORY]
                    strategy = PaperStrategy(version=mid_swing.STRATEGY_VERSION, direction=1 if direction == "long" else -1,
                        mode="aggressive" if is_multi else candidate.mode if candidate else "aggressive",
                        entry_rule=mid_setup["entry_rule"] if is_multi else "at_or_below" if direction == "long" else "at_or_above",
                        entry_price=entry, stop_price=stop, targets=(PaperTarget(price=tp1, fraction=fractions[0]),
                            PaperTarget(price=tp2, fraction=fractions[1])), shares=quantity,
                        thesis=("等待回測支撐帶；觸價後仍待回升確認" if direction == "long"
                                else "等待反彈壓力帶；觸價後仍待受阻確認"),
                        counter_evidence=(f"{'週線結構與 ATR 緩衝停損'}：{stop}",
                            *reasons, *(mid_setup["limitations"] if mid_setup else ())),
                        **({"screening": screening_signal,
                            **({"management": mid_setup["management"]} if "management" in mid_setup else {})} if is_multi else {}))
                    if is_multi:
                        strategy = strategy.model_copy(update={"version": f"tw.screening.{screening_signal.family}.v{screening_signal.plan_version}",
                            "mode": "confirmed" if screening_settings.quality and screening_signal.metrics.get("entry_mode") != "structure_probe" else "aggressive",
                            "thesis": screening_signal.label, "counter_evidence": (*screening_signal.counter_evidence, *mid_setup["limitations"])})
                    math = evaluate_strategy(item.stock_id, request.as_of_trade_date, strategy, request.costs,
                                             request.horizon_sessions)
                    eligibility_request = EligibilityRequest(stock_id=item.stock_id, market=item.market,
                        direction=direction, as_of_trade_date=request.as_of_trade_date, requested_at=request.requested_at,
                        entry_trade_date=entry_date,
                        horizon_sessions=request.horizon_sessions, quantity=quantity,
                        candidate_research_eligible=assessment.status == "qualified",
                        reference_price=EligibilityPrice(price=Decimal(str(item.bars.bars[-1].close_price)), qualified=True,
                            evidence=EvidenceStamp(source="completed_daily", as_of=request.as_of_trade_date,
                                available_at=assessment.basis.source_event_at, status="current")))
                    eligibility = evaluate_tw_trade_eligibility(eligibility_request,
                        read_tw_trade_eligibility_evidence(eligibility_request, db=db))
                    strategy = strategy.model_copy(update={
                        "paper_eligibility": "eligible" if eligibility.research_eligible is True else
                            "ineligible" if eligibility.research_eligible is False else "unknown",
                        "qualification_refs": ("research.stock_nomination.v1",)})
                except ValueError as exc:
                    row["reason_codes"] = [*reasons, str(exc)]
                    if is_multi and str(exc) == "SCREENING_LIQUIDITY_HISTORY_UNKNOWN":
                        row["research_outcome"] = "data_blocked"
                    elif is_multi and str(exc).startswith("SCREENING_"):
                        row["research_outcome"] = "valid_no_setup"
                    if str(exc) in {'WEEKLY_STRUCTURAL_STOP_MISSING', 'TWO_DISTINCT_HIGHER_TIMEFRAME_TARGETS_MISSING', 'SHORT_PRICE_CAP', 'STRUCTURAL_STOP_NOT_POSITIVE', 'RISK_BUDGET_BELOW_TWO_EXIT_SHARES'}:
                        row["research_outcome"] = "valid_no_setup"
                    if (not is_multi and str(exc) == 'WEEKLY_DIRECTION_NOT_CONFIRMED' and (mid_swing._signed_score((weekly.payload.get('technical') or {}).get('score')) is not None)):
                        row["research_outcome"] = "valid_no_setup"
                    continue
                # Preserve the cash-market decision, including borrow, funding and
                # reference price. A paper research plan can carry that restriction.
                research_limits = {r.code for r in eligibility.ineligibility_reason if r.axis == "research"} if fixed_research else set()
                fixed_plan = (fixed_research and (assessment.status == "qualified" or selection_only)
                    and eligibility.research_eligible != "unknown" and
                    (eligibility.research_eligible is True or
                     bool(research_limits) and research_limits <= {"SHORT_REFERENCE_PRICE_CAP", "CANDIDATE_NOT_QUALIFIED"}))
                if fixed_plan:
                    row["research_plan_available"] = True
                if existing_read is not None:
                    usable = (assessment.status == "qualified" and eligibility.research_eligible is True
                        and (existing_read["eligibility"] or {}).get("research_eligible") is True)
                    row.update(decision_usable=usable,
                        status="WAITING_PRICE" if usable else "WAITING_RESEARCH",
                        reason_codes=[*reasons, *mid_setup["limitations"]])
                    continue
                if observation_source is not None and not fixed_plan and (assessment.status != "qualified" or eligibility.research_eligible is not True):
                    row["reason_codes"] = [*reasons, "PROGRAM_RESEARCH_ELIGIBILITY_NOT_CONFIRMED"]
                    continue
                snapshot = {"request": request.model_dump(mode="json", exclude={"quantity"}), "assessment": assessment.model_dump(mode="json"),
                            "candidate": candidate.model_dump(mode="json") if candidate else None,
                            "selected_zones": zones, "price_map": item.price_map.model_dump(mode="json"),
                            "setup_evaluation": math, "eligibility": eligibility.model_dump(mode="json")}
                if row.get("research_warnings"):
                    snapshot["research_warnings"] = row["research_warnings"]
                if reconstructed:
                    snapshot["source_time_semantics"] = {
                        "source_available_at": "input_availability_upper_bound",
                        "received_at": "latest_observed_daily_receipt",
                        "computed_at": item.price_map.computed_at.isoformat()}
                if mid_setup:
                    snapshot["screening_setup" if is_multi else "mid_swing"] = mid_setup
                if row.get("price_research"):
                    snapshot["price_research"] = row["price_research"]
                if is_multi:
                    snapshot["screening_settings"] = screening_settings.model_dump(mode="json")
                if discovery_context is not None:
                    snapshot["discovery"] = discovery_context
                if observation_source is not None:
                    snapshot["observation_source"] = observation_source
                if historical_only:
                    snapshot["historical_research"] = {"basis_date": str(request.as_of_trade_date),
                        "entry_trade_date": str(entry_date), "execution_ready": False,
                        "reason_codes": ["HISTORICAL_ENTRY_SESSION_PASSED"]}
                evidence = ProposalEvidence(as_of_trade_date=request.as_of_trade_date, cutoff=request.requested_at,
                    price_basis=item.bars.bars[-1].price_basis or "unadjusted",
                    items=(EvidenceItem(source_ref="research.stock_nomination.v1",
                        source_available_at=max(basis.source_event_at, published,
                            *(period_maps[item.stock_id][f].published_at for f in ("weekly", "monthly")
                               if not is_multi and f in period_maps[item.stock_id] and (not mid_swing.map_limitations(item, period_maps[item.stock_id][f], f, request.as_of_trade_date, request.requested_at)))),
                        received_at=max(receipts) if reconstructed else max(*receipts, published),
                        data_revision=content_hash(snapshot), snapshot_json=canonical_json(snapshot)),))
                if historical_only:
                    prepared.append((row, dict(symbol=item.stock_id, evidence=evidence,
                        creation_id=creation_id, now=now, strategy=source.strategy)))
                    row.update(status="HISTORICAL_RESEARCH", reason_codes=[*reasons, "HISTORICAL_ENTRY_SESSION_PASSED"])
                    continue
                write_args = dict(symbol=item.stock_id, evidence=evidence,
                    strategy=strategy, costs=request.costs, effective_at=now, now=now,
                    change_reason=request.nomination_origin, creation_id=creation_id,
                    workflow_origin="PROGRAM_NOMINATION" if observation_source else None,
                    **({"horizon_sessions": request.horizon_sessions, "mid_swing": MidSwingWindow(
                        holding_sessions=request.horizon_sessions, entry_validity_sessions=request.entry_validity_sessions)}))
                prepared.append((row, write_args))
                row.update(status="WAITING_PRICE" if eligibility.research_eligible is True else "WAITING_RESEARCH",
                    entry_range={"lower": zones[0]["lower_bound"], "upper": zones[0]["upper_bound"]},
                    eligibility=eligibility.model_dump(mode="json"),
                    deduplicated=False,
                    rr_preference_met=all(Decimal(t["gross_rr"]) >= 2 for t in math["target_scenarios"]))
                row.update(decision_usable=assessment.status == "qualified" and eligibility.research_eligible is True,
                           reason_codes=[*reasons, *mid_setup["limitations"]])
    if prepared:
        # All expensive evidence/strategy calculation has finished. A writer
        # reservation precedes current-source and deterministic identity checks.
        with db.begin():
            trade_journal.reserve_write(db)
            if observation_source is not None:
                current = trade_journal.list_versions(db, creation_id=source.creation_id, as_of=utc_now())
                if not current or current[-1].revision_id != source.revision_id or current[-1].deleted_at is not None:
                    raise ValueError("PROGRAM_NOMINATION_OBSERVATION_CHANGED")
                if is_multi and (read_input_revisions(db, [source.symbol]).get(source.symbol, 0) != checked_revision
                        or read_price_map_external_revision() != checked_external):
                    raise ValueError("SCREENING_INPUT_CHANGED_BEFORE_PLAN")
            for row, write_args in prepared:
                identity = write_args["creation_id"]
                if identity and trade_journal.expired(db, identity):
                    row.update(status="DELETED", reason_codes=["RESEARCH_SCREEN_EXPIRED"], decision_usable=False, deduplicated=True)
                    continue
                versions = trade_journal.list_versions(db, creation_id=identity, as_of=utc_now()) if identity else ()
                if versions and versions[-1].deleted_at is not None:
                    row.update(status="DELETED", reason_codes=["PROPOSAL_DELETED"], decision_usable=False, deduplicated=True)
                    continue
                if historical_only:
                    version = versions[-1] if versions else trade_journal.create_observation(db, **write_args)
                    if versions:
                        row["research_warnings"] = json.loads(version.evidence.items[0].snapshot_json).get("research_warnings", [])
                    row.update(historical_ref={"creation_id": version.creation_id, "revision_id": version.revision_id},
                               deduplicated=bool(versions))
                    continue
                version = versions[-1] if versions else trade_journal.create_proposal(db, **write_args)
                row.update(proposal=_proposal_read(version, now).model_dump(mode="json"), deduplicated=bool(versions))
    return {"status": "saved" if any(r["proposal"] or r.get("historical_ref") for r in rows) else "DATA_BLOCKED",
            "nomination_origin": request.nomination_origin, "scenarios": rows,
            "coverage": screen.coverage.model_dump(mode="json"), "execution_ready": False}


def _mid_swing_research_coverage(rows, stock_ids, directions=("long", "short")):
    """Count scenarios and distinct stocks separately; missing rows stay blocked."""
    by_stock = {symbol: [] for symbol in stock_ids}
    for row in rows:
        if row.get("decision_usable") is True:
            row["research_outcome"] = "valid_completed"
        elif row.get("research_outcome") != "valid_no_setup":
            row["research_outcome"] = "data_blocked"
        by_stock.setdefault(row["stock_id"], []).append(row)
    outcomes = {}
    for symbol, scenarios in by_stock.items():
        valid = {row["direction"] for row in scenarios} == set(directions) and all(row["research_outcome"] in {
            "valid_completed", "valid_no_setup"} for row in scenarios)
        outcomes[symbol] = ("valid_no_setup" if valid and all(
            row["research_outcome"] == "valid_no_setup" for row in scenarios) else
            "valid_completed" if valid else "data_blocked")
    blocked = [row for row in rows if row["research_outcome"] == "data_blocked"]
    return {"scope": "selected_detail_scenarios", "considered": len(rows),
        "qualified": sum(row.get("decision_usable") is True for row in rows),
        "valid_no_setup": sum(row["research_outcome"] == "valid_no_setup" for row in rows),
        "data_unknown": sum(any(token in reason for token in (
            "MISSING", "UNKNOWN", "NOT_USABLE", "STALE", "AFTER_CUTOFF", "NOT_COMPUTED")
            for reason in row["reason_codes"]) for row in blocked),
        "blocked": len(blocked), "stock_considered": len(by_stock),
        "stock_valid_completed": sum(outcome != "data_blocked" for outcome in outcomes.values()),
        "stock_valid_no_setup": sum(outcome == "valid_no_setup" for outcome in outcomes.values()),
        "stock_data_blocked": sum(outcome == "data_blocked" for outcome in outcomes.values()),
        "stock_data_unknown": sum(not scenarios or any(row["research_outcome"] == "data_blocked"
            and any(token in reason for token in ("MISSING", "UNKNOWN", "NOT_USABLE", "STALE", "AFTER_CUTOFF", "NOT_COMPUTED")
                    for reason in row["reason_codes"]) for row in scenarios)
            or {row["direction"] for row in scenarios} != set(directions) for scenarios in by_stock.values()),
        "stock_outcomes": outcomes,
        "complete": bool(outcomes) and all(outcome != "data_blocked" for outcome in outcomes.values()),
        "reason_counts": dict(Counter(reason for row in rows for reason in set(row["reason_codes"])))}


def discover_trade_proposals(db: Session, request: SwingDiscoveryRequest, *,
                            checkpoint: SwingDiscoveryCheckpoint | None = None) -> dict:
    """One bounded G4 continuation; original prefilter owns ranking and resume.

    The scheduler/caller retains its existing JSON checkpoint. Journal is the
    only proposal store; a repeated basis reuses the existing proposal head.
    """
    if request.strategy_profile != "mid_swing":
        raise JournalHttpError(422, "TW_DAILY_SELECTOR_RETIRED", "Use current strategy observations or explicit Mid-Swing research.")
    if request.requested_at < taiwan_daily_price_release_at(request.as_of_trade_date):
        raise JournalHttpError(422, "DAILY_NOT_RELEASED", "Completed daily evidence has not been released.")
    if request.requested_at > utc_now():
        raise JournalHttpError(422, "FUTURE_KNOWLEDGE_TIME", "Knowledge time cannot be in the future.")
    # Close the read transaction before entering G3's existing write boundary.
    with db.begin():
        discovery = build_tw_swing_discovery_snapshot(db, request=request, checkpoint=checkpoint, with_detail=True)
    context = {"snapshot_id": discovery.snapshot_id, "feature_revision": discovery.feature_revision,
               "coverage": discovery.coverage.model_dump(mode="json"),
               "sample_only": discovery.coverage.sample_only, "research_sample_only": True}
    if request.strategy_profile == "mid_swing":
        context["qualification_basis"] = "daily_prefilter_and_timing_only"
    rows = []
    for batch in discovery.detail_batches:
        for start in range(0, len(batch.request.stock_ids), 5):
            nominated = create_nominations(db, StockNomination(
                stock_ids=batch.request.stock_ids[start:start + 5], direction=request.direction,
                horizon_sessions=request.horizon_sessions, as_of_trade_date=request.as_of_trade_date,
                requested_at=request.requested_at, nomination_origin="OMI_SCREEN",
                **({"strategy_profile": "mid_swing", "risk": request.risk,
                    "entry_validity_sessions": request.entry_validity_sessions}
                   if request.strategy_profile == "mid_swing" else {})),
                automatic=True, discovery_context=context,
                screen_request=request.detail_request(batch.request.stock_ids[start:start + 5]))
            rows.extend(nominated["scenarios"])
    blocked = sum(row["proposal"] is None for row in rows)
    result = {"status": "in_progress" if discovery.status == "in_progress" else
            "partial" if not discovery.coverage.quality_complete or blocked else "ready",
            "basis_trade_date": request.as_of_trade_date.isoformat(), "nomination_origin": "OMI_SCREEN",
            **context, "checkpoint": discovery.checkpoint.model_dump(mode="json"),
            "request": request.model_dump(mode="json"), "candidates": rows,
            "created": sum(row["proposal"] is not None and not row["deduplicated"] for row in rows),
            "deduplicated": sum(row.get("deduplicated", False) for row in rows), "data_blocked": blocked,
            "limitations": list(discovery.limitations), "execution_ready": False}
    if request.strategy_profile == "mid_swing":
        coverage = _mid_swing_research_coverage(rows, [symbol for batch in discovery.detail_batches
            for symbol in batch.request.stock_ids], ("long", "short") if request.direction == "both" else (request.direction,))
        result.update(strategy_profile="mid_swing", holding_horizon_sessions=request.horizon_sessions,
            research_only=True, promotion_supported=False,
            mid_swing_coverage=coverage)
        result["data_blocked"] = coverage["blocked"]
        if discovery.status != "in_progress" and discovery.coverage.quality_complete and coverage["complete"]:
            result["status"] = "ready"
        if result["status"] == "ready" and not coverage["complete"]:
            result["status"] = "partial"
    return result


class MidSwingDiscoveryRequest(SwingDiscoveryRequest):
    strategy_profile: Literal["mid_swing"] = "mid_swing"
    horizon_sessions: Literal[20, 40] = 20


class ProposalDiscovery(FrozenInput):
    request: MidSwingDiscoveryRequest
    checkpoint: SwingDiscoveryCheckpoint | None = None


def discover_proposals_command(db: Session, command: ProposalDiscovery) -> dict:
    """Explicit bounded command over G4; GET remains cache-only with no saves."""
    try:
        return discover_trade_proposals(db, command.request, checkpoint=command.checkpoint)
    except ValueError as exc:
        raise JournalHttpError(422, "INVALID_DISCOVERY", str(exc)) from exc
