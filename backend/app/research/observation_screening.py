"""Liquidity-qualified technical observations; no trading plan or provider IO."""
from __future__ import annotations

from datetime import datetime, time
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field

from app.db.models import utc_now
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_evidence import period_research_input_requirement
from app.market.technical_indicator_gateway import DAILY_INDICATOR_INPUT_BARS
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_service import TaiwanBarService
from app.market.tw_technical_service import TaiwanTechnicalService
from app.research.trade_proposal import (
    FrozenInput, EvidenceItem, ObservationStrategy, ProposalEvidence, canonical_json, content_hash,
)
from app.settings.store import get_setting_payload, save_setting_payload
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal, DIRECTION_POLICY

SETTING_KEY = "tw_observation_screening"


def observation_directions(assessment, allowed):
    """Right and objective consolidation research precede short-price eligibility.

    The scheduler already qualified the stock's completed daily/liquidity input.
    Preserve direction eligibility for LEFT and independent volume events.
    """
    allowed = set(allowed)
    signals = assessment.get("signals", ())
    independent = {{1: "long", -1: "short", 0: "neutral"}[s["direction"]] for s in signals
        if s.get("right_trend") or s.get("consolidation")}
    if independent:
        assessment["signals"] = [s for s in signals if s.get("right_trend") or s.get("consolidation") or
            {1: "long", -1: "short", 0: "neutral"}[s["direction"]] in allowed or s["direction"] == 0 and allowed]
    assessment["qualified_directions"] = [side for side in assessment["qualified_directions"]
        if side in allowed | independent or side == "neutral" and allowed]
    return tuple(sorted(allowed | independent))


class TaiwanObservationSettings(FrozenInput):
    automatic_analysis: bool = True
    screening: MultiStrategySettings = Field(default_factory=MultiStrategySettings)

    @property
    def revision(self):
        return content_hash({"policy": DIRECTION_POLICY, **self.model_dump(mode="json")})


def read_settings(db=None, *, market="TW"):
    if market not in {"TW", "US"}:
        raise ValueError("UNSUPPORTED_RESEARCH_MARKET")
    from app.us_market.observation_scoring import USObservationSettings
    model = USObservationSettings if market == "US" else TaiwanObservationSettings
    return model.model_validate(get_setting_payload(
        SETTING_KEY if market == "TW" else "us_observation_screening", db=db, fallback_on_error=False) or {})


def update_settings(db, payload, *, market="TW"):
    from app.us_market.observation_scoring import USObservationSettings
    if market not in {"TW", "US"}:
        raise ValueError("UNSUPPORTED_RESEARCH_MARKET")
    model = TaiwanObservationSettings if market == "TW" else USObservationSettings
    parsed = model.model_validate(payload.model_dump(mode="json"))
    if market == "TW":
        from app.research.fixed_roster import retain_previous_policy
        previous = read_settings(db)
        if previous.revision != parsed.revision:
            retain_previous_policy(db, previous, utc_now().astimezone(TAIWAN_TZ).date())
    save_setting_payload(db, SETTING_KEY if market == "TW" else "us_observation_screening", parsed.model_dump(mode="json"),
        description=f"{market} current research selection settings.")
    return {"policy": DIRECTION_POLICY if market == "TW" else "us.observation.screening.v1",
        "revision": parsed.revision, "settings": parsed.model_dump(mode="json")}


def evaluate_observation(db, *, stock_id, basis, cutoff, frozen_policy=None):
    return _evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
        parameters=get_technical_analysis_parameters(), policy=frozen_policy or read_settings(db))


def reusable_observation_assessment(db, *, assessment, stock_id, basis, cutoff, frozen_policy=None):
    """Reuse a failed append only after the canonical inputs still match exactly."""
    if (not assessment or assessment.get("checkpoint_projection") or not assessment.get("decision_usable")
            or assessment.get("stock_id") != stock_id or assessment.get("basis_date") != str(basis)):
        return None
    policy = frozen_policy or read_settings(db)
    parameters = get_technical_analysis_parameters()
    if (policy.revision != assessment.get("settings_revision")
            or parameters.revision != assessment.get("technical_parameter_revision")):
        return None
    observed = _evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
        parameters=parameters, policy=policy, inputs_only=True)
    keys = ("input_revision", "external_revision", "technical_revisions")
    if observed["decision_usable"] and all(observed[key] == assessment.get(key) for key in keys):
        return assessment
    return None


def save_observation(db, *, stock_id, basis, cutoff, assessment, directions=("long", "short")):
    """Freeze current strategy events independently of trade-plan readiness."""
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.research import trade_journal
    from app.research.trade_journal_http_service import _proposal_read
    if assessment.get("policy") != DIRECTION_POLICY:
        raise ValueError("RETIRED_SCREENING_POLICY")
    if not assessment["decision_usable"]:
        raise ValueError("OBSERVATION_TECHNICAL_INPUT_NOT_USABLE")
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("OBSERVATION_UNEXPECTED_WRITES")
    db.rollback()  # End only this owner's read phase before reserving the writer.
    with db.begin():
        trade_journal.reserve_write(db)
        revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
        external = read_price_map_external_revision()
        context = assessment.get("research_evaluation_context") or {}
        if context.get("mode") == "historical_reconstruction":
            from app.research.screening_frozen_settings import parse_frozen_settings
            current_policy = parse_frozen_settings(assessment["settings"], expected_revision=assessment["settings_revision"])
            if context.get("basis_trade_date") != str(basis) or context.get("settings_revision") != current_policy.revision:
                raise ValueError("HISTORICAL_RESEARCH_CONTEXT_MISMATCH")
        else:
            current_policy = read_settings(db)
        if (revision != assessment["input_revision"] or external != assessment["external_revision"]
                or current_policy.revision != assessment["settings_revision"]):
            raise ValueError("OBSERVATION_INPUT_REVISION_CHANGED")
        result = {"created": 0, "deduplicated": 0, "candidates": [], "data_blocked": 0}
        now = utc_now()
        signals = [ScreeningSignal.model_validate(value) for value in assessment.get("signals", [])]
        if any(s.basis_date != basis or s.settings_revision != current_policy.screening.revision for s in signals):
            raise ValueError("SCREENING_SIGNAL_PROVENANCE_MISMATCH")
        selections = [( {1: "long", -1: "short", 0: "neutral"}[signal.direction], signal) for signal in signals]
        for direction, signal in selections:
            if direction not in directions and not (direction == "neutral" and directions):
                continue
            identity = str(uuid5(NAMESPACE_URL, canonical_json([DIRECTION_POLICY,
                stock_id, str(basis), direction, assessment["settings_revision"], assessment["technical_parameter_revision"],
                *([signal.family, signal.event_id, assessment["technical_revisions"]] if signal else [])])))
            versions = trade_journal.list_versions(db, creation_id=identity, as_of=now)
            if versions and versions[-1].deleted_at is not None:
                continue
            frozen_assessment = assessment
            if any(s.event_history is not None for s in signals):
                # Full event studies belong to their own frozen observation. Do not
                # copy every study into every other direction's evidence payload.
                frozen_assessment = {**assessment, "signals": [s.model_dump(mode="json", exclude={"event_history"}) for s in signals]}
            snapshot = {"request": {"nomination_origin": "OMI_SCREEN", "strategy_profile": "observation"},
                "identity": {"market": "TW", "stock_id": stock_id, "stock_name": assessment.get("stock_name")},
                "assessment": {"status": "observation_qualified", "reason_codes": []},
                "observation": frozen_assessment, "price_map_status": "not_required_for_observation",
                "trade_structure": {"status": "pending_confirmation", "reason_codes": ["SEPARATE_TRADE_REVIEW_REQUIRED"]},
                "execution_ready": False}
            if signal:
                snapshot["screening"] = signal.model_dump(mode="json")
                snapshot["assessment"] = {"status": signal.state, "reason_codes": list(signal.reason_codes)}
            if versions:
                version = versions[-1]
                result["deduplicated"] += 1
            else:
                evidence = ProposalEvidence(as_of_trade_date=basis, cutoff=cutoff, price_basis="completed_reference_adjusted",
                    items=(EvidenceItem(source_ref="research.stock_nomination.v1", source_available_at=cutoff,
                        received_at=cutoff, data_revision=content_hash(snapshot), snapshot_json=canonical_json(snapshot)),))
                version = trade_journal.create_observation(db, symbol=stock_id, evidence=evidence, creation_id=identity, now=now,
                    strategy=ObservationStrategy(direction=signal.direction,
                        version="tw.research.observation.v2", screening=signal,
                        thesis=signal.label,
                        qualification_refs=("research.stock_nomination.v1",)))
                result["created"] += 1
            result["candidates"].append({"stock_id": stock_id, "direction": direction, "status": "OBSERVATION_QUALIFIED",
                "reason_codes": [], "proposal": _proposal_read(version, now).model_dump(mode="json")})
    return result


def _evaluate_screening(db, *, stock_id, basis, cutoff, parameters, policy, inputs_only=False, swing_inputs=None):
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.research.multi_strategy import evaluate_screens
    from app.research import trade_journal
    from app.db.models import StockMaster
    from fastapi.encoders import jsonable_encoder

    revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
    external = read_price_map_external_revision()
    bars = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
        to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
        include_partial=False, limit=DAILY_INDICATOR_INPUT_BARS, price_view="analysis", analysis_anchor=basis)
    engine = TaiwanTechnicalService()
    # Base qualification has no indicator warmup. Each family then consumes
    # the technical owner's method availability; MA must not suppress volume.
    baseline = engine.calculate(bars, parameters=parameters, method_ids=frozenset())
    method_ids = {"ma", "atr_dmi_adx"} if policy.screening.reversal.enabled or policy.screening.directions else {"atr_dmi_adx"}
    if policy.screening.consolidation is not None:
        method_ids.add("donchian_bollinger")
    technical = engine.calculate(bars, parameters=parameters, method_ids=frozenset(method_ids))
    missing = []
    if not baseline.decision_usable:
        missing.append("DAILY_TECHNICAL_NOT_USABLE")
    if not technical.points or str(technical.points[-1].get("time"))[:10] != str(basis):
        missing.append("DAILY_BASIS_MISMATCH")
    signals, families = [], {}
    if not missing and not inputs_only:
        methods = technical.availability.methods if technical.availability else {}
        unavailable = {name for name, method in {"ma": "ma", "atr": "atr_dmi_adx"}.items() if method not in methods
            or not methods[method].research_usable or methods[method].reason_codes}
        # Technical points intentionally omit OHLC fields. Join the exact
        # canonical series used by that calculation, never a second raw read.
        canonical = {bar.start_at.astimezone(TAIWAN_TZ).date().isoformat(): bar for bar in bars.bars}
        points = []
        for point in technical.points:
            bar = canonical[str(point["time"])[:10]]
            points.append({**point, "open": float(bar.open_price), "high": float(bar.high_price),
                "low": float(bar.low_price), "close": float(bar.close_price),
                "volume": float(bar.volume.value) if bar.volume is not None else None,
                "turnover": float(bar.turnover_value) if bar.turnover_value is not None else None})
        if "atr" in unavailable:
            points = [{**point, "atr": {}} for point in points]
        blocked = {family: ["SCREENING_METHOD_NOT_USABLE:" + method for method in required if method in unavailable]
            for family, required in {"reversal": ("atr",), "range": ("atr",), "trend": ("ma", "atr")}.items()
            if any(method in unavailable for method in required)}
        advanced = engine.calculate_advanced(points=points, canonical_points=points, benchmark_points=[],
            parameters=parameters, requested_capabilities={"technical.swings"}) if (
                policy.screening.reversal.enabled and "reversal" not in blocked
                or policy.screening.directions and policy.screening.directions.trend_enabled and "trend" not in blocked) else {}
        previous = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
            symbol=stock_id, screening_family="range", before_basis=basis,
            screening_settings_revision=policy.screening.revision, observations_only=True)
        old = previous[0].strategy.screening if previous else None
        volume = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
            symbol=stock_id, screening_family="volume", before_basis=basis,
            event_subtype="volume_anomaly",
            screening_settings_revision=policy.screening.revision, observations_only=True) if policy.screening.quality else []
        accumulation = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
            symbol=stock_id, event_subtype="accumulation_launch", before_basis=basis,
            screening_settings_revision=policy.screening.revision, observations_only=True) if policy.screening.accumulation else []
        reversals = []
        if policy.screening.left_reversal is not None:
            for direction in ("long", "short"):
                heads = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
                    symbol=stock_id, screening_family="reversal", direction=direction, before_basis=basis,
                    screening_settings_revision=policy.screening.revision, observations_only=True)
                reversals.extend(head.strategy.screening for head in heads)
        previous_trends = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=2, offset=0, market="TW",
            symbol=stock_id, screening_family="trend", before_basis=basis,
            screening_settings_revision=policy.screening.revision, observations_only=True) if policy.screening.directions else ()
        signals, families = evaluate_screens(symbol=stock_id, points=points, swings=advanced.get("swings", {}),
            parameters=parameters, settings=policy.screening, previous_range=old, blocked_families=blocked,
            previous_volume=volume[0].strategy.screening if volume else None,
            previous_accumulation=accumulation[0].strategy.screening if accumulation else None,
            previous_reversals=reversals, previous_trends=tuple(v.strategy.screening for v in previous_trends),
            event_context=_event_context(bars, technical))
        if any(s.reversal_evidence is not None or s.right_trend is not None or s.consolidation is not None for s in signals):
            from app.market.tw_swing_screening import (
                SwingScreenRequest, read_tw_swing_evidence, _structure_reasons, _daily_reasons,
            )
            from app.research.screening_setup import build_price_research, align_right_price_map
            selection = SwingScreenRequest(stock_ids=(stock_id,), as_of_trade_date=basis, requested_at=cutoff, horizon_sessions=10)
            items = swing_inputs if swing_inputs is not None else read_tw_swing_evidence(db, request=selection)
            item = items[0] if items else None
            problems = [r.value for r in (*_daily_reasons(selection, item), *_structure_reasons(selection, item))] if item else ["LEFT_PRICE_MAP_UNKNOWN"]
            signals = [align_right_price_map(item, s, blocked=problems).model_copy(
                update={"price_research": build_price_research(item, s, policy.screening, blocked=problems)})
                if s.reversal_evidence is not None or s.right_trend is not None or s.consolidation is not None else s for s in signals]
        if any(s.event_subtype for s in signals):
            from app.research.screening_accumulation import research_history
            config = policy.screening.accumulation
            history_bars, history_technical, history_points = bars, technical, points
            # Extra local history only for triggered candidates, not every stock.
            # Same Canonical owner, no provider fetch or parallel persistent cache.
            if config.history_sessions > DAILY_INDICATOR_INPUT_BARS and any(s.event_subtype and s.trigger_date for s in signals):
                history_bars = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
                    to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
                    include_partial=False, limit=config.history_sessions, price_view="analysis", analysis_anchor=basis)
                history_technical = engine.calculate(history_bars, parameters=parameters, method_ids=frozenset({"atr_dmi_adx"}))
                history_points = _event_points(history_bars, history_technical)
            history_points = history_points[-config.history_sessions:]
            context = _event_context(history_bars, history_technical)
            signals = [s.model_copy(update={"event_history": research_history(signal=s, points=history_points,
                parameters=parameters, config=config, context=context)}) if s.event_subtype else s for s in signals]
    if (revision != read_input_revisions(db, [stock_id]).get(stock_id, 0)
            or external != read_price_map_external_revision()):
        missing.append("INPUT_REVISION_CHANGED_DURING_SCORE")
        signals = []
    result = {"policy": DIRECTION_POLICY, "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "signals": [s.model_dump(mode="json") for s in signals], "families": families,
        "decision_usable": not missing, "missing": missing,
        "qualified_directions": sorted({{1: "long", -1: "short", 0: "neutral"}[s.direction] for s in signals}),
        "stock_id": stock_id, "stock_name": db.query(StockMaster.stock_name).filter(StockMaster.stock_id == stock_id).scalar(),
        "basis_date": str(basis), "observed_at": cutoff.isoformat(), "technical_parameter_revision": parameters.revision,
        "technical_revisions": {"daily": technical.technical_revision, "base": baseline.technical_revision},
        "input_quality": {"daily": baseline.input_quality, "methods": technical.input_quality},
        "input_revision": revision, "external_revision": external}
    if not missing and families and all(v["status"] in {"data_blocked", "disabled"} for v in families.values()) and any(v["status"] == "data_blocked" for v in families.values()):
        result.update(decision_usable=False, missing=sorted({r for v in families.values() for r in v["reasons"]}))
    return jsonable_encoder(result)


def incomplete_families(assessment):
    """A usable family still publishes its observations while blocked families need repair."""
    return {family: value.get("reasons") or ["SCREENING_FAMILY_DATA_BLOCKED"]
            for family, value in assessment.get("families", {}).items()
            if value.get("status") in {"data_blocked", "data_unknown"}}


def _event_points(bars, technical):
    canonical = {bar.start_at.astimezone(TAIWAN_TZ).date().isoformat(): bar for bar in bars.bars}
    return [{**point, "open": float(bar.open_price), "high": float(bar.high_price),
        "low": float(bar.low_price), "close": float(bar.close_price),
        "volume": float(bar.volume.value) if bar.volume is not None else None}
        for point in technical.points if (bar := canonical.get(str(point["time"])[:10])) is not None]


def _event_context(bars, technical):
    """Project owner qualification; never infer holidays, adjustments or finality."""
    basis = bars.analysis_basis or {}
    method = technical.availability.methods.get("atr_dmi_adx") if technical.availability else None
    return {"basis_ready": basis.get("status") == "ready", "price_basis": basis.get("price_basis", "unknown"),
        "basis_revision": basis.get("revision"), "technical_revision": technical.technical_revision,
        "calendar_known": bool(bars.expected_sessions), "sessions": sorted(str(d) for d in bars.expected_sessions),
        "unknown_dates": [str(s.trade_date) for s in bars.day_states if s.market_open is None],
        "action_dates": [str(e["effective_date"]) for e in basis.get("event_factors", ()) if e.get("effective_date")],
        "eligible_dates": {str(s.start_at.astimezone(TAIWAN_TZ).date()) for s in bars.bar_states if s.technical_eligible},
        "atr_usable": bool(method and method.research_usable and not method.reason_codes),
        "reason_codes": list(dict.fromkeys([*(method.reason_codes if method else ("ATR_OWNER_QUALIFICATION_MISSING",)),
            *(technical.input_quality.get("history_coverage", {}).get("reason_codes", ())),
            *(["ANALYSIS_PRICE_BASIS_UNRESOLVED"] if basis.get("status") != "ready" else [])]))}
