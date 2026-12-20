"""Liquidity-qualified technical observations; no trading plan or provider IO."""
from __future__ import annotations

from datetime import datetime, time
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field

from app.db.models import utc_now
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.technical_evidence import daily_research_seed_bars, period_research_input_requirement
from app.market.technical_read_contract import technical_input_fingerprint
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_bar_service import TaiwanBarService, taiwan_bar_read_scope
from app.market.tw_technical_service import TaiwanTechnicalService
from app.market.tw_vegas import VEGAS_HISTORY, vegas_series
from app.research.trade_proposal import (
    FrozenInput, EvidenceItem, ObservationStrategy, ProposalEvidence, canonical_json, content_hash,
)
from app.settings.store import get_setting_payload, save_setting_payload
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal, DIRECTION_POLICY

SETTING_KEY = "tw_observation_screening"


def screening_method_ids(settings):
    methods = set()
    trend = settings.directions and settings.directions.trend_enabled
    if settings.volume.enabled or settings.reversal.enabled or settings.range.enabled or trend or (
            settings.accumulation and settings.accumulation.enabled):
        methods.add("atr_dmi_adx")
    if trend or settings.reversal.enabled and settings.left_reversal is not None:
        methods.add("ma")
    if settings.range.enabled:
        methods.add("donchian_bollinger")
    return frozenset(methods)


def minimum_screening_sessions(settings, parameters):
    """Shortest history on which enabled screens can actually evaluate a fresh event."""
    counts = [1]
    for family in (settings.volume, settings.range, settings.accumulation):
        if family and family.enabled:
            counts.append(family.lookback + 1)
    if settings.directions and settings.directions.trend_enabled:
        counts.extend((21, settings.directions.trend_lookback + 1,
                       (parameters.ma_medium_window or 1) + settings.directions.trend_slope_sessions))
    if settings.reversal.enabled and settings.left_reversal:
        left = settings.left_reversal
        # The shortest supported return horizon is three sessions. Evaluation
        # requires a non-overlapping baseline plus the tested return window.
        counts.extend((left.minimum_samples + 6,
                       parameters.atr_period + (left.median_atr_sessions if left.atr_baseline != "prior" else 1)))
    return max(counts)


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
        parameters=get_technical_analysis_parameters(), policy=frozen_policy or read_settings(db),
        research_mode="historical_reconstruction" if frozen_policy is not None else "current_basis")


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
        parameters=parameters, policy=policy, inputs_only=True, prior_assessment=assessment)
    if observed["decision_usable"] and assessment.get("dependency_fingerprint"):
        if observed["dependency_fingerprint"] == assessment["dependency_fingerprint"]:
            return {**assessment, **({"vegas": observed["vegas"]} if "vegas" in observed else {}),
                    "input_revision": observed["input_revision"],
                    "external_revision": observed["external_revision"]}
    elif observed["decision_usable"] and all(observed[key] == assessment.get(key) for key in
                                            ("input_revision", "external_revision", "technical_revisions")):
        return assessment  # Previously persisted assessments have no semantic fingerprint.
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
    context = assessment.get("research_evaluation_context") or {}
    frozen = context.get("mode") in {"historical_reconstruction", "point_in_time"}
    if frozen:
        from app.research.screening_frozen_settings import parse_frozen_settings
        frozen_policy = parse_frozen_settings(assessment["settings"], expected_revision=assessment["settings_revision"])
        if (context.get("basis_trade_date") != str(basis) or context.get("settings_revision") != frozen_policy.revision
                or context["mode"] == "point_in_time" and datetime.fromisoformat(context["knowledge_cutoff"]) != cutoff):
            raise ValueError("HISTORICAL_RESEARCH_CONTEXT_MISMATCH")
    else:
        frozen_policy = None
    if assessment.get("dependency_fingerprint") and (
            read_input_revisions(db, [stock_id]).get(stock_id, 0) != assessment["input_revision"]
            or read_price_map_external_revision() != assessment["external_revision"]):
        db.rollback()
        verified = reusable_observation_assessment(db, assessment=assessment, stock_id=stock_id, basis=basis,
            cutoff=cutoff, frozen_policy=frozen_policy)
        if verified is None:
            raise ValueError("OBSERVATION_INPUT_REVISION_CHANGED")
        assessment = verified
    db.rollback()  # End only this owner's read phase before reserving the writer.
    with db.begin():
        trade_journal.reserve_write(db)
        revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
        external = read_price_map_external_revision()
        current_policy = frozen_policy or read_settings(db)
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
                *([signal.family, signal.event_id, assessment.get("dependency_fingerprint") or
                   assessment["technical_revisions"]] if signal else [])])))
            if trade_journal.expired(db, identity):
                result["deduplicated"] += 1
                continue
            versions = trade_journal.list_versions(db, creation_id=identity, as_of=now)
            if versions and versions[-1].deleted_at is not None:
                continue
            # Vegas is a rotation filter, independent of proposal identity and evidence.
            frozen_assessment = {k: v for k, v in assessment.items() if k != "vegas"}
            if any(s.event_history is not None for s in signals):
                # Full event studies belong to their own frozen observation. Do not
                # copy every study into every other direction's evidence payload.
                frozen_assessment["signals"] = [s.model_dump(mode="json", exclude={"event_history"}) for s in signals]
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


def _screening_quality(bars, baseline, technical):
    """Keep dated qualification, blockers and the exact bar revision.

    Both computations consume the same immutable instrument days. Freeze
    their receipt references once, outside the two method projections.
    """
    from app.market.tw_workspace_research import project_technical_input_quality
    quality = {}
    for key, series in (("daily", baseline), ("methods", technical)):
        quality[key] = project_technical_input_quality(
            series.input_quality, details_projection="canonical_series", retain_dates=True)
    states = baseline.input_quality.get("day_states")
    if states and "day_state_summary" in quality["daily"]:
        # Day states were already serialized by the canonical technical owner.
        # A repeated event window can contribute identical evidence to hundreds
        # of days; keep order and occurrence, including duplicate references.
        from pydantic_core import to_json
        indices, receipts, dates = {}, [], []
        def references(lines):
            refs = []
            for line in lines:
                # Serialized SourceLineage dictionaries have one fixed field order.
                key = to_json(line)
                if key not in indices:
                    indices[key] = len(receipts)
                    receipts.append(line)
                refs.append(indices[key])
            return refs
        for state in states:
            dates.append({"trade_date": state["trade_date"],
                "lineage": references(state.get("lineage", ())),
                "price_basis_lineage": references((state.get("price_basis") or {}).get("lineage", ()))})
        quality["canonical_series"] = {"series_revision": bars.identity.series_revision,
            "instrument": bars.instrument.model_dump(mode="json"), "receipts": receipts, "days": dates}
    return quality


@taiwan_bar_read_scope()
def _evaluate_screening(db, *, stock_id, basis, cutoff, parameters, policy, inputs_only=False,
                        prior_assessment=None, swing_inputs=None, research_mode=None):
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.research.multi_strategy import evaluate_screens
    from app.research import trade_journal
    from app.db.models import StockMaster
    from fastapi.encoders import jsonable_encoder

    prior = prior_assessment or {}
    context = prior.get("research_evaluation_context") or {}
    mode = research_mode or context.get("mode") or prior.get("map_read_mode")
    if inputs_only and mode == "point_in_time" and context.get("knowledge_cutoff"):
        cutoff = datetime.fromisoformat(context["knowledge_cutoff"])
    revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
    external = read_price_map_external_revision()
    seed_limit = daily_research_seed_bars(parameters)
    reader = TaiwanBarService(db)
    def daily_series(limit):
        return reader.read_bars(instrument_id=stock_id, interval="1d",
            to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
            include_partial=False, limit=limit, price_view="analysis", analysis_anchor=basis)
    bars = daily_series(seed_limit)
    engine = TaiwanTechnicalService()
    # Base qualification has no indicator warmup. Each family then consumes
    # the technical owner's method availability; MA must not suppress volume.
    # Input rechecks fingerprint the typed day states on bars directly.
    # Only full screening publishes the two detailed quality projections.
    baseline = engine.calculate(bars, parameters=parameters, method_ids=frozenset(),
                                include_day_state_details=not inputs_only)
    method_ids = screening_method_ids(policy.screening)
    technical = engine.calculate(bars, parameters=parameters, method_ids=method_ids,
                                 include_day_state_details=not inputs_only)
    missing = []
    if not baseline.decision_usable:
        missing.append("DAILY_TECHNICAL_NOT_USABLE")
    if not technical.points or str(technical.points[-1].get("time"))[:10] != str(basis):
        missing.append("DAILY_BASIS_MISMATCH")
    signals, families = [], {}
    extended_history = None
    config = policy.screening.accumulation
    journal_inputs = None
    if not missing:
        def prior_signals(*, limit=1, **match):
            # Same Journal heads and cutoff. An observation transition needs
            # the signal, not the previous assessment's entire history graph.
            filters = dict(as_of=cutoff, limit=limit, offset=0, market="TW", symbol=stock_id,
                           before_basis=basis, screening_settings_revision=policy.screening.revision,
                           observations_only=True, **match)
            rows = trade_journal.list_proposal_heads(db, summaries=True, **filters)
            if any(row.screening is None for row in rows):
                return [row.strategy.screening for row in trade_journal.list_proposal_heads(db, **filters)]
            return [row.screening for row in rows]

        previous = prior_signals(screening_family="range")
        old = previous[0] if previous else None
        volume = prior_signals(screening_family="volume", event_subtype="volume_anomaly") if policy.screening.quality else []
        accumulation = prior_signals(event_subtype="accumulation_launch") if policy.screening.accumulation else []
        reversals = []
        if policy.screening.left_reversal is not None:
            for direction in ("long", "short"):
                reversals.extend(prior_signals(screening_family="reversal", direction=direction))
        previous_trends = prior_signals(limit=2, screening_family="trend") if policy.screening.directions else ()
        journal_inputs = content_hash([s.model_dump(mode="json", exclude={"event_history"})
            for s in (old, *volume, *accumulation, *reversals, *previous_trends) if s])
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
        signals, families = evaluate_screens(symbol=stock_id, points=points, swings=advanced.get("swings", {}),
            parameters=parameters, settings=policy.screening, previous_range=old, blocked_families=blocked,
            previous_volume=volume[0] if volume else None,
            previous_accumulation=accumulation[0] if accumulation else None,
            previous_reversals=reversals, previous_trends=tuple(previous_trends),
            event_context=_event_context(bars, technical))
    map_input = None
    reconstruct = mode in {"historical_reconstruction", "point_in_time"}
    shape_signals = any(s.reversal_evidence or s.right_trend or s.consolidation for s in signals)
    if not missing and (shape_signals or inputs_only and prior.get("map_input")):
        from app.market.tw_swing_screening import (
            SwingScreenRequest, read_tw_swing_evidence, _structure_reasons, _daily_reasons,
        )
        from app.research.screening_setup import build_price_research, align_right_price_map
        selection = SwingScreenRequest(stock_ids=(stock_id,), as_of_trade_date=basis, requested_at=cutoff, horizon_sessions=10)
        items = swing_inputs if swing_inputs is not None else read_tw_swing_evidence(db, request=selection,
            **({"include_published_map": False} if reconstruct else {}))
        item = items[0] if items else None
        if item and reconstruct and swing_inputs is None:
            from app.market.stock_price_map import reconstruct_tw_price_map
            item = item.model_copy(update={"price_map": reconstruct_tw_price_map(db, stock_id, basis, cutoff, parameters)})
        problems = [r.value for r in (*_daily_reasons(selection, item), *_structure_reasons(selection, item))] if item else ["LEFT_PRICE_MAP_UNKNOWN"]
        payload = item.price_map.payload if item and item.price_map else {}
        map_input = content_hash({"blocked": problems, "basis": payload.get("basis_revision"),
            "zones": payload.get("zones"), "reference": payload.get("reference"),
            "bars": item.bars.identity.series_fingerprint if item and item.bars else None})
        signals = [align_right_price_map(item, s, blocked=problems).model_copy(
            update={"price_research": build_price_research(item, s, policy.screening, blocked=problems)})
            if s.reversal_evidence is not None or s.right_trend is not None or s.consolidation is not None else s for s in signals]
    if inputs_only:
        # Frozen observations retain the receipt even when a direction filter removed the signal.
        triggered = bool(prior.get("extended_history_input") or any(
            s.get("event_subtype") and s.get("trigger_date") for s in prior.get("signals", ())))
    else:
        triggered = any(s.event_subtype and s.trigger_date for s in signals)
    if not missing and config and config.history_sessions > seed_limit and triggered:
        history_bars = daily_series(config.history_sessions)
        history_technical = engine.calculate(history_bars, parameters=parameters, method_ids=frozenset({"atr_dmi_adx"}),
                                             include_day_state_details=False)
        extended_history = {"sessions": config.history_sessions, "method_ids": ["atr_dmi_adx"],
                            "fingerprint": technical_input_fingerprint(history_bars, history_technical)}
    if any(s.event_subtype for s in signals):
        from app.research.screening_accumulation import research_history
        if extended_history:
            history_points = _event_points(history_bars, history_technical)
            context = _event_context(history_bars, history_technical)
        else:
            history_points = points
            context = _event_context(bars, technical)
        signals = [s.model_copy(update={"event_history": research_history(signal=s,
            points=history_points[-config.history_sessions:], parameters=parameters, config=config, context=context)})
            if s.event_subtype else s for s in signals]
    vegas = None
    if mode == "current_basis" and (not inputs_only or "vegas" in prior):
        history = bars if len(bars.bars) < seed_limit <= VEGAS_HISTORY else daily_series(VEGAS_HISTORY)
        tunnel = vegas_series(history, basis)
        vegas = {"sessions": tunnel.sessions, "revision": history.identity.series_revision,
                 "latest": tunnel.points[-1].model_dump(mode="json") if tunnel.points else None}
    hint_changed = (revision != read_input_revisions(db, [stock_id]).get(stock_id, 0)
                    or external != read_price_map_external_revision())
    result = {"policy": DIRECTION_POLICY, "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "signals": [s.model_dump(mode="json") for s in signals], "families": families,
        "decision_usable": not missing, "missing": missing,
        "qualified_directions": sorted({{1: "long", -1: "short", 0: "neutral"}[s.direction] for s in signals}),
        "stock_id": stock_id, "stock_name": db.query(StockMaster.stock_name).filter(StockMaster.stock_id == stock_id).scalar(),
        "basis_date": str(basis), "observed_at": cutoff.isoformat(), "technical_parameter_revision": parameters.revision,
        "technical_revisions": {"daily": technical.technical_revision, "base": baseline.technical_revision},
        **({} if inputs_only else {"input_quality": _screening_quality(bars, baseline, technical)}),
        "input_revision": revision, "external_revision": external,
        "extended_history_input": extended_history, "map_input": map_input, "map_read_mode": mode or "current_basis",
        "dependency_fingerprint": content_hash([policy.revision, parameters.revision,
            technical_input_fingerprint(bars, technical), journal_inputs, map_input, extended_history])}
    if vegas is not None:
        result["vegas"] = vegas
        if not missing and not inputs_only:
            from app.research.swing_board import range_events
            result["range_events"] = range_events(points)
            from app.research.swing_context import observation_features
            result["swing_features"] = observation_features(points)
    if not missing and families and all(v["status"] in {"data_blocked", "disabled"} for v in families.values()) and any(v["status"] == "data_blocked" for v in families.values()):
        result.update(decision_usable=False, missing=sorted({r for v in families.values() for r in v["reasons"]}))
    if hint_changed:
        if not inputs_only:
            latest = _evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff, parameters=parameters,
                policy=policy, inputs_only=True, prior_assessment=result)
            if latest["decision_usable"] and latest["dependency_fingerprint"] == result["dependency_fingerprint"]:
                return jsonable_encoder({**result, **({"vegas": latest["vegas"]} if "vegas" in latest else {}),
                                         "input_revision": latest["input_revision"],
                                         "external_revision": latest["external_revision"]})
        result.update(decision_usable=False, signals=[], qualified_directions=[],
                      missing=[*result["missing"], "INPUT_REVISION_CHANGED_DURING_SCORE"])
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
