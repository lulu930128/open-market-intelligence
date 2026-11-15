"""Liquidity-qualified technical observations; no trading plan or provider IO."""
from __future__ import annotations

from datetime import datetime, time
import math
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, model_validator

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
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal, SCREENING_POLICY

SETTING_KEY = "tw_observation_screening"
POLICY = "tw.observation.screening.v1"


class FactorWeights(FrozenInput):
    trend: float = Field(default=3, ge=0, le=10)
    momentum: float = Field(default=2, ge=0, le=10)
    rsi: float = Field(default=1, ge=0, le=10)
    directional_strength: float = Field(default=1, ge=0, le=10)
    money_flow: float = Field(default=1, ge=0, le=10)


class ObservationSettings(FrozenInput):
    automatic_analysis: bool = True
    minimum_score: float = Field(default=50, gt=0, le=100)
    daily_weight: float = Field(default=1, gt=0, le=10)
    weekly_weight: float = Field(default=1, gt=0, le=10)
    factors: FactorWeights = Field(default_factory=FactorWeights)

    @model_validator(mode="after")
    def enabled_factors(self):
        if not any(self.factors.model_dump().values()):
            raise ValueError("AT_LEAST_ONE_TECHNICAL_FACTOR_REQUIRED")
        return self

    @property
    def revision(self):
        return content_hash({"policy": POLICY, **self.model_dump(mode="json")})


class USObservationSettings(ObservationSettings):
    minimum_average_volume: float = Field(default=10_000, ge=0, le=1_000_000_000)
    minimum_average_turnover: float = Field(default=250_000, ge=0, le=1_000_000_000_000)
    minimum_active_sessions: int = Field(default=15, ge=1, le=20)


class TaiwanObservationSettings(ObservationSettings):
    screening: MultiStrategySettings = Field(default_factory=MultiStrategySettings)


def read_settings(db=None, *, market="TW"):
    if market not in {"TW", "US"}:
        raise ValueError("UNSUPPORTED_RESEARCH_MARKET")
    model = USObservationSettings if market == "US" else TaiwanObservationSettings
    return model.model_validate(get_setting_payload(
        SETTING_KEY if market == "TW" else "us_observation_screening", db=db, fallback_on_error=False) or {})


def update_settings(db, payload: ObservationSettings, *, market="TW"):
    if market not in {"TW", "US"}:
        raise ValueError("UNSUPPORTED_RESEARCH_MARKET")
    if market == "TW" and not isinstance(payload, TaiwanObservationSettings):
        # A legacy settings client cannot reset the new family's parameters.
        payload = TaiwanObservationSettings(**payload.model_dump(), screening=read_settings(db).screening)
    save_setting_payload(db, SETTING_KEY if market == "TW" else "us_observation_screening", payload.model_dump(mode="json"),
                         description=f"{market} technical observation weights and qualification threshold.")
    return {"policy": POLICY if market == "TW" else "us.observation.screening.v1", "revision": payload.revision, "settings": payload.model_dump(mode="json")}


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _sign(value):
    return 1 if value > 0 else -1 if value < 0 else 0


def score_point(point, parameters):
    """Use the existing canonical indicators and user-configured indicator periods."""
    def get(group, key):
        return _number((point.get(group) or {}).get(key))
    close = _number(point.get("close"))
    ma = [get("ma", key) for key in (parameters.ma_short_key, parameters.ma_medium_key, parameters.ma_long_key)]
    histogram = get("macd", "histogram")
    rsi = get("rsi", parameters.rsi_key)
    adx, plus, minus = [get("adx", key) for key in (parameters.adx_key, parameters.plus_di_key, parameters.minus_di_key)]
    mfi = get("mfi", parameters.mfi_key)
    return {
        "trend": sum((_sign(close - ma[1]), _sign(ma[0] - ma[1]), _sign(ma[1] - ma[2]))) / 3
            if close is not None and all(v is not None for v in ma) else None,
        "momentum": _sign(histogram) if histogram is not None else None,
        "rsi": (1 if parameters.rsi_bull_min <= rsi < parameters.rsi_overheated_at else
                -1 if rsi < parameters.rsi_weak_below else 0) if rsi is not None else None,
        "directional_strength": (_sign(plus - minus) if adx >= parameters.adx_trend_threshold else 0)
            if all(v is not None for v in (adx, plus, minus)) else None,
        "money_flow": (1 if parameters.mfi_inflow_min <= mfi <= parameters.mfi_inflow_max else
                       -1 if mfi < parameters.mfi_outflow_below else 0) if mfi is not None else None,
    }


def evaluate_scores(points, *, parameters, policy: ObservationSettings, quality, market="TW"):
    components, missing = [], []
    numerator = denominator = 0.0
    for frame, frame_weight in (("daily", policy.daily_weight), ("weekly", policy.weekly_weight)):
        if quality.get(frame) is not True:
            missing.append(frame.upper() + "_TECHNICAL_NOT_USABLE")
        factors = score_point(points.get(frame, {}), parameters)
        for factor, weight in policy.factors.model_dump().items():
            if weight == 0:
                continue
            value = factors[factor]
            total_weight = weight * frame_weight
            components.append({"timeframe": frame, "factor": factor, "value": value,
                               "weight": total_weight, "contribution": value * total_weight if value is not None else None})
            if value is None:
                missing.append(frame.upper() + "_" + factor.upper() + "_MISSING")
            else:
                numerator += value * total_weight
            denominator += total_weight
    signed = None if missing else round(100 * numerator / denominator, 6)
    return {"policy": POLICY if market == "TW" else "us.observation.screening.v1", "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "signed_score": signed,
        "minimum_score": policy.minimum_score, "components": components,
        "missing": missing, "decision_usable": not missing,
        "qualified_directions": [] if signed is None else [side for side, sign in (("long", 1), ("short", -1))
            if sign * signed >= policy.minimum_score]}


def evaluate_observation(db, *, stock_id, basis, cutoff, legacy_score=False):
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from fastapi.encoders import jsonable_encoder
    parameters, policy = get_technical_analysis_parameters(), read_settings(db)
    if legacy_score and isinstance(policy, TaiwanObservationSettings):
        policy = ObservationSettings.model_validate(policy.model_dump(exclude={"screening"}))
    if isinstance(policy, TaiwanObservationSettings):
        return _evaluate_screening(db, stock_id=stock_id, basis=basis, cutoff=cutoff, parameters=parameters, policy=policy)
    input_revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
    external_revision = read_price_map_external_revision()
    bar_service, engine = TaiwanBarService(db), TaiwanTechnicalService()
    points, quality, revisions, input_quality = {}, {}, {}, {}
    for frame, interval, limit in (("daily", "1d", DAILY_INDICATOR_INPUT_BARS),
            ("weekly", "1w", period_research_input_requirement(parameters)["read_limit"])):
        bars = bar_service.read_bars(instrument_id=stock_id, interval=interval,
            to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
            include_partial=False, limit=limit, price_view="analysis", analysis_anchor=basis)
        technical = engine.calculate(bars, parameters=parameters)
        points[frame] = technical.points[-1] if technical.points else {}
        quality[frame] = technical.decision_usable
        revisions[frame] = technical.technical_revision
        input_quality[frame] = technical.input_quality
    result = evaluate_scores(points, parameters=parameters, policy=policy, quality=quality)
    result.update(stock_id=stock_id, basis_date=str(basis), observed_at=cutoff.isoformat(),
                  technical_parameter_revision=parameters.revision, technical_revisions=revisions,
                  input_quality=input_quality, input_revision=input_revision, external_revision=external_revision)
    from app.db.models import StockMaster
    result["stock_name"] = db.query(StockMaster.stock_name).filter(StockMaster.stock_id == stock_id).scalar()
    if (read_input_revisions(db, [stock_id]).get(stock_id, 0) != input_revision
            or read_price_map_external_revision() != external_revision):
        result.update(decision_usable=False, signed_score=None, qualified_directions=[])
        result["missing"].append("INPUT_REVISION_CHANGED_DURING_SCORE")
    return jsonable_encoder(result)


def save_observation(db, *, stock_id, basis, cutoff, assessment, directions=("long", "short")):
    """Freeze qualified scores independently of Price Map / trade-plan readiness."""
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.research import trade_journal
    from app.research.trade_journal_http_service import _proposal_read
    if not assessment["decision_usable"]:
        raise ValueError("OBSERVATION_TECHNICAL_INPUT_NOT_USABLE")
    revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
    external = read_price_map_external_revision()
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
    if assessment.get("policy") != SCREENING_POLICY:
        selections = [(direction, None) for direction in assessment["qualified_directions"]]
    for direction, signal in selections:
        if direction not in directions and not (direction == "neutral" and directions):
            continue
        identity = str(uuid5(NAMESPACE_URL, canonical_json([SCREENING_POLICY if signal else POLICY,
            stock_id, str(basis), direction, assessment["settings_revision"], assessment["technical_parameter_revision"],
            *([signal.family, signal.event_id, assessment["technical_revisions"]] if signal else [])])))
        versions = trade_journal.list_versions(db, creation_id=identity, as_of=now)
        if versions and versions[-1].deleted_at is not None:
            continue
        snapshot = {"request": {"nomination_origin": "OMI_SCREEN", "strategy_profile": "observation"},
            "identity": {"market": "TW", "stock_id": stock_id, "stock_name": assessment.get("stock_name")},
            "assessment": {"status": "observation_qualified", "reason_codes": []},
            "observation": assessment, "price_map_status": "not_required_for_observation",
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
                strategy=ObservationStrategy(direction=signal.direction if signal else 1 if direction == "long" else -1,
                    **({"version": "tw.research.observation.v2", "screening": signal} if signal else {}),
                    thesis=signal.label if signal else "Technical score qualifies for observation; trade structure requires separate review.",
                    qualification_refs=("research.stock_nomination.v1",)))
            result["created"] += 1
        result["candidates"].append({"stock_id": stock_id, "direction": direction, "status": "OBSERVATION_QUALIFIED",
            "reason_codes": [], "proposal": _proposal_read(version, now).model_dump(mode="json")})
    db.commit()
    return result


def _evaluate_screening(db, *, stock_id, basis, cutoff, parameters, policy):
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
    technical = engine.calculate(bars, parameters=parameters,
        method_ids=frozenset({"ma", "atr_dmi_adx"}) if policy.screening.reversal.enabled else frozenset({"atr_dmi_adx"}))
    missing = []
    if not baseline.decision_usable:
        missing.append("DAILY_TECHNICAL_NOT_USABLE")
    if not technical.points or str(technical.points[-1].get("time"))[:10] != str(basis):
        missing.append("DAILY_BASIS_MISMATCH")
    signals, families = [], {}
    if not missing:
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
            for family, required in {"reversal": ("ma", "atr"), "range": ("atr",)}.items()
            if any(method in unavailable for method in required)}
        advanced = engine.calculate_advanced(points=points, canonical_points=points, benchmark_points=[],
            parameters=parameters, requested_capabilities={"technical.swings"}) if policy.screening.reversal.enabled and "reversal" not in blocked else {}
        previous = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
            symbol=stock_id, screening_family="range", before_basis=basis,
            screening_settings_revision=policy.screening.revision, observations_only=True)
        old = previous[0].strategy.screening if previous else None
        volume = trade_journal.list_proposal_heads(db, as_of=cutoff, limit=1, offset=0, market="TW",
            symbol=stock_id, screening_family="volume", before_basis=basis,
            screening_settings_revision=policy.screening.revision, observations_only=True) if policy.screening.quality else []
        signals, families = evaluate_screens(symbol=stock_id, points=points, swings=advanced.get("swings", {}),
            parameters=parameters, settings=policy.screening, previous_range=old, blocked_families=blocked,
            previous_volume=volume[0].strategy.screening if volume else None)
    if (revision != read_input_revisions(db, [stock_id]).get(stock_id, 0)
            or external != read_price_map_external_revision()):
        missing.append("INPUT_REVISION_CHANGED_DURING_SCORE")
        signals = []
    result = {"policy": SCREENING_POLICY, "settings_revision": policy.revision,
        "settings": policy.model_dump(mode="json"), "signed_score": None, "minimum_score": None,
        "components": [], "signals": [s.model_dump(mode="json") for s in signals], "families": families,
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
