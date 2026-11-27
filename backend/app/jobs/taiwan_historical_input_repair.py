"""Single-stock history repair, admitted by bounded producer/research jobs.

JobRun is the only durable ledger. Each operation covers one stock/month;
one admission can complete the required history range in the existing lane.
Interrupted work continues the SAME JobRun on the owning producer visit. There
is no polling task, market scan, executor or provider implementation here.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from copy import deepcopy
from collections import Counter
from time import monotonic
from typing import Literal
from hashlib import sha256
import json
import logging

from app.db.models import JobRun
from app.config import settings
from app.market.backfill import MAX_MISSING_ONLY_FETCH_MONTHS
from sqlalchemy import case, func, select
from app.jobs import service as jobs
from app.jobs.job_types import TAIWAN_HISTORICAL_INPUT_REPAIR_JOB_TYPE as JOB_TYPE
from app.jobs import tw_technical_input_readiness as readiness
from app.jobs.cooperative import current_job_stop
from app.market.price_map_snapshot_repository import read_input_revisions

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(hours=6)
MID_SWING_READINESS_POLICY = "tw.observation.history.required_periods.v3"


def _load(value):
    return json.loads(value) if value else {}


def _dump(value):
    return json.dumps(value, sort_keys=True, default=str)


def retire_legacy_history_jobs(db, *, job_ids, now):
    """Explicit maintenance: retire exact old terminal Jobs without erasing receipts.

    Active work is refused, never mutated behind its executor. Market rows and
    attempt receipts remain intact; replacement admission must pass stage one.
    """
    if not job_ids or len(job_ids) > 5000 or len(set(job_ids)) != len(job_ids):
        raise ValueError("INVALID_HISTORY_RETIREMENT_SCOPE")
    with jobs.job_target_transaction(db):
        rows = db.query(JobRun).filter(JobRun.id.in_(job_ids)).all()
        if len(rows) != len(job_ids):
            raise ValueError("HISTORY_RETIREMENT_SCOPE_CHANGED")
        for job in rows:
            request = _load(job.request_json)
            if (job.job_type != JOB_TYPE or job.status not in jobs.TERMINAL_STATUSES
                    or request.get("dispatch_operation_budget", 1) > 2):
                raise ValueError("HISTORY_RETIREMENT_REQUIRES_LEGACY_TERMINAL_JOB")
        changed = []
        for job in rows:
            state = _load(job.result_json)
            if state.get("retirement"):
                continue
            state["retirement"] = {"retired_at": now.isoformat(), "reason": "USER_REPLACED_LEGACY_REPAIR_POLICY",
                "previous_status": state.get("status"), "previous_next_action": state.get("next_action")}
            state.update(status="retired", next_action="RETIRED_REPLAN_AFTER_LIQUIDITY_FILTER", owner_denied=True)
            job.result_json = _dump(state)
            job.result_summary_json = jobs._to_result_summary_json(state)
            job.message = "Retired legacy history job; replacement requires current liquidity qualification."
            job.updated_at = now
            changed.append(job.id)
        db.commit()
    return {"status": "retired", "job_ids": changed, "retired_count": len(changed)}


def _stop_requested():
    token = current_job_stop.get()
    return token is not None and token.requested.is_set()


def historical_repair_candidate(payload):
    return bool(set(payload.get("missing") or ()) & {
        "TW_TECHNICAL_INSUFFICIENT_BARS", "TW_TECHNICAL_DECISION_WINDOW_GAP",
        "TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE", "PRICE_BASIS_EVENT_COVERAGE_REQUIRED",
        "TW_TECHNICAL_SEED_GAP", "TW_ANALYSIS_PRICE_BASIS_UNRESOLVED", "TW_TECHNICAL_SEED_VOLUME_MISSING",
    })


def _steps(plan):
    groups = {}
    for day, actions in plan["dates"].items():
        for action in actions:
            groups.setdefault((day[:7], action), []).append(day)
    order = {"calendar_year": -1, "instrument_event_refresh": 0, "daily_backfill": 1, "corporate_event_refresh": 2}
    return [(month + ":" + action, action, sorted(groups[(month, action)]))
            for month, action in sorted(groups, key=lambda item: (-int(item[0].replace("-", "")), order.get(item[1], len(order))))]


def _date_attempts(attempt):
    """Read legacy month claims as exact-date claims in the SAME JobRun ledger."""
    if "date_attempts" in attempt:
        return attempt["date_attempts"]
    return {day: {name: attempt[name] for name in ("count", "retry_at", "status", "receipt") if name in attempt}
            for day in attempt.get("dates", [])}


def _retryable_claim(plan, claim):
    if plan.get("repair_scope") != "fixed_postclose":
        return claim["count"] < MAX_ATTEMPTS
    receipt = claim.get("receipt") or {}
    if claim.get("status") == "denied" or receipt.get("error_type") == "PermissionError":
        return False
    if any(month.get("source_exhausted") or month.get("http_status_code") == 410
           for month in receipt.get("months", [])):
        return False
    if (receipt.get("provider_failure") or {}).get("http_status_code") == 410:
        return False
    # A successful exhaustive venue report can only establish its documented scope.
    # A repeated download of the same annual archive cannot resolve a different family.
    if receipt.get("family") and receipt.get("status") == "success":
        return False
    if (_operation_error(claim) or receipt.get("provider_failure") or receipt.get("failure_details")
            or receipt.get("error_message") or claim.get("status") == "attempting"):
        return True
    # Only a newly advanced official multi-report acquisition, a transport
    # failure, or an uncertain pre-IO claim warrants repeating the same dates.
    return bool(claim.get("next_official_family"))


def _retry_times(plan, state):
    times = []
    for key, action, days in _steps(plan):
        claims = _date_attempts(state.get("attempts", {}).get(key, {}))
        provider_due = state.get("operation_retry_at", {}).get(action)
        for day in days:
            claim = claims.get(day)
            if claim and _retryable_claim(plan, claim):
                times.append(max([claim["retry_at"], provider_due] if provider_due else [claim["retry_at"]],
                                 key=datetime.fromisoformat))
            elif not claim and provider_due:
                times.append(provider_due)
    return times


def _next_step(plan, state, now):
    if state.get("owner_denied"):
        return None
    steps = [s for s in _steps(plan) if s[1] not in state.get("operation_retry_at", {}) or
             datetime.fromisoformat(state["operation_retry_at"][s[1]]) <= now]
    attempts = state.get("attempts", {})
    # Event clarification precedes official OHLC for an UNKNOWN month. After
    # that first attempt, unattempted work proceeds even if the page was empty:
    # genuine positive traded evidence can resolve UNKNOWN at canonical owner.
    for key, action, days in steps:
        claimed = _date_attempts(attempts.get(key, {}))
        fresh = [day for day in days if day not in claimed]
        if fresh:
            return key, action, fresh
    for key, action, days in steps:
        claimed = _date_attempts(attempts.get(key, {}))
        due = [day for day in days if _retryable_claim(plan, claimed[day])
               and datetime.fromisoformat(claimed[day]["retry_at"]) <= now]
        if due:
            return key, action, due
    return None


def read_pending_historical_repair_stocks(db, *, now):
    """Read due JobRun obligations during the producer's existing header read.

    This looks up this job type's compact continuation fields, never market
    inputs. A ready header may finish an existing bootstrap but cannot create one.
    """
    action = func.json_extract(JobRun.result_json, "$.next_action")
    retry = func.json_extract(JobRun.result_json, "$.next_retry_at")
    rows = db.query(JobRun.target, action, retry).filter(JobRun.job_type == JOB_TYPE,
        func.coalesce(func.json_extract(JobRun.request_json, "$.repair_scope"), "daily").notin_(("mid_swing", "fixed_postclose")),
        JobRun.status.in_(jobs.TERMINAL_STATUSES), action.in_(
            ("NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", "WAIT_RETRY"))).all()
    return {target.split(":", 1)[0] for target, next_action, retry_at in rows
            if next_action != "WAIT_RETRY" or datetime.fromisoformat(retry_at) <= now}


def continue_existing_historical_input_repair(db, *, stock_id, now):
    job = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.startswith(stock_id + ":daily:")).order_by(JobRun.id.desc()).first()
    if job is None or job.status not in jobs.TERMINAL_STATUSES:
        return {"submitted": False}
    if _load(job.request_json).get("repair_scope") in {"mid_swing", "fixed_postclose"}:
        return {"submitted": False}  # The research tick owns its shared IO budget.
    state = _load(job.result_json)
    if (state.get("next_action") not in {"NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", "WAIT_RETRY"}
            or _next_step(state["remaining"], state, now) is None):
        return {"submitted": False}
    request = _load(job.request_json)
    request["dispatch_operation_budget"] = settings.taiwan_mid_swing_history_external_calls
    job.request_json = _dump(request)
    return {"submitted": jobs.continue_job(db, job_id=job.id, task=run_taiwan_historical_input_repair_job)}


def read_due_mid_swing_history_repairs(db, *, stock_ids, now, after_stock=""):
    """Bounded existing JobRun obligations for this tick, including crash recovery.

    Latest Mid-Swing job per stock wins within its owning scope. No market IO.
    Rotation lives in the original research checkpoint; future retries yield.
    """
    if not stock_ids:
        return {"stock_ids": [], "examined": 0, "after_stock": after_stock}
    symbol = func.substr(JobRun.target, 1, func.instr(JobRun.target, ":") - 1)
    latest = (select(func.max(JobRun.id)).where(JobRun.job_type == JOB_TYPE,
        func.json_extract(JobRun.request_json, "$.repair_scope") == "mid_swing",
        symbol.in_(stock_ids)).group_by(symbol))
    rows = list(db.query(JobRun).filter(JobRun.id.in_(latest), JobRun.status.in_(jobs.TERMINAL_STATUSES),
        func.json_extract(JobRun.request_json, "$.repair_scope") == "mid_swing",
        func.json_extract(JobRun.result_json, "$.next_action").in_(
            ("NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB", "WAIT_RETRY"))).order_by(
                case((symbol > after_stock, 0), else_=1), symbol).limit(50).all())
    due = [job.target.split(":", 1)[0] for job in rows
            if _next_step((_load(job.result_json).get("remaining") or {"dates": {}}),
                          _load(job.result_json), now) is not None][:10]
    return {"stock_ids": due, "examined": len(rows),
            "after_stock": rows[-1].target.split(":", 1)[0] if rows else after_stock}


def read_mid_swing_repaired_handoff(db, *, records, after_stock=""):
    """One locally executable handoff from the original checkpoint/JobRun.

    A repaired receipt is only a wakeup. Today's canonical readiness, snapshot
    revisions and final research qualification are still checked by the runner.
    """
    obligations = {}
    for symbol, item in records.items():
        handoff = item.get("repair_handoff") or {}
        result = item.get("repair") or {}
        job_id = handoff.get("job_id") if handoff.get("status") == "pending" else result.get("job_id")
        if (not job_id or item.get("research_attempts", 0) >= 2
                or handoff.get("job_id") == job_id and handoff.get("status") in {"completed", "waiting_repair"}
                or item.get("reason") in {"MID_SWING_HISTORY_BLOCKED", "MID_SWING_INPUT_BLOCKED"}
                    and not item.get("source_change_pending")):
            continue
        if (item.get("reason") == "MID_SWING_HISTORY_REPAIR_PENDING"
                # Rollover preserves the Job ID but relabels unfinished work.
                # A repaired Job remains only a wakeup for today's canonical read.
                or item.get("detail_pending") is True and not item.get("research_evaluated")
                    and item.get("reason") in {"UNFINISHED_BATCH", "RESEARCH_SAMPLE_ONLY", "TICK_TIME_BUDGET"}
                or handoff.get("job_id") == job_id and handoff.get("status") == "pending"):
            obligations[job_id] = symbol
    if not obligations:
        return None
    symbol = func.substr(JobRun.target, 1, func.instr(JobRun.target, ":") - 1)
    rows = list(db.query(JobRun.id, symbol).filter(JobRun.id.in_(obligations), JobRun.job_type == JOB_TYPE,
        JobRun.status == "success", func.json_extract(JobRun.request_json, "$.repair_scope") == "mid_swing",
        func.json_extract(JobRun.result_json, "$.status") == "repaired",
        func.json_extract(JobRun.result_json, "$.next_action") == "WAIT_ORIGINAL_PRICE_MAP_PRODUCER").order_by(
            case((symbol > after_stock, 0), else_=1), symbol).limit(1).all())
    row = rows[0] if rows else None
    return {"job_id": row[0], "stock_id": row[1]} if row and obligations[row[0]] == row[1] else None


def _operation_error(attempt):
    receipt = attempt.get("receipt") or {}
    return (attempt.get("status") in {"error", "denied"} or bool(receipt.get("error_type"))
        or str(receipt.get("status", "")).lower() in {"error", "failed", "deny", "denied", "policy_deny"}
        or any(str(row.get("status", "")).lower() in {"error", "failed"} for row in receipt.get("months", [])))


def _retain_fixed_failure(plan, attempt, days):
    if plan.get("repair_scope") == "fixed_postclose" and _operation_error(attempt):
        failure = {"attempt": attempt["count"], "dates": list(days), "receipt": attempt["receipt"]}
        attempt.setdefault("first_failure", failure)
        attempt["last_failure"] = failure


def summarize_historical_input_job(job, *, now):
    """JSON-safe bounded observation; worker status and domain outcome are orthogonal."""
    receipt = jobs.read_job_domain_receipt(job)
    state, request = receipt["domain_result"] or {}, _load(job.request_json)
    if state and not any(key in state for key in ("remaining", "after", "attempts", "before", "before_revision", "after_revision")):
        state = {}
        receipt.update(domain_observation_status="unknown", receipt_error="JOB_DOMAIN_RESULT_NOT_OBSERVED")
    plan = state.get("remaining") or {"dates": {}}
    step = _next_step(plan, state, now)
    attempts_observed = isinstance(state.get("attempts"), dict)
    attempts = state.get("attempts") if attempts_observed else {}
    ordered = sorted(attempts.items(), key=lambda item: item[1].get("retry_at", ""), reverse=True)
    errors = sum(_operation_error(attempt) for attempt in attempts.values())
    unresolved = sum((attempt.get("receipt") or {}).get("status") in {"unresolved", "partial"}
                     and not _operation_error(attempt) for attempt in attempts.values())
    workflow = ("active" if job.status in jobs.ACTIVE_STATUSES else "retired" if state.get("retirement") else "owner_denied" if state.get("owner_denied")
        else "unknown" if not state else "repaired" if state.get("status") == "repaired" else "due" if step
        else "cooldown" if any(datetime.fromisoformat(value) > now for value in _retry_times(plan, state))
        else "blocked")
    return {"job_id": job.id, "job_status": job.status, "job_basis": request.get("basis"),
        "repair_scope": request.get("repair_scope", "daily"),
        **{key: receipt[key] for key in ("domain_observation_status", "receipt_source", "pause_reason", "receipt_error")},
        "observed_at": now.isoformat(), "job_updated_at": (
            job.updated_at.replace(tzinfo=timezone.utc) if job.updated_at.tzinfo is None else job.updated_at
        ).isoformat() if job.updated_at else None,
        "repair_status": state.get("status"), "continuation_status": workflow, "dispatch": state.get("dispatch"),
        "next_action": state.get("next_action"), "next_retry_at": state.get("next_retry_at"),
        "remaining_date_count": len(plan["dates"]) if isinstance((state.get("remaining") or {}).get("dates"), dict) else None,
        "blocked_count": len(plan["blocked"]) if isinstance(plan.get("blocked"), list) else None,
        "blocked_reason_counts": dict(Counter(reason for row in plan["blocked"] for reason in row.get("reasons", [])))
            if isinstance(plan.get("blocked"), list) else None,
        "after": state.get("after"), "before_revision": state.get("before_revision"), "after_revision": state.get("after_revision"),
        "operation_error_count": errors if attempts_observed else None, "unresolved_operation_count": unresolved if attempts_observed else None,
        "current_unresolved_operation": bool(ordered and workflow not in {"active", "repaired"}
            and (ordered[0][1].get("receipt") or {}).get("status") in {"unresolved", "partial"}
            and not _operation_error(ordered[0][1])) if attempts_observed else None,
        "historical_operation_error": bool(errors or any(a.get("first_failure") for a in attempts.values())) if attempts_observed else None,
        "current_operation_error": bool(ordered and _operation_error(ordered[0][1]) and workflow not in {"active", "repaired"}) if attempts_observed else None,
        "attempt_outcomes": dict(Counter(attempt.get("status", "unknown") for attempt in attempts.values())) if attempts_observed else None,
        "owner_outcomes": dict(Counter((attempt.get("receipt") or {}).get("status", "unknown") for attempt in attempts.values())) if attempts_observed else None,
        "next_step": {"month": step[0].split(":", 1)[0], "operation": step[1], "date_count": len(step[2])} if step else None,
        "recent_operations": [{"key": key, "attempt_status": attempt.get("status"), "count": attempt.get("count"),
            "date_count": len(attempt.get("dates", [])), "retry_at": attempt.get("retry_at"),
            "receipt": attempt.get("receipt")} for key, attempt in ordered[:3]] if attempts_observed else None}


def admit_taiwan_historical_input_repair(db, *, stock_id, basis, input_revision, now,
                                       repair_scope: Literal["daily", "mid_swing", "screening_daily", "fixed_postclose"] = "daily",
                                       allow_submit: bool = True, deadline: float | None = None,
                                       operation_budget: int = 1):
    """Bounded local reread and durable gap dedupe; never provider IO."""
    if repair_scope not in {"daily", "mid_swing", "screening_daily", "fixed_postclose"}:
        raise ValueError("Unsupported historical repair scope")
    if type(operation_budget) is not int or not 1 <= operation_budget <= MAX_MISSING_ONLY_FETCH_MONTHS:
        raise ValueError("historical dispatch operation budget exceeds supported bounds")
    before = readiness.read_taiwan_historical_repair_input(db, stock_id=stock_id, to_date=basis,
        **({"repair_scope": repair_scope} if repair_scope != "daily" else {}))
    plan = readiness.plan_taiwan_historical_input_repair(before, to_date=basis)
    if not plan["dates"]:
        return {"status": "ready" if repair_scope in {"mid_swing", "screening_daily", "fixed_postclose"} and readiness._ready(before)
                    and not (repair_scope == "fixed_postclose" and plan["blocked"]) else "not_repairable",
                "submitted": False, "pending": False, "readiness": _summary(before), "blocked": plan["blocked"],
                "blocked_reason_counts": dict(Counter(reason for row in plan["blocked"] for reason in row["reasons"])),
                "next_action": "REVIEW_CANONICAL_BLOCKERS" if plan["blocked"] else "USE_CURRENT_CANONICAL_INPUTS"}
    # Pin exact gap identity, independent of basis rollover, global event-cache
    # fetch times and revision bumps caused solely by a failed Raw receipt.
    gap_id = sha256(_dump(plan["dates"]).encode()).hexdigest()
    prefix = stock_id + ":daily:"
    if not allow_submit or deadline is not None and monotonic() >= deadline:
        # Classifying a pending/cooldown gap with no IO reservation cannot
        # create/continue a Job. It needs no enqueue lock or SQLite writer.
        if db.new or db.dirty or db.deleted:
            raise RuntimeError("JOB_TARGET_UNEXPECTED_WRITES")
        return _admit_locked(db, stock_id=stock_id, basis=basis, input_revision=input_revision,
            now=now, plan=plan, gap_id=gap_id, prefix=prefix, repair_scope=repair_scope,
            allow_submit=False, deadline=deadline, operation_budget=operation_budget)
    # JobService reserves the existing SQLite writer before read/create, also
    # covering independent producers without a new schema or job ledger.
    options = {"max_wait_seconds": min(0.2, max(0.001, deadline - monotonic()))} if (
        repair_scope in {"mid_swing", "screening_daily", "fixed_postclose"} and deadline is not None) else {}
    try:
        with jobs.job_target_transaction(db, **options):
            return _admit_locked(db, stock_id=stock_id, basis=basis, input_revision=input_revision,
                                 now=now, plan=plan, gap_id=gap_id, prefix=prefix, repair_scope=repair_scope,
                                 allow_submit=allow_submit, deadline=deadline, operation_budget=operation_budget)
    except jobs.JobExecutionCapacityFull as exc:
        if not options or str(exc) != "JOB_TARGET_ADMISSION_BUSY":
            raise
        return {"status": "capacity_deferred", "submitted": False, "pending": True,
                "next_action": "WAIT_JOB_ADMISSION_CAPACITY"}


def _admit_locked(db, *, stock_id, basis, input_revision, now, plan, gap_id, prefix, repair_scope="daily",
                  allow_submit=True, deadline=None, operation_budget=1):
    prior = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.startswith(prefix)).order_by(JobRun.id.desc()).all()
    for job in prior:
        if _load(job.result_json).get("retirement"):
            continue
        if job.status in jobs.ACTIVE_STATUSES:
            db.rollback()
            return {"status": "active", "submitted": False, "pending": True, "job_id": job.id}
    for job in prior:
        request = _load(job.request_json)
        if _load(job.result_json).get("retirement"):
            continue
        if _load(job.result_json).get("owner_denied"):
            db.rollback()
            return {"status": "owner_denied", "submitted": False, "pending": False, "job_id": job.id}
        if (request.get("repair_scope") == "mid_swing" and repair_scope == "daily"
                and set(plan["dates"]) & set(request["dates"])):
            db.rollback()
            return {"status": "owned_by_mid_swing", "submitted": False, "job_id": job.id}
        if (set(plan["dates"]) <= set(request["dates"]) or repair_scope == "fixed_postclose"
                and request.get("basis") == basis.isoformat()):
            state = _load(job.result_json)
            if (state.get("next_action") == "REVIEW_CANONICAL_READBACK_FAILURE" and state.get("next_retry_at")
                    and datetime.fromisoformat(state["next_retry_at"]) > now
                    and request.get("input_revision") == input_revision):
                db.rollback()
                return {"status": "readback_failure", "submitted": False, "job_id": job.id,
                    "next_retry_at": state["next_retry_at"], "pending": True}
            if _next_step(plan, state, now) is None:
                db.rollback()
                retries = _retry_times(plan, state)
                return {"status": "cooldown_or_exhausted", "submitted": False, "job_id": job.id,
                        "pending": bool(retries), "next_retry_at": min(retries, key=datetime.fromisoformat) if retries else None}
            if not allow_submit or deadline is not None and monotonic() >= deadline:
                db.rollback()
                return {"status": "budget_deferred", "submitted": False, "pending": True, "job_id": job.id}
            if repair_scope == "fixed_postclose":
                request.update(repair_scope=repair_scope, basis=str(basis), dates=plan["dates"], input_revision=input_revision)
            elif repair_scope == "mid_swing" and request.get("repair_scope") not in {"mid_swing", "fixed_postclose"}:
                # Expand the reader of the SAME gap, never its dates/attempts.
                request["repair_scope"] = repair_scope
            request["dispatch_operation_budget"] = operation_budget
            job.request_json = _dump(request)
            submitted = jobs.continue_job(db, job_id=job.id, task=run_taiwan_historical_input_repair_job)
            return {"status": "continued", "submitted": submitted, "pending": True, "job_id": job.id}
    if not allow_submit or deadline is not None and monotonic() >= deadline:
        db.rollback()
        return {"status": "budget_deferred", "submitted": False, "pending": True}
    request = {"stock_id": stock_id, "timeframe": "daily", "basis": basis.isoformat(),
               "input_revision": input_revision, "gap_id": gap_id, "dates": plan["dates"]}
    request["dispatch_operation_budget"] = operation_budget
    if repair_scope != "daily":
        request["repair_scope"] = repair_scope
    # A genuinely new gap may coexist with an exhausted older gap. Carry the
    # older month's attempt budget forward instead of bootstrapping it daily.
    inherited = {}
    for key, _, days in _steps(plan):
        carried_dates = {}
        for job in prior:
            attempt = _load(job.result_json).get("attempts", {}).get(key)
            for day, claim in _date_attempts(attempt or {}).items():
                if day in days and day not in carried_dates:
                    carried_dates[day] = {**claim, "prior_job_id": job.id}
        if carried_dates:
            inherited[key] = {"count": max(claim["count"] for claim in carried_dates.values()),
                "dates": sorted(carried_dates), "date_attempts": carried_dates,
                "retry_at": max(claim["retry_at"] for claim in carried_dates.values()), "status": "inherited"}
    if inherited:
        request["inherited_attempts"] = inherited
    job, created = jobs.enqueue_job(db, job_type=JOB_TYPE, target=prefix + gap_id,
        request=request, task=run_taiwan_historical_input_repair_job, dedupe_active=True,
        message="Queued single-stock bounded historical input repair.")
    return {"status": "queued", "submitted": created, "pending": True, "job_id": job.id}


def prepare_taiwan_mid_swing_history(db, *, stock_id, basis, input_revision, now, budget, persist, repair_scope="mid_swing"):
    """Reserve a bounded existing JobRun batch from the shared tick budget.

    The worker owns IO and attempt receipts. Fixed research continues its own
    remaining dates through JobService. Other producers retain tick admission.
    """
    if budget["deadline"] is not None and monotonic() >= budget["deadline"]:
        return {"status": "budget_deferred", "submitted": False, "pending": True,
                "canonical_read_observed": False}
    # Any active history job already owns the stock's history preparation.
    # Do not reconstruct daily/history/weekly bars merely to rediscover that
    # queued/running/paused owner. Completion returns through the normal fresh
    # canonical read below; this receipt is pending, never readiness evidence.
    active = db.query(JobRun).populate_existing().filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.startswith(stock_id + ":daily:"), JobRun.status.in_(jobs.ACTIVE_STATUSES)).order_by(JobRun.id.desc()).first()
    if active is not None:
        return {"status": "active", "submitted": False, "pending": True, "job_id": active.id,
                "canonical_read_observed": False, "observed_at": now.isoformat(),
                "next_action": "WAIT_EXISTING_HISTORY_JOB",
                "latest_job": summarize_historical_input_job(active, now=now)}
    batch_steps = budget.get("batch_steps", 1)
    if type(batch_steps) is not int or not 1 <= batch_steps <= MAX_MISSING_ONLY_FETCH_MONTHS:
        raise ValueError("mid-swing operation budget exceeds supported bounds")
    allowed = budget["remaining_calls"] > 0
    reserved = min(budget["remaining_calls"], batch_steps) if allowed else 0
    if allowed:
        budget["remaining_calls"] -= reserved  # reserve entire batch before enqueue, including uncertainty
        persist()
    result = admit_taiwan_historical_input_repair(db, stock_id=stock_id, basis=basis,
        input_revision=input_revision, now=now, repair_scope=repair_scope,
        allow_submit=allowed, deadline=budget["deadline"], operation_budget=reserved or 1)
    result["canonical_read_observed"] = True
    result["reserved_operations"] = reserved if result.get("submitted") else 0
    if allowed and not result.get("submitted"):
        # Admission/readback is local. Only an accepted worker step can spend
        # this tick's IO reservation; cache-ready neighbours retain the budget.
        budget["remaining_calls"] += reserved
        persist()
    job = (db.query(JobRun).populate_existing().filter(JobRun.id == result["job_id"], JobRun.job_type == JOB_TYPE,
        JobRun.target.startswith(stock_id + ":daily:")).first()) if result.get("job_id") else None
    if job is not None:
        result["latest_job"] = summarize_historical_input_job(job, now=now)
    result["observed_at"] = now.isoformat()
    return result


def _receipt(receipt):
    # Retain official owner outcome/Raw IDs without copying raw pages into Jobs.
    keys = ("status", "reason", "error_type", "request_count", "provider_failure", "event_count", "acquisition_reused", "listing_boundary",
            "family", "reports", "remaining_report_families", "failure_details", "error_message", "missing_only",
            "remaining_months", "remaining_dates", "blocked", "next_action")
    return {**{key: receipt[key] for key in keys if key in receipt}, "months": [
        {key: row.get(key) for key in ("month", "status", "raw_result_id", "http_status_code",
                                      "error_message", "inserted_count", "parsed_count")}
        | {key: row[key] for key in ("fetch_log_id", "requested_dates", "repair_dates", "out_of_scope_count", "preserved_count", "actual_missing_dates",
                "remaining_dates", "blocked", "canonical_qualified", "next_action", "error_type",
                "raw_result_ids", "external_call_count", "source_exhausted", "retry_at", "retry_after_seconds", "limitations") if key in row}
        for row in receipt.get("months", [])]}


def recover_budget_starved_history_step(db, *, job_id, step_key, now):
    """Explicit recovery of the known 1ms GET failure, retaining its receipt/count.

    This does not dispatch IO or forgive an uncertain acquisition. The owning
    admission must still reserve a new bounded operation in the SAME JobRun.
    """
    with jobs.job_target_transaction(db):
        job = jobs.get_job(db, job_id)
        state = _load(job.result_json)
        attempt = state.get("attempts", {}).get(step_key, {})
        receipt = attempt.get("receipt") or {}
        months = receipt.get("months") or []
        if (job.job_type != JOB_TYPE or job.status not in jobs.TERMINAL_STATUSES
                or state.get("owner_denied") or not step_key.endswith(":daily_backfill")
                or attempt.get("status") != "attempted" or len(months) != 1
                or receipt.get("status") != "error"):
            raise ValueError("HISTORY_BUDGET_RECOVERY_NOT_PROVEN")
        row = months[0]
        if (row.get("status") != "error" or row.get("raw_result_id") is not None
                or row.get("http_status_code") is not None or row.get("parsed_count") != 0
                or row.get("inserted_count") != 0
                or "Read timed out. (read timeout=0.001)" not in str(row.get("error_message"))):
            raise ValueError("HISTORY_BUDGET_RECOVERY_NOT_PROVEN")
        claims = _date_attempts(attempt)
        eligible = {day: claim for day, claim in claims.items()
                    if day in (state.get("remaining") or {}).get("dates", {})
                    and claim.get("status") == "attempted" and claim.get("receipt") == receipt
                    and 0 < claim.get("count", MAX_ATTEMPTS) < MAX_ATTEMPTS
                    and datetime.fromisoformat(claim["retry_at"]) > now}
        if not eligible:
            return {"status": "unchanged", "job_id": job_id, "recovered_dates": 0}
        recovery = {"reason": "CONFIRMED_BUDGET_STARVED_HTTP_TIMEOUT", "recovered_at": now.isoformat(),
                    "step_key": step_key, "receipt": deepcopy(receipt),
                    "previous_claims": deepcopy(eligible)}
        state.setdefault("budget_recoveries", []).append(recovery)
        for claim in eligible.values():
            claim["retry_at"] = now.isoformat()
        attempt.update(date_attempts=claims, retry_at=min(claim["retry_at"] for claim in claims.values()))
        state.update(next_action="NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB")
        state.pop("next_retry_at", None)
        job.result_json = _dump(state)
        db.commit()
        return {"status": "recovered", "job_id": job_id, "recovered_dates": len(eligible),
                "step_key": step_key, "attempt_count_retained": attempt["count"],
                "receipt_sha256": sha256(_dump(receipt).encode()).hexdigest()}


def _summary(value):
    blockers = value.get("day_state_blockers") or []
    result = {**{key: value.get(key) for key in (
        "available_bar_count", "expected_minimum_bar_count", "coverage_status", "from_date", "to_date",
        "technical_decision_usable", "technical_reasons", "required_bars", "decision_window",
        "weekly_decision_usable", "weekly_completed_bar_count", "weekly_required_bars", "history_requirement",
        "repair_from_date", "listing_boundary", "monthly_decision_usable")},
        "day_state_blocker_count": len(blockers),
        "day_state_reason_counts": dict(Counter(reason for item in blockers for reason in item["reasons"]))}
    def dates_to_iso(item):
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        if isinstance(item, dict):
            return {key: dates_to_iso(child) for key, child in item.items()}
        if isinstance(item, (tuple, list)):
            return [dates_to_iso(child) for child in item]
        return item
    return dates_to_iso(result)


def repair_taiwan_historical_input_job_step(db, job_id, *, clock=lambda: datetime.now(timezone.utc)):
    job = jobs.get_job(db, job_id)
    request, state = _load(job.request_json), _load(job.result_json)
    if not state.get("attempts"):
        state["attempts"] = request.get("inherited_attempts", {})
    reserved = request.get("dispatch_operation_budget", 1)
    if type(reserved) is not int or not 1 <= reserved <= MAX_MISSING_ONLY_FETCH_MONTHS:
        raise ValueError("invalid historical dispatch operation budget")
    try:
        symbol, basis = request.get("stock_id"), date.fromisoformat(request.get("basis", ""))
        if job.job_type != JOB_TYPE or not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("wrong historical repair identity")
    except (TypeError, ValueError) as exc:
        raise jobs.JobExecutionError("HISTORICAL_REPAIR_REQUEST_IDENTITY_INVALID",
            result={"status": "blocked", "reason": "HISTORICAL_REPAIR_REQUEST_IDENTITY_INVALID"}) from exc
    scope = {"repair_scope": request["repair_scope"]} if "repair_scope" in request else {}
    started = monotonic()
    deadline = started + (settings.taiwan_history_completion_time_budget_seconds if reserved > 2 else 30)
    before = readiness.read_taiwan_historical_repair_input(db, stock_id=symbol, to_date=basis, **scope)
    initial = _summary(before)
    initial_revision = read_input_revisions(db, [symbol]).get(symbol, 0)
    observation = before
    dispatch = {"reserved_operations": reserved, "charged_operations": 0, "steps": 0,
                "reused_acquisitions": 0, "inserted_rows": 0, "canonical_reads": 1}
    state["dispatch"] = dispatch
    # Local receipt reuses may advance without spending an external reservation,
    # but even those steps are bounded. Each real operation remains one month.
    def yield_to_waiting_job():
        if scope.get("repair_scope") == "fixed_postclose" and dispatch["steps"] and jobs.history_capacity_requested():
            dispatch["yielded_to_queue"] = True
        return dispatch.get("yielded_to_queue", False)

    for _ in range(reserved * 2):
        plan = readiness.plan_taiwan_historical_input_repair(observation, to_date=basis)
        if scope.get("repair_scope") != "fixed_postclose":
            plan["dates"] = {day: actions for day, actions in plan["dates"].items() if day in request["dates"]}
        state.update(status="partial", stock_id=symbol, gap_id=request["gap_id"], basis=str(basis),
                     before=initial, before_revision=initial_revision)
        step = _next_step(plan, state, clock())
        if not step or dispatch["charged_operations"] >= reserved or deadline - monotonic() <= 1 or _stop_requested() or yield_to_waiting_job():
            break
        key, operation, days = step
        if operation == "daily_backfill" and request.get("repair_scope") in {"mid_swing", "screening_daily", "fixed_postclose"}:
            prior_steps = dispatch["steps"]
            _execute_price_range(db, job, state, plan, basis=basis, symbol=symbol,
                                 deadline=deadline, clock=clock, yield_to_waiting_job=yield_to_waiting_job)
            observation = readiness.read_taiwan_historical_repair_input(db, stock_id=symbol, to_date=basis, **scope)
            dispatch["canonical_reads"] += 1
            # Continue within the original finite step/IO budget when an event
            # operation separated the next price month. Never spin on no progress.
            if (dispatch["steps"] == prior_steps or state.get("owner_denied")
                    or _operation_error({"receipt": state.get("range_receipt")})):
                break
            continue
        if operation == "daily_backfill" and before.get("venue") == "TPEX":
            # The dated full-share report costs one operation for each session.
            days = days[:1]
        attempts = state.setdefault("attempts", {})
        previous_attempt = deepcopy(attempts.get(key))
        attempt = attempts.setdefault(key, {"count": 0})
        date_attempts = _date_attempts(attempt)
        for day in days:
            claim = date_attempts.setdefault(day, {"count": 0})
            claim.update(count=claim["count"] + 1, status="attempting",
                         retry_at=(clock() + RETRY_DELAY).isoformat())
        attempt.update(count=attempt["count"] + 1, status="attempting", dates=sorted(date_attempts),
                       date_attempts=date_attempts, retry_at=(clock() + RETRY_DELAY).isoformat())
        dispatch["charged_operations"] += 1
        dispatch["steps"] += 1
        # Pre-IO claims survive a crash. Uncertain acquisition stays charged and
        # its original cooldown is retained on the next explicitly admitted run.
        job.result_json = _dump(state)
        db.commit()
        remaining_seconds = deadline - monotonic()
        if remaining_seconds <= 1:
            # The durable claim itself can wait on a SQLite writer. No owner
            # was invoked yet: restore only this proven-not-dispatched claim.
            if previous_attempt is None:
                attempts.pop(key)
            else:
                attempts[key] = previous_attempt
            dispatch["charged_operations"] -= 1
            dispatch["steps"] -= 1
            dispatch["not_dispatched"] = {"status": "budget_deferred", "step_key": key,
                                          "reason": "CLAIM_PERSISTENCE_EXHAUSTED_BUDGET"}
            job.result_json = _dump(state)
            db.commit()
            break
        try:
            receipt = readiness.execute_taiwan_historical_input_step(db, stock_id=symbol,
                basis=basis, operation=operation, days=days,
                timeout_seconds=min(8, remaining_seconds), **scope)
            attempt.update(status="attempted", receipt=_receipt(receipt))
            if receipt.get("acquisition_reused") is True and receipt.get("request_count") == 0:
                dispatch["charged_operations"] -= 1
                dispatch["reused_acquisitions"] += 1
            dispatch["inserted_rows"] += sum(int(row.get("inserted_count") or 0) for row in receipt.get("months", []))
            if (receipt.get("error_type") == "PermissionError"
                    or str(receipt.get("status", "")).upper() in {"DENY", "DENIED", "POLICY_DENY"}):
                state["owner_denied"] = True
        except PermissionError:
            db.rollback()
            state["owner_denied"] = True
            attempt.update(status="denied", count=MAX_ATTEMPTS,
                           receipt={"status": "unresolved", "reason": "OWNER_PERMISSION_DENIED"})
        except Exception as exc:
            db.rollback()
            attempt.update(status="error", receipt={"status": "unresolved", "error_type": type(exc).__name__,
                                                   "error_message": str(exc)[:320]})
            logger.exception("Single-stock history repair failed stock=%s month=%s", symbol, key)
        _retain_fixed_failure(plan, attempt, days)
        for day in days:
            claim = date_attempts[day]
            receipt = attempt.get("receipt") or {}
            previous_family = (claim.get("receipt") or {}).get("family")
            claim.update(status=attempt["status"], receipt=receipt)
            if scope.get("repair_scope") == "fixed_postclose":
                claim["next_official_family"] = bool(receipt.get("remaining_report_families")
                    and receipt.get("family") and previous_family != receipt["family"])
                if claim["next_official_family"]:
                    claim["retry_at"] = clock().isoformat()
                retry_after = (receipt.get("provider_failure") or {}).get("retry_after_seconds")
                if type(retry_after) is int and retry_after > 0:
                    claim["retry_at"] = (clock() + timedelta(seconds=retry_after)).isoformat()
                    state.setdefault("operation_retry_at", {})[operation] = claim["retry_at"]
            if state.get("owner_denied"):
                date_attempts[day]["count"] = MAX_ATTEMPTS
        # Persist the response before the post-read, so a failing reread or a
        # crash cannot erase an already observed provider receipt.
        job.result_json = _dump(state)
        db.commit()
        observation = readiness.read_taiwan_historical_repair_input(db, stock_id=symbol, to_date=basis, **scope)
        dispatch["canonical_reads"] += 1
        state["after"] = _summary(observation)
        state["after_revision"] = read_input_revisions(db, [symbol]).get(symbol, 0)
        # The just-completed canonical reread also serves as the next step's
        # pre-read. No cross-dispatch cache or ORM objects are retained.
        if state.get("owner_denied") or _operation_error(attempt):
            break
    remaining = readiness.plan_taiwan_historical_input_repair(observation, to_date=basis)
    if scope.get("repair_scope") != "fixed_postclose":
        remaining["dates"] = {day: actions for day, actions in remaining["dates"].items() if day in request["dates"]}
    before_count, after_count = before.get("available_bar_count"), observation.get("available_bar_count")
    dispatch.update(elapsed_seconds=round(monotonic() - started, 6),
                    deadline_reached=monotonic() >= deadline,
                    stop_requested=_stop_requested(),
                    available_bar_delta=after_count - before_count if type(before_count) is int and type(after_count) is int else None,
                    unsupported_operation_dates=len(remaining.get("unsupported_operations", [])))
    state.update(after=_summary(observation), after_revision=read_input_revisions(db, [symbol]).get(symbol, 0),
                 remaining=remaining, status="repaired" if readiness._ready(observation) and not remaining["dates"]
                     and not (scope.get("repair_scope") == "fixed_postclose" and remaining["blocked"]) else "partial")
    # Existing compact Job summaries can expose concrete work, without copying
    # the full attempt ledger or confusing inserted rows with research readiness.
    state.update(attempted_count=dispatch["steps"], inserted_count=dispatch["inserted_rows"],
                 skipped_count=dispatch["reused_acquisitions"])
    state.pop("next_retry_at", None)
    if state.get("owner_denied"):
        state["next_action"] = "REVIEW_OWNER_PERMISSION_DENIED"
    elif state["status"] == "repaired":
        state["next_action"] = "WAIT_ORIGINAL_PRICE_MAP_PRODUCER"
    elif _next_step(remaining, state, clock()):
        state["next_action"] = "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"
    else:
        retries = _retry_times(remaining, state)
        state["next_action"] = "WAIT_RETRY" if retries else "REVIEW_CANONICAL_BLOCKERS"
        if retries:
            state["next_retry_at"] = min(retries, key=datetime.fromisoformat)
    return state


def _execute_price_range(db, job, state, plan, *, basis, symbol, deadline, clock, yield_to_waiting_job):
    """Bridge the original attempt ledger to BackfillProgress's monthly IO boundaries."""
    dispatch = state["dispatch"]
    budget = dispatch["reserved_operations"] - dispatch["charged_operations"]
    pending = deepcopy(plan)
    selected = {}
    # Preserve _next_step's fresh-before-retry and event-before-price ordering.
    for _ in range(budget):
        step = _next_step(pending, state, clock())
        if not step or step[1] != "daily_backfill":
            break
        key, _, days = step
        selected[key] = days
        for day in days:
            pending["dates"][day] = [op for op in pending["dates"][day] if op != "daily_backfill"]
    if not selected:
        return
    claims = {}

    def admit(month, dates):
        key = month + ":daily_backfill"
        days = [day.isoformat() for day in dates]
        if (state.get("owner_denied") or _stop_requested() or yield_to_waiting_job() or dispatch["charged_operations"] >= dispatch["reserved_operations"]
                or deadline - monotonic() <= 1 or any(day not in selected.get(key, ()) for day in days)
                or any(_operation_error(attempt) for attempt in claims.values())):
            return False
        attempts = state.setdefault("attempts", {})
        previous = deepcopy(attempts.get(key))
        attempt = attempts.setdefault(key, {"count": 0})
        date_attempts = _date_attempts(attempt)
        for day in days:
            claim = date_attempts.setdefault(day, {"count": 0})
            claim.update(count=claim["count"] + 1, status="attempting",
                         retry_at=(clock() + RETRY_DELAY).isoformat())
        attempt.update(count=attempt["count"] + 1, status="attempting", dates=sorted(date_attempts),
                       date_attempts=date_attempts, retry_at=(clock() + RETRY_DELAY).isoformat())
        dispatch["charged_operations"] += 1
        dispatch["steps"] += 1
        job.result_json = _dump(state)
        db.commit()  # Claim before the monthly provider IO, including on cold restart.
        if deadline - monotonic() <= 1:
            if previous is None:
                attempts.pop(key)
            else:
                attempts[key] = previous
            dispatch["charged_operations"] -= 1
            dispatch["steps"] -= 1
            dispatch["not_dispatched"] = {"status": "budget_deferred", "step_key": key,
                "reason": "CLAIM_PERSISTENCE_EXHAUSTED_BUDGET"}
            job.result_json = _dump(state)
            db.commit()
            return False
        claims[key] = attempt
        return min(8, deadline - monotonic())

    def record(row):
        key = row["month"] + ":daily_backfill"
        attempt = claims[key]
        attempt.update(status="attempted", receipt=_receipt({"status": row["status"], "months": [row]}))
        _retain_fixed_failure(plan, attempt, row.get("repair_dates", selected[key]))
        if row.get("error_type") == "PermissionError":
            state["owner_denied"] = True
        provider_due = None
        if plan.get("repair_scope") == "fixed_postclose":
            if row.get("retry_at"):
                provider_due = datetime.fromtimestamp(row["retry_at"], timezone.utc)
            elif row.get("retry_after_seconds") is not None or row.get("http_status_code") == 429:
                delay = row.get("retry_after_seconds")
                provider_due = clock() + (timedelta(seconds=delay) if delay is not None else RETRY_DELAY)
            if provider_due:
                state.setdefault("operation_retry_at", {})["daily_backfill"] = provider_due.isoformat()
        for day in row.get("repair_dates", selected[key]):
            if day in attempt["date_attempts"]:
                attempt["date_attempts"][day].update(status=attempt["status"], receipt=attempt["receipt"])
                if provider_due:
                    attempt["date_attempts"][day]["retry_at"] = provider_due.isoformat()
                if state.get("owner_denied"):
                    attempt["date_attempts"][day]["count"] = MAX_ATTEMPTS
        dispatch["inserted_rows"] += int(row.get("inserted_count") or 0)
        job.result_json = _dump(state)
        db.commit()  # Keep Raw receipt even when the following canonical read fails.

    def checkpoint(evidence):
        state["range_checkpoint"] = evidence
        job.result_json = _dump(state)
        db.commit()

    days = [day for values in selected.values() for day in values]
    receipt = readiness.execute_taiwan_historical_price_range(db, stock_id=symbol, basis=basis,
        repair_scope=_load(job.request_json).get("repair_scope", "mid_swing"),
        days=days, max_fetch_months=budget, before_month=admit, after_month=record,
        checkpoint=checkpoint, timeout_seconds=min(8, max(0.001, deadline - monotonic())))
    state["range_receipt"] = _receipt(receipt)
    job.result_json = _dump(state)
    db.commit()


def run_taiwan_historical_input_repair_job(job_id: int) -> None:
    # Drain stops acquisition at the next monthly boundary and publishes its
    # remaining domain work. The same Job resumes on the owning scheduler visit.
    def worker(db, progress):
        try:
            return repair_taiwan_historical_input_job_step(db, job_id)
        except jobs.JobExecutionError:
            raise
        except Exception as exc:
            # Preserve the pre-IO attempt even if canonical post-read fails.
            db.rollback()
            state = _load(jobs.get_job(db, job_id).result_json)
            state.update(status="partial", next_action="REVIEW_CANONICAL_READBACK_FAILURE",
                         error_type=type(exc).__name__, error_message=str(exc)[:320], next_retry_at=(datetime.now(timezone.utc) + RETRY_DELAY).isoformat())
            if isinstance(exc, PermissionError):
                state["owner_denied"] = True
            logger.exception("Historical input canonical reread failed job=%s", job_id)
            return state
    jobs.run_tracked_job(job_id, worker, expected_job_type=JOB_TYPE)
    from app.jobs.tw_fixed_research import wake_after_history
    with jobs.SessionLocal() as db:
        job = jobs.get_job(db, job_id)
        if job.job_type != JOB_TYPE:
            return
        state = _load(job.result_json)
        if (_load(job.request_json).get("repair_scope") == "fixed_postclose"
                and state.get("next_action") == "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"
                and state.get("dispatch", {}).get("steps") and not _stop_requested()):
            # Return the default executor to its queue after each range slice. JobService
            # re-arms this same JobRun when capacity opens, including after a lifecycle pause.
            try:
                if jobs.continue_job(db, job_id=job_id, task=run_taiwan_historical_input_repair_job):
                    return
            except jobs.JobAdmissionClosed:
                return
        from app.db.models import FixedResearchResult
        from sqlalchemy import inspect
        if inspect(db.get_bind()).has_table(FixedResearchResult.__tablename__):
            wake_after_history(db, job_id)
