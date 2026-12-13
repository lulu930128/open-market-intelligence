"""Durable session membership and per-symbol obligations for the US observation job."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import json

from sqlalchemy import or_, select, text

from app.db.models import USFixedResearchResult as Result, USFixedResearchSession as Day
from app.db.write_coordination import run_with_sqlite_write_retry
from app.db.postgres_coordination import reserve_market_writes
from app.market.technical_parameters import TechnicalAnalysisParameters, get_technical_analysis_parameters
from app.research import fixed_roster
from app.research.observation_screening import read_settings
from app.research.trade_proposal import canonical_json, content_hash
from app.settings.store import get_setting_payload, get_technical_analysis_setting_payload
from app.us_market.observation_scoring import USObservationSettings
from app.us_market.trading_calendar import US_MARKET_TIMEZONE, next_us_trading_day
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.us_market import observation_research
from app.us_market.fixed_research import report as fixed_report

OPEN = ("PENDING", "DATA_BLOCKED")
FINAL = {"SETUP", "NO_SETUP", "DATA_UNAVAILABLE"}


def adoption(db):
    value = get_setting_payload(fixed_roster.US_ADOPTION_KEY, db=db, fallback_on_error=False)
    return date.fromisoformat(value["day"]) if value else None


def freeze(db, basis):
    def persist():
        reserve_market_writes(db, ["fixed-roster:US", "us-fixed-research"])
        if db.get(Day, basis) is None:
            roster = fixed_roster.roster_on(fixed_roster.read_timeline(db, "US"), basis, "US")
            symbols = [s.stock_id for s in roster.stocks if s.enabled]
            policy = read_settings(db, market="US")
            params = get_technical_analysis_parameters(persisted_settings=get_technical_analysis_setting_payload(
                db=db, fallback_on_error=False))
            frozen = {"settings": policy.model_dump(mode="json"), "technical": asdict(params)}
            db.add(Day(basis=basis, roster_revision=roster.revision, enabled_json=canonical_json(symbols),
                       policy_revision=content_hash(frozen), policy_json=canonical_json(frozen)))
            db.flush()
            db.add_all(Result(basis=basis, stock_id=s, position=i, status="PENDING", attempts=0)
                       for i, s in enumerate(symbols))
        db.commit()
    run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True, reserve_writer=True)


def frozen_inputs(db, basis):
    session = db.get(Day, basis)
    spec = json.loads(session.policy_json)
    return (session.roster_revision, USObservationSettings.model_validate(spec["settings"]),
            TechnicalAnalysisParameters(**spec["technical"]))


def due_symbols(db, basis, now):
    return list(db.scalars(select(Result.stock_id).where(Result.basis == basis, Result.status.in_(OPEN),
        or_(Result.next_check.is_(None), Result.next_check <= now)).order_by(Result.position)))


def is_due(db, basis, symbol, now):
    row = db.get(Result, (basis, symbol))
    return row is not None and row.status not in FINAL and (not row.next_check or row.next_check.replace(tzinfo=timezone.utc) <= now)


def unavailable(db, basis):
    return list(db.scalars(select(Result.stock_id).where(Result.basis == basis, Result.status == "DATA_UNAVAILABLE")
                           .order_by(Result.position)))


def unfinished(db, basis):
    return list(db.scalars(select(Result.stock_id).where(Result.basis == basis, Result.status.not_in(FINAL)).order_by(Result.position)))


@exchange_calendar_read_scope()
def next_missing(db, start, latest):
    """Find the first missing exchange session, including interior gaps after offline days."""
    day = next_us_trading_day(start, include_value=True)
    for recorded in db.scalars(select(Day.basis).where(Day.basis.between(day, latest)).order_by(Day.basis)):
        if recorded != day:
            break
        day = next_us_trading_day(day)
    return day if day <= latest else None


def due_basis(db, now):
    return db.scalar(select(Result.basis).where(Result.status.in_(OPEN),
        or_(Result.next_check.is_(None), Result.next_check <= now)).order_by(
            Result.next_check.nullsfirst(), Result.basis).limit(1))


def reopen_new_evidence(db):
    """A source omission can be superseded. Probe only the exact missing dates from its receipt."""
    query = text("""
        SELECT r.basis, r.stock_id FROM us_fixed_research_result AS r
        WHERE r.status = 'DATA_UNAVAILABLE' AND EXISTS (
            SELECT 1 FROM json_each(r.result_json, '$.preparation.omission_proof.missing_dates') AS gap
            JOIN us_daily_price AS p ON p.symbol = r.stock_id AND CAST(p.trade_date AS TEXT) = gap.value
            WHERE p.finalization IN ('final','corrected') AND p.price_basis = 'raw'
              AND p.raw_result_id IS NOT NULL
              AND julianday(p.updated_at) > julianday(json_extract(r.result_json,'$.cutoff'))
        ) ORDER BY r.basis, r.position LIMIT 1
    """)
    if db.execute(query).first() is None:
        return None

    def persist():
        reserve_market_writes(db, ["us-fixed-research"])
        candidate = db.execute(query).first()
        if candidate is None:
            db.rollback()
            return None
        basis = candidate.basis if isinstance(candidate.basis, date) else date.fromisoformat(candidate.basis)
        row = db.get(Result, (basis, candidate.stock_id))
        row.status = "PENDING"
        row.summary_json = canonical_json({"reason_codes": ["US_PREVIOUSLY_OMITTED_BAR_RECEIVED"]})
        db.commit()
        return basis
    return run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True, reserve_writer=True)


def persist_report(db, basis, symbol, report, *, now):
    def write():
        reserve_market_writes(db, ["us-fixed-research"])
        row = db.get(Result, (basis, symbol))
        if row is None:
            raise ValueError("US_FIXED_FROZEN_MEMBER_REQUIRED")
        if row.status in FINAL or (row.next_check and row.next_check.replace(tzinfo=timezone.utc) > now):
            status = row.status
            db.rollback()
            return status
        # An unavailable result needs two independent complete provider queries on separate
        # exchange dates with exactly the same omitted sessions. A timeout or empty cache cannot qualify.
        proof = report.get("preparation", {}).get("omission_proof")
        old = json.loads(row.result_json or "{}").get("preparation", {}).get("first_omission_proof")
        if report["status"] == "DATA_BLOCKED" and old and (not proof or old["missing_dates"] == proof["missing_dates"]):
            report["preparation"]["first_omission_proof"] = old
        if report["status"] == "DATA_BLOCKED" and proof and proof["fresh_pages"] and proof["raw_result_ids"]:
            if old and old["missing_dates"] == proof["missing_dates"]:
                report["preparation"]["first_omission_proof"] = old
                first_day = datetime.fromisoformat(old["observed_at"]).astimezone(US_MARKET_TIMEZONE).date()
                observed_day = datetime.fromisoformat(proof["observed_at"]).astimezone(US_MARKET_TIMEZONE).date()
                if observed_day > max(basis, first_day) and set(old["raw_result_ids"]).isdisjoint(proof["raw_result_ids"]):
                    report["status"] = "DATA_UNAVAILABLE"
                    report["reason_codes"].append("US_REQUIRED_BARS_OMITTED_IN_REPEATED_COMPLETED_QUERIES")
            else:
                report["preparation"]["first_omission_proof"] = proof
        row.attempts += 1
        row.status = report["status"]
        report["session_policy_revision"] = db.get(Day, basis).policy_revision
        row.summary_json = canonical_json({k: report[k] for k in ("cutoff", "reason_codes")})
        row.result_json = canonical_json(report)
        row.next_check = (now + timedelta(minutes=min(1440, 10 * 2 ** min(row.attempts-1, 8)))
                          if row.status == "DATA_BLOCKED" else None)
        db.commit()
        return report["status"]
    return run_with_sqlite_write_retry(db, write, reset_session_before_attempt=True, reserve_writer=True)


def research_symbol(db, *, basis, symbol, cutoff, policy, parameters, roster_revision, preparation, acquisition_error, history_bars):
    assessed = None
    try:
        assessed = observation_research.evaluate_observation(db, symbol=symbol, basis=basis, cutoff=cutoff,
            parameters=parameters, policy=policy, fixed=True)
        report = fixed_report(db, symbol, basis, cutoff, assessed, roster_revision)
    except (LookupError, ValueError, ArithmeticError) as exc:
        db.rollback()
        report = {"status": "DATA_BLOCKED", "reason_codes": [str(exc)], "market": "US",
            "stock_id": symbol, "basis": str(basis), "roster_revision": roster_revision,
            "policy_revision": policy.revision, "cutoff": cutoff.isoformat(), "execution_ready": False,
            "directions": {}, "observations": []}
    proof = preparation.get("symbols", {}).get(symbol, {})
    report["preparation"] = {"history_bars": history_bars, "evidence": proof,
        "omission_proof": preparation.get("omission_proofs", {}).get(symbol),
        "provider_error": preparation.get("errors", {}).get(symbol), "acquisition_error": acquisition_error}
    if report["status"] == "DATA_BLOCKED":
        report["reason_codes"] = list(dict.fromkeys([*report["reason_codes"], *proof.get("reason_codes", [])]))
        if preparation.get("errors", {}).get(symbol) == "US_STOCK_OR_ETF_IDENTITY_REQUIRED":
            report["status"] = "DATA_UNAVAILABLE"
            report["reason_codes"].append("US_STOCK_OR_ETF_IDENTITY_REQUIRED")
    return persist_report(db, basis, symbol, report, now=cutoff), assessed
