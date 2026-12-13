"""US observation policy over canonical completed bars and event coverage."""
from datetime import date, datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

from app.db.models import utc_now
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market_data.contracts import InstrumentType
from app.research.observation_screening import read_settings
from app.us_market.observation_scoring import evaluate_scores
from app.research.technical.observation import observation_input_bars, observation_points
from app.research.trade_proposal import EvidenceItem, ObservationStrategy, ProposalEvidence, canonical_json, content_hash
from app.us_market.corporate_action_history import read_coverage, analysis_prices
from app.us_market.history_platform import read_history
from app.us_market.ohlc_continuity import us_trading_dates_between
from app.us_market.trading_calendar import US_MARKET_TIMEZONE

SOURCE = "research.us_watchlist_nomination.v1"
POLICY = "us.observation.screening.v1"


def history_requirement(parameters=None):
    count = max(400, observation_input_bars(parameters or get_technical_analysis_parameters()) * 5 + 10)
    if count > 2000:
        raise ValueError("US_TECHNICAL_HISTORY_REQUIREMENT_EXCEEDS_BOUND")
    return count


def daily_points(read):
    return [{"time": bar.end_at.astimezone(US_MARKET_TIMEZONE).date().isoformat(),
        "open": float(bar.open_price), "high": float(bar.high_price), "low": float(bar.low_price),
        "close": float(bar.close_price), "volume": float(bar.volume.value) if bar.volume else None,
        "source": bar.lineage.source, "data_revision": bar.lineage.content_hash,
        "received_at": (bar.lineage.received_at or bar.lineage.fetched_at).isoformat()}
        for bar in read.result.resolved.bars]


@exchange_calendar_read_scope()
def liquidity_screen(db, *, symbol, basis):
    policy = read_settings(db, market="US")
    read = read_history(db, symbol=symbol, basis=basis, bars=20)
    if read.identity.instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        return {"status": "excluded", "reason_codes": ["US_RESEARCH_STOCK_OR_ETF_ONLY"]}
    points = daily_points(read)
    if not read.temporal_postcondition_satisfied or not read.coverage_postcondition_satisfied or len(points) < 20 or any(p["volume"] is None for p in points):
        return {"status": "data_blocked", "reason_codes": ["US_LIQUIDITY_INPUT_INCOMPLETE"]}
    active = sum(p["volume"] > 0 for p in points)
    volume = sum(p["volume"] for p in points) / len(points)
    turnover = sum(p["volume"] * p["close"] for p in points) / len(points)
    qualified = (active >= policy.minimum_active_sessions and volume >= policy.minimum_average_volume
                 and turnover >= policy.minimum_average_turnover)
    return {"status": "qualified" if qualified else "rejected", "active_sessions": active,
        "average_volume_shares": volume, "average_turnover_usd": turnover,
        "turnover_basis": "completed_daily_close_times_volume_proxy",
        "reason_codes": [] if qualified else ["US_LIQUIDITY_BELOW_THRESHOLD"]}


def completed_weeks(points, *, basis):
    grouped = {}
    for p in points:
        day = date.fromisoformat(p["time"])
        monday = day - timedelta(days=day.weekday())
        grouped.setdefault(monday, []).append(p)
    output = []
    for monday, rows in sorted(grouped.items()):
        dates = us_trading_dates_between(monday, monday + timedelta(days=6))
        if not dates or dates[-1] > basis or {p["time"] for p in rows} != {str(d) for d in dates}:
            continue
        output.append({"time": str(dates[-1]), "open": rows[0]["open"], "close": rows[-1]["close"],
            "high": max(p["high"] for p in rows), "low": min(p["low"] for p in rows),
            "volume": sum(p["volume"] for p in rows) if all(p["volume"] is not None for p in rows) else None})
    return output


@exchange_calendar_read_scope()
def evaluate_observation(db, *, symbol, basis, cutoff=None, policy=None, parameters=None, fixed=False):
    cutoff = cutoff or utc_now()
    parameters = parameters or get_technical_analysis_parameters()
    policy = policy or read_settings(db, market="US")
    read = read_history(db, symbol=symbol, basis=basis, bars=history_requirement(parameters), cutoff=cutoff)
    raw = daily_points(read)
    missing = []
    if (not read.temporal_postcondition_satisfied or read.projection.get("continuity_status") != "complete"
            or read.projection.get("facts_usable") is not True):
        missing.append("US_COMPLETED_DAILY_HISTORY_INCOMPLETE")
    if read.projection.get("history_boundary"):
        missing.append(read.projection["history_boundary"]["reason"])
    if fixed and (not read.coverage_postcondition_satisfied or not raw or raw[-1]["time"] != str(basis)
            or any(bar.finalization.value not in {"final", "corrected"} or bar.price_basis != "raw"
                   for bar in read.result.resolved.bars)):
        missing.append("US_FIXED_FINAL_RAW_DAILY_WINDOW_REQUIRED")
    coverage = read_coverage(db, symbol=symbol, start=date.fromisoformat(raw[0]["time"]) if raw else basis,
                             end=basis, cutoff=cutoff)
    adjusted, adjustment_reasons = analysis_prices(raw, coverage, basis=basis)
    missing.extend(adjustment_reasons)
    weekly = completed_weeks(adjusted, basis=basis)
    points, quality = {}, {}
    for frame, rows in (("daily", adjusted), ("weekly", weekly)):
        calculated = observation_points(rows, parameters=parameters)
        points[frame] = calculated[-1] if calculated else {}
        quality[frame] = not missing and len(rows) >= observation_input_bars(parameters)
    result = evaluate_scores(points, parameters=parameters, policy=policy, quality=quality)
    result["missing"] = list(dict.fromkeys([*missing, *result["missing"]]))
    if result["missing"]:
        result.update(decision_usable=False, qualified_directions=[], signed_score=None)
    evidence = {"daily": adjusted, "weekly": weekly, "raw_daily": raw,
                "corporate_action_coverage": coverage, "latest_indicators": points}
    if read.projection.get("history_boundary"):
        evidence["history_boundary"] = read.projection["history_boundary"]
    if fixed:
        evidence["daily_lineage"] = {"raw_receipt_ids": sorted({bar.lineage.raw_receipt_id for bar in read.result.resolved.bars
            if bar.lineage.raw_receipt_id}), "finalizations": sorted({bar.finalization.value for bar in read.result.resolved.bars}),
            "adjustment_reasons": adjustment_reasons}
    result.update(stock_id=symbol, symbol=symbol, market="US", basis_date=str(basis),
        observed_at=cutoff.isoformat(), technical_parameter_revision=parameters.revision,
        input_revision=content_hash(evidence), evidence=evidence,
        price_basis="completed_reference_adjusted", limitations=list(dict.fromkeys([
            *read.projection.get("limitations", []), *coverage.get("limitations", [])])))
    return result


def save_observation(db, *, symbol, basis, cutoff, assessment):
    from app.research import trade_journal
    from app.research.trade_journal_http_service import _proposal_read
    if not assessment["decision_usable"]:
        raise ValueError("OBSERVATION_TECHNICAL_INPUT_NOT_USABLE")
    if (read_settings(db, market="US").revision != assessment["settings_revision"]
            or get_technical_analysis_parameters().revision != assessment["technical_parameter_revision"]):
        raise ValueError("OBSERVATION_SETTINGS_CHANGED")
    now = utc_now()
    result = {"created": 0, "deduplicated": 0, "candidates": []}
    for direction in assessment["qualified_directions"]:
        identity = str(uuid5(NAMESPACE_URL, canonical_json([POLICY, symbol, str(basis), direction,
            assessment["settings_revision"], assessment["technical_parameter_revision"]])))
        prior = trade_journal.list_versions(db, creation_id=identity, as_of=now)
        if prior and prior[-1].deleted_at is not None:
            continue
        if prior:
            version = prior[-1]
            result["deduplicated"] += 1
        else:
            snapshot = {"request": {"nomination_origin": "OMI_SCREEN", "market": "US"},
                "assessment": {"status": "observation_qualified"}, "observation": assessment,
                "trade_structure_status": "pending_confirmation"}
            evidence = ProposalEvidence(market="US", as_of_trade_date=basis, cutoff=cutoff,
                price_basis="completed_reference_adjusted", items=(EvidenceItem(source_ref=SOURCE,
                source_available_at=cutoff, received_at=cutoff, data_revision=content_hash(snapshot),
                snapshot_json=canonical_json(snapshot)),))
            version = trade_journal.create_observation(db, market="US", symbol=symbol, evidence=evidence,
                creation_id=identity, now=now, strategy=ObservationStrategy(version="us.research.observation.v1",
                    direction=1 if direction == "long" else -1, thesis="技術評分達標，進出場結構待確認。",
                    qualification_refs=(SOURCE,)))
            result["created"] += 1
        result["candidates"].append({"stock_id": symbol, "direction": direction,
            "status": "OBSERVATION_QUALIFIED", "proposal": _proposal_read(version, now).model_dump(mode="json")})
    db.commit()
    return result
