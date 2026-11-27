"""Admit fixed session obligations to JobService and reconcile their canonical evidence."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.orm import defer

from app.db.models import FixedResearchResult as Result, FixedResearchSession as Day, JobRun
from app.config import settings
from app.jobs import service as jobs
from app.market.trading_calendar import TAIWAN_TZ, latest_completed_taiwan_session_date
from app.market.trading_calendar import has_taiwan_calendar_year, is_taiwan_trading_day
from app.market.tw_bar_service import taiwan_bar_read_scope
from app.research import fixed_postclose, fixed_roster, observation_screening
from app.research.screening_frozen_settings import parse_frozen_settings
from app.research.trade_proposal import canonical_json

logger = logging.getLogger(__name__)


def _ensure_day(db, basis, roster, policy, due):
    day = db.get(Day, basis)
    if day and day.roster_revision == roster.revision:
        return
    enabled = [s.stock_id for s in roster.stocks if s.enabled]
    if not day:
        day = Day(basis=basis, policy_json=canonical_json(policy.model_dump(mode="json")),
            policy_revision=policy.revision, roster_revision=roster.revision, enabled_json=canonical_json(enabled))
        db.add(day)
        db.flush()
    day.roster_revision = roster.revision
    day.enabled_json = canonical_json(enabled)
    rows = {r.stock_id: r for r in db.scalars(select(Result).options(defer(Result.result_json)).where(Result.basis == basis))}
    for pos, symbol in enumerate(enabled):
        row = rows.get(symbol)
        if row is None:
            db.add(Result(basis=basis, stock_id=symbol, position=pos, status="PENDING", next_check=due))
        else:
            row.position = pos
            if row.status == "PAUSED":
                row.status, row.next_check = "PENDING", due
    for symbol, row in rows.items():
        if symbol not in enabled and row.status in OPEN_STATUSES:
            row.status, row.next_check = "PAUSED", None


JOB_TYPE = "tw.fixed_postclose_research"
REPAIR_CONTRACT = "tw.fixed_postclose.completion.v2"
OPEN_STATUSES = ("PENDING", "DATA_BLOCKED", "WAIT_ANALYSIS")


def _prepare(*, factory, stock_id, basis, now, current_basis):
    from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
    from app.jobs.taiwan_historical_input_repair import prepare_taiwan_mid_swing_history
    from app.market.price_map_snapshot_repository import read_input_revisions
    from app.market.tw_universe import list_taiwan_stock_ids
    with factory() as db:
        if not list_taiwan_stock_ids(db, stock_ids=[stock_id]):
            return {"history": {"status": "blocked", "reason_codes": ["ACTIVE_STOCK_EVIDENCE_MISSING"]}, "price_map": None}
        revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
        repair = prepare_taiwan_mid_swing_history(db, stock_id=stock_id, basis=basis, input_revision=revision,
            now=now, budget={"remaining_calls": settings.taiwan_mid_swing_history_external_calls,
                    "batch_steps": settings.taiwan_mid_swing_history_external_calls, "deadline": None},
            repair_scope="fixed_postclose",
            persist=lambda: None)
    production = None
    if basis == current_basis:
        from app.jobs.cooperative import current_job_stop
        frames = ("daily", "weekly", "monthly")
        passes = []
        while frames:
            stop = current_job_stop.get()
            if stop and stop.requested.is_set():
                production = {"status": "interrupted", "pending_timeframes": list(frames)}
                break
            production = produce_taiwan_price_map_snapshots(session_factory=factory, stock_ids=(stock_id,),
                batch_size=len(frames), timeframes=frames, allow_historical_repair=False)
            pending = tuple(production.get("pending_timeframes", ()))
            passes.append({"requested": frames, "published": production.get("published"), "pending": pending})
            if not production.get("published") or not set(pending) < set(frames):
                break
            frames = pending
        production["passes"] = passes
    return {"history": {key: repair.get(key) for key in ("status", "job_id", "submitted", "reason_codes",
        "reserved_operations", "next_action", "next_retry_at", "latest_job", "readiness", "blocked_reason_counts")}, "price_map": production}


def _settle_analysis(factory, key, due_now):
    from app.jobs.tw_program_nomination import analysis_outcome
    from app.jobs.service import ACTIVE_STATUSES
    with factory.begin() as db:
        row = db.get(Result, key)
        report = json.loads(row.result_json)
        outcomes = [analysis_outcome(db, ref["creation_id"]) for ref in report["observations"] if ref.get("job_id")]
        pending = any(o and o["job_status"] in ACTIVE_STATUSES for o in outcomes)
        if pending:
            row.next_check = None
        else:
            failed = [o for o in outcomes if not o or o["job_status"] != "success" or o["status"] not in {"watching", "nominated"}
                or o["status"] == "nominated" and not o["proposal_refs"]]
            if failed:
                row.status = "DATA_BLOCKED"
                report["reason_codes"] = list(dict.fromkeys([*report["reason_codes"], "PROGRAM_ANALYSIS_BLOCKED",
                    *(code for o in failed if o for code in o["reason_codes"])]))
            elif any(o["status"] == "nominated" and o["proposal_refs"] for o in outcomes):
                row.status = "SETUP"
            else:
                row.status = "NO_SETUP"
                report["reason_codes"] = list(dict.fromkeys(["NO_QUALIFIED_TRADE_SETUP",
                    *(code for o in outcomes for code in o["reason_codes"])]))
            row.next_check = None
            report.update(status=row.status, analysis_checked_at=due_now.replace(tzinfo=timezone.utc).isoformat())
            row.result_json = canonical_json(report)
            row.summary_json = canonical_json({**json.loads(row.summary_json), "reason_codes": report["reason_codes"],
                "result_bytes": len(row.result_json.encode("utf-8"))})
        return {"scope": "fixed_postclose", "status": row.status, "basis_trade_date": str(key[0]),
            "stock_id": key[1], "execution_ready": False}


def dispatch_day(*, factory, basis, now, directory, write_checkpoint, scheduled=False, source_versions=None):
    path = directory / "fixed-rotation.json"
    cursor = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    due_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    with factory() as db:
        changes = fixed_roster.read_timeline(db)
        policy = observation_screening.read_settings(db)
        if cursor.get("through"):
            through = date.fromisoformat(cursor["through"])
        else:
            from app.settings.store import get_setting_payload
            adopted = get_setting_payload(fixed_roster.ADOPTION_KEY, db=db, fallback_on_error=False)
            first = db.scalar(select(func.min(Day.basis))) or basis
            through = min(first, date.fromisoformat(adopted["day"]) if adopted else first) - timedelta(days=1)
        while through < basis:
            candidate = through + timedelta(days=1)
            if not has_taiwan_calendar_year(candidate.year):
                break
            if is_taiwan_trading_day(candidate):
                _ensure_day(db, candidate, fixed_roster.roster_on(changes, candidate),
                    fixed_roster.policy_on(db, candidate, policy), due_now)
                db.commit()  # Release SQLite between recovered sessions; the date/symbol keys deduplicate replay.
            through = candidate
        _ensure_day(db, basis, fixed_roster.roster_on(changes, basis), fixed_roster.policy_on(db, basis, policy), due_now)
        db.commit()
        rows = db.execute(select(Result.basis, Result.stock_id, Result.status, Result.summary_json)
            .where(Result.status.in_(OPEN_STATUSES), Result.basis <= basis)
            .order_by(Result.basis.desc(), Result.position)).all()
        blocked = defaultdict(dict)
        keys = []
        for day, symbol, status, raw_summary in rows:
            summary = json.loads(raw_summary or "{}")
            if status == "DATA_BLOCKED" and summary.get("repair_contract") == REPAIR_CONTRACT and summary.get("input_token"):
                blocked[day][symbol] = summary
            else:
                keys.append((day, symbol))
        repair_ids = {item["repair_job_id"] for group in blocked.values() for item in group.values()
                      if item.get("repair_job_id")}
        active = set(db.scalars(select(JobRun.id).where(JobRun.id.in_(repair_ids),
            JobRun.status.in_(jobs.ACTIVE_STATUSES)))) if repair_ids else set()
    if source_versions is None:
        from app.jobs.scheduler import _taiwan_swing_source_versions
        source_versions = _taiwan_swing_source_versions
    for day, group in blocked.items():
        # The canonical revision reader accepts 5000 IDs per query; this is a read page, not a roster limit.
        symbols = list(group)
        for start in range(0, len(symbols), 5000):
            versions = source_versions(day, symbols[start:start + 5000], timeframes=("daily", "weekly", "monthly"))
            for symbol, token in versions.items():
                summary = group[symbol]
                if (token != summary["input_token"] or _repair_due(summary, now, active)):
                    keys.append((day, symbol))
    write_checkpoint(path, {"through": through.isoformat()})
    dispatched, failures = 0, []
    for key in keys:
        try:
            dispatched += dispatch_one(factory, key, now=now, scheduled=scheduled)
        except jobs.JobAdmissionClosed:
            break
        except Exception as exc:
            failures.append({"basis": str(key[0]), "stock_id": key[1], "error": type(exc).__name__})
            logger.exception("Fixed research admission failed for %s", key)
    return {"scope": "fixed_postclose", "basis_trade_date": str(basis), "open": len(rows),
        "dispatched": dispatched, "failures": failures}


def _repair_due(summary, now, active_ids):
    if summary.get("snapshot_pending"):
        return True
    retry = summary.get("repair_retry_at")
    if retry:
        return datetime.fromisoformat(retry) <= now
    return (summary.get("repair_status") in {"active", "queued", "continued", "capacity_deferred", "budget_deferred"}
        and summary.get("repair_job_id") not in active_ids)


def dispatch_one(factory, key, *, now, scheduled, wake_job_id=None):
    """The same SQLite target fence spans obligation check and JobService admission."""
    basis, symbol = key
    target = f"{basis}:{symbol}"
    with factory() as db, jobs.job_target_transaction(db):
        row = db.get(Result, (basis, symbol), options=[defer(Result.result_json)])
        if not row or row.status not in OPEN_STATUSES:
            return False
        if jobs.find_active_job_by_target(db, job_type=JOB_TYPE, target=target):
            return False
        summary = json.loads(row.summary_json or "{}")
        if wake_job_id is not None and summary.get("repair_job_id") != wake_job_id:
            return False
        request = {"basis": str(basis), "symbol": symbol, "scheduled": scheduled, "repair_wakeup": wake_job_id}
        prior = db.scalar(select(JobRun).where(JobRun.job_type == JOB_TYPE, JobRun.target == target)
            .order_by(JobRun.id.desc()).limit(1))
        if prior:
            prior.request_json = canonical_json(request)
            return jobs.continue_job(db, job_id=prior.id, task=run_research)
        job, created = jobs.enqueue_job(db, job_type=JOB_TYPE, target=target, task=run_research,
            request=request, dedupe_active=True)
        return created


def wake_after_publication(factory, published, now):
    """The producer has committed these (basis, symbol) publications."""
    from sqlalchemy import inspect, tuple_
    with factory() as db:
        if not inspect(db.get_bind()).has_table(Result.__tablename__):
            return
        rows = db.execute(select(Result.basis, Result.stock_id, Result.summary_json).where(
            tuple_(Result.basis, Result.stock_id).in_(published), Result.status == "DATA_BLOCKED")).all()
    for day, symbol, raw in rows:
        dispatch_one(factory, (day, symbol), now=now, scheduled=json.loads(raw or "{}").get("invocation") == "scheduled")


def wake_after_history(db, job_id):
    from app.db.session import SessionLocal
    history_job = jobs.get_job(db, job_id)
    if not history_job or not history_job.target:
        return
    symbol = history_job.target.split(":", 1)[0]
    rows = db.execute(select(Result.basis, Result.stock_id, Result.summary_json).where(
        Result.stock_id == symbol, Result.status == "DATA_BLOCKED",
        func.json_extract(Result.summary_json, "$.repair_job_id") == job_id)).all()
    db.rollback()
    for basis, stock_id, summary in rows:
        dispatch_one(SessionLocal, (basis, stock_id), now=datetime.now(TAIWAN_TZ),
            scheduled=json.loads(summary).get("invocation") == "scheduled", wake_job_id=job_id)


def run_research(job_id: int) -> None:
    from app.db.session import SessionLocal
    from app.jobs.scheduler import _taiwan_swing_source_versions

    def versions(day, symbols):
        return _taiwan_swing_source_versions(day, symbols, timeframes=("daily", "weekly", "monthly"))

    def worker(db, progress):
        request = json.loads(jobs.get_job(db, job_id).request_json)
        db.rollback()
        return evaluate_obligation(factory=SessionLocal, key=(date.fromisoformat(request["basis"]), request["symbol"]),
            scheduled=request["scheduled"], force=bool(request.get("repair_wakeup")), clock=lambda: datetime.now(TAIWAN_TZ),
            source_versions=versions)
    jobs.run_tracked_job(job_id, worker, expected_job_type=JOB_TYPE)
    # Producers that publish before the terminal Job transition cannot acquire
    # this target yet. Recheck the committed inputs after releasing the claim.
    with SessionLocal() as db:
        job = db.get(JobRun, job_id)
        if job is None or job.status != "success":
            return
        outcome = json.loads(job.result_json or "{}")
        if outcome.get("pending_repair_id"):
            repair = db.get(JobRun, outcome["pending_repair_id"])
            if repair and repair.status in jobs.TERMINAL_STATUSES:
                wake_after_history(db, repair.id)
                return
        if outcome.get("status") != "DATA_BLOCKED" or not outcome.get("basis_trade_date"):
            return
        key = date.fromisoformat(outcome["basis_trade_date"]), outcome["stock_id"]
        summary = json.loads(db.scalar(select(Result.summary_json).where(
            Result.basis == key[0], Result.stock_id == key[1])) or "{}")
    token = summary.get("input_token")
    if ("RESEARCH_INPUT_CHANGED" in summary.get("reason_codes", ()) or
            token is not None and versions(key[0], [key[1]])[key[1]] != token):
        dispatch_one(SessionLocal, key, now=datetime.now(TAIWAN_TZ), scheduled=summary.get("invocation") == "scheduled")


def evaluate_obligation(*, factory, key, scheduled, force, clock, source_versions):
    now = clock()
    day, symbol = key
    current_basis = latest_completed_taiwan_session_date(now)
    due_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    started = monotonic()
    with factory() as db:
        row = db.get(Result, key, options=[defer(Result.result_json)])
        if row.status not in OPEN_STATUSES:
            return {"status": row.status}
        waiting_analysis = row.status == "WAIT_ANALYSIS"
        previous_summary = json.loads(row.summary_json or "{}")
        frozen = db.get(Day, day)
        frozen_policy = parse_frozen_settings(json.loads(frozen.policy_json), expected_revision=frozen.policy_revision)
        policy = observation_screening.read_settings(db)
        if (row.status == "DATA_BLOCKED" and not force and previous_summary.get("repair_contract") == REPAIR_CONTRACT
                and previous_summary.get("input_token") is not None):
            history_id = previous_summary.get("repair_job_id")
            job = db.get(JobRun, history_id) if history_id else None
            active_ids = {job.id} if job and job.status in jobs.ACTIVE_STATUSES else set()
            if (not _repair_due(previous_summary, now, active_ids)
                    and previous_summary["input_token"] == source_versions(day, [symbol])[symbol]):
                return {"status": row.status, "reason": "UNCHANGED_RESEARCH_INPUTS"}
        row.attempts += 1
        db.commit()
    if waiting_analysis:
        return _settle_analysis(factory, key, due_now)
    preparation = {}
    if previous_summary.get("repair_job_id"):
        preparation["previous_repair_job_id"] = previous_summary["repair_job_id"]
    result = None
    input_token = None
    failed_before_result = False
    try:
        cutoff = clock()
        input_token = source_versions(day, [symbol])[symbol]
        with factory() as db, taiwan_bar_read_scope():
            result = fixed_postclose.evaluate(db, stock_id=symbol, basis=day, cutoff=cutoff, policy=frozen_policy,
                historical=day != current_basis or policy.revision != frozen_policy.revision)
        period_maps = (result.get("price_map") or {}).get("period_maps") or {}
        missing_maps = [period for period, item in period_maps.items() if item.get("status") in {"missing", "stale", "partial"}]
        if result["status"] == "DATA_BLOCKED" or missing_maps:
            preparation = _prepare(factory=factory, stock_id=symbol, basis=day, now=now, current_basis=current_basis)
            updated_token = source_versions(day, [symbol])[symbol]
            if updated_token != input_token:
                input_token, cutoff = updated_token, clock()
                with factory() as db, taiwan_bar_read_scope():
                    result = fixed_postclose.evaluate(db, stock_id=symbol, basis=day, cutoff=cutoff,
                        policy=frozen_policy, historical=day != current_basis or policy.revision != frozen_policy.revision)
            history = preparation.get("history") or {}
            if result["status"] != "DATA_BLOCKED" and (history.get("status") in {
                    "queued", "active", "continued", "capacity_deferred", "budget_deferred", "readback_failure"}
                    or history.get("next_retry_at") or (preparation.get("price_map") or {}).get("pending_timeframes")):
                result.update(research_status=result["status"], status="DATA_BLOCKED",
                    reason_codes=[*result["reason_codes"], "RESEARCH_INPUT_REPAIR_PENDING"])
        if source_versions(day, [symbol])[symbol] != input_token:
            result.update(status="DATA_BLOCKED", reason_codes=[*result["reason_codes"], "RESEARCH_INPUT_CHANGED"])
            input_token = None
        elif frozen_policy.automatic_analysis and result["status"] != "DATA_BLOCKED":
            from app.jobs.tw_program_nomination import enqueue_analysis
            for ref in result["observations"]:
                if ref["plan_status"] == "AWAITING_ANALYSIS":
                    with factory() as db:
                        receipt = enqueue_analysis(db, ref["creation_id"], ref["revision_id"])
                        ref["job_id"] = receipt["id"]
            if any(ref.get("job_id") for ref in result["observations"]):
                result.update(research_status=result["status"], status="WAIT_ANALYSIS")
    except Exception as exc:
        input_token = None
        logger.exception("Fixed research failed for %s on %s", symbol, day)
        failure = "FIXED_RESEARCH_FAILED:" + type(exc).__name__
        if result is not None:
            result.update(status="DATA_BLOCKED", reason_codes=[*result["reason_codes"], failure])
        else:
            failed_before_result = True
            result = {"status": "DATA_BLOCKED", "reason_codes": [failure], "basis": str(day),
                "cutoff": now.isoformat(), "directions": fixed_postclose.direction_results({"missing": [failure]}),
                "observations": [], "source": "tw.fixed_postclose", "execution_ready": False}
    result.update(preparation=preparation, elapsed_seconds=round(monotonic() - started, 4),
        slot_started_at=now.isoformat(), invocation="scheduled" if scheduled else "explicit")
    from app.research.trade_journal import reserve_write
    with factory() as db:
        reserve_write(db)
        row = db.get(Result, key, options=[defer(Result.result_json)])
        if failed_before_result and previous_summary:
            # A transient reader error cannot destroy the preceding detailed evidence or change its cutoff.
            summary = {**previous_summary, "latest_preparation": preparation, "last_probe": now.isoformat(),
                "reason_codes": result["reason_codes"], "input_token": None}
        else:
            row.result_json = canonical_json(result)
            summary = {**{k: result.get(k) for k in ("stock_name", "cutoff", "reason_codes", "direction_summary", "invocation", "slot_started_at",
                "policy_revision", "elapsed_seconds")}, "input_token": input_token,
                "result_bytes": len(row.result_json.encode("utf-8"))}
        if row.status == "PAUSED":
            return {"status": "PAUSED"}
        repair = preparation.get("history") or {}
        summary.update(repair_contract=REPAIR_CONTRACT, snapshot_pending=(preparation.get("price_map") or {}).get("pending_timeframes", []),
            repair_job_id=repair.get("job_id"), repair_status=repair.get("status"),
            repair_retry_at=repair.get("next_retry_at") or (repair.get("latest_job") or {}).get("next_retry_at"))
        row.summary_json = canonical_json(summary)
        row.status = result["status"]
        retry_at = summary.get("repair_retry_at")
        row.next_check = datetime.fromisoformat(retry_at).astimezone(timezone.utc).replace(tzinfo=None) if retry_at else None
        db.commit()
    return {"status": result["status"], "scope": "fixed_postclose", "stock_id": symbol,
        "pending_repair_id": repair.get("job_id") if repair.get("status") in {"queued", "active", "continued"} else None,
        "basis_trade_date": str(day), "elapsed_seconds": result["elapsed_seconds"], "execution_ready": False}
