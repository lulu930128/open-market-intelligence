"""Single-stock history repair for the original producer/research demand.

JobRun retains the original demand, exact-date acquisition receipts, and the
fresh canonical readback. JobService resumes incomplete slices and cooldowns
in the existing lane.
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

from app.db.query_expressions import json_integer
from app.db.models import JobRun
from app.config import settings
from app.market.backfill import MAX_MISSING_ONLY_FETCH_MONTHS
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import aliased
from app.jobs import service as jobs
from app.jobs.job_types import TAIWAN_HISTORICAL_INPUT_REPAIR_JOB_TYPE as JOB_TYPE
from app.jobs import tw_technical_input_readiness as readiness
from app.jobs.cooperative import JobPaused, current_job_stop
from app.db.write_coordination import SqliteWriteBusyError, is_sqlite_locked_error
from app.market.price_map_snapshot_repository import read_input_revisions
from app.utils.backfill_checkpoint import record_backfill_plan

logger = logging.getLogger(__name__)
RECEIPT_VERSION = "omi.tw.historical_input_repair.v2"
CONTINUE = "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"
WAIT_RETRY = "WAIT_RETRY"
READBACK_FAILURE = "REVIEW_CANONICAL_READBACK_FAILURE"
WAIT_SUCCESSOR = "REVIEW_REQUIREMENT_SUCCESSOR"
MAP_REPAIR_SCOPES = ("daily", "price_map_daily")
MID_SWING_READINESS_POLICY = "tw.observation.history.required_periods.v4"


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
        "MARKET_CALENDAR_COVERAGE_UNKNOWN", "TW_TECHNICAL_CALENDAR_COVERAGE_UNKNOWN",
        "TW_TECHNICAL_SEED_COVERAGE_UNKNOWN",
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


def _failure_class(claim):
    if claim.get("classification"):
        return claim["classification"]
    if claim.get("status") == "attempting":
        return "dispatch_unconfirmed"
    receipt = claim.get("receipt") or {}
    rows = _failure_rows(receipt)
    codes = {row.get("http_status_code") for row in rows}
    types = {str(row.get("error_type") or row.get("exception_type") or "").lower() for row in rows}
    limitations = {code for row in rows for code in row.get("limitations", ())}
    if (claim.get("status") == "denied" or "permissionerror" in types
            or any(str(row.get("status", "")).lower() in {"deny", "denied", "policy_deny"} for row in rows)):
        return "permission_denied"
    if codes & {401, 403} or limitations & {"HTTP_401", "HTTP_403"}:
        return "provider_access_denied"
    if 429 in codes or "HTTP_429" in limitations or any(row.get("rate_limited") for row in rows):
        return "throttled"
    if "sqlitewritebusyerror" in types or any(row.get("sqlite_busy") for row in rows):
        return "db_busy"
    if (receipt.get("status") == "skipped_unreleased" or limitations & {
            "OFFICIAL_AGGREGATE_NOT_RELEASED", "OFFICIAL_FINAL_PENDING", "OFFICIAL_PAYLOAD_PREDATES_EXPECTED_DATE"}):
        return "not_yet_published"
    if limitations & {"ACQUISITION_DEADLINE_EXHAUSTED", "ACQUISITION_CALL_BUDGET_EXHAUSTED"}:
        if not any(row.get("external_call_count") for row in rows):
            return "not_dispatched"
    if (codes & {408, 500, 502, 503, 504}
            or limitations & {"HTTP_408", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504"}
            or any("timeout" in name or name == "connectionerror" for name in types)
            or any(code.startswith(("PROVIDER_TIMEOUT_", "PROVIDER_TRANSPORT_")) for code in limitations)
            or any("timed out" in str(row.get("error_message")).lower() for row in rows)):
        return "transport"
    if any(row.get("route_exhaustion") or row.get("source_exhausted") for row in rows) or 410 in codes or "HTTP_410" in limitations:
        return "route_exhausted"
    if claim.get("next_official_family"):
        return "next_official_family"
    if ("PAYLOAD_PARSE_FAILED" in limitations or types & {"valueerror", "typeerror", "validationerror", "keyerror", "jsondecodeerror"}
            or any(row.get("data_quality_status") == "error" and row.get("http_status_code") == 200 for row in rows)):
        return "parser_schema"
    return "no_progress" if _operation_error(claim) or receipt.get("status") != "success" else "acquired"


def _failure_rows(receipt):
    return [receipt, receipt.get("provider_failure") or {},
            *(item for item in receipt.get("failure_details") or () if isinstance(item, dict)),
            *(item for item in receipt.get("reports") or () if isinstance(item, dict)),
            *receipt.get("months", ())]


_TIMED_RETRY = {"dispatch_unconfirmed", "not_dispatched", "transport", "throttled",
                "db_busy", "not_yet_published", "next_official_family"}


def _operation_dependency(plan, key, day):
    return (plan.get("operation_dependencies") or {}).get(key + ":" + day)


def _retryable_claim(plan, key, day, claim):
    classification = _failure_class(claim)
    dependency = _operation_dependency(plan, key, day)
    previous = claim.get("dependency")
    forced_annual = (plan.get("annual_requests") or {}).get(day, {}).get(key.partition(":")[2], {}).get("force")
    return classification in _TIMED_RETRY or (
        classification not in {"permission_denied", "provider_access_denied"}
        and dependency is not None and (previous is not None or forced_annual is True) and dependency != previous)


def _claim_due(plan, key, day, claim):
    dependency = _operation_dependency(plan, key, day)
    if dependency is not None and dependency != claim.get("dependency") and _failure_class(claim) not in _TIMED_RETRY:
        return None
    return claim.get("retry_at")


def _retry_times(plan, state):
    times = []
    for key, action, days in _steps(plan):
        claims = _date_attempts(state.get("attempts", {}).get(key, {}))
        provider_due = state.get("operation_retry_at", {}).get(action)
        for day in days:
            claim = claims.get(day)
            if claim and _retryable_claim(plan, key, day, claim):
                due = [value for value in (_claim_due(plan, key, day, claim), provider_due) if value]
                if due:
                    times.append(max(due, key=datetime.fromisoformat))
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
        due = [day for day in days if day in claimed and _retryable_claim(plan, key, day, claimed[day])
               and (not (retry_at := _claim_due(plan, key, day, claimed[day]))
                    or datetime.fromisoformat(retry_at) <= now)]
        if due:
            return key, action, due
    return None


def _pending_terminal_query(db, *, basis=None, stock_id=None, scopes=None):
    successor = aliased(JobRun)
    action = func.json_extract(JobRun.result_json, "$.next_action")
    successor_identity = func.json_extract(JobRun.result_json, "$.observed_successor_identity")
    successor_requirement = func.json_extract(successor.request_json, "$.requirement_identity")
    query = db.query(JobRun)
    if db.get_bind().dialect.name == "postgresql":
        # The Price Map header walk spans all original bases. Parse the single
        # action once per eligible receipt, before looking up successor, retry
        # and retirement metadata. Never constrain the actual successor by
        # the predecessor's status, basis or scope.
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSON
        request = cast(JobRun.request_json, JSON)
        ids = select(JobRun.id, cast(JobRun.result_json, JSON)["next_action"].astext.label("action")).where(
            JobRun.job_type == JOB_TYPE, JobRun.status.in_(jobs.TERMINAL_STATUSES))
        if stock_id is not None:
            ids = ids.where(JobRun.target.startswith(stock_id + ":daily:"))
        if basis is not None:
            ids = ids.where(request["basis"].astext == str(basis))
        if scopes:
            ids = ids.where(func.coalesce(request["repair_scope"].astext, "daily").in_(scopes))
        eligible = ids.cte("eligible_repair_jobs").prefix_with("MATERIALIZED")
        action = eligible.c.action
        actionable = select(eligible.c.id, action).where(
            action.in_((CONTINUE, WAIT_RETRY, READBACK_FAILURE, WAIT_SUCCESSOR))
        ).cte("actionable_repair_jobs").prefix_with("MATERIALIZED")
        query = query.join(actionable, actionable.c.id == JobRun.id)
        action = actionable.c.action
        successor_requirement = cast(successor.request_json, JSON)["requirement_identity"].astext
    else:
        query = query.filter(JobRun.job_type == JOB_TYPE, JobRun.status.in_(jobs.TERMINAL_STATUSES))
        if scopes:
            query = query.filter(func.coalesce(func.json_extract(JobRun.request_json, "$.repair_scope"),
                                               "daily").in_(scopes))
        if basis is not None:
            query = query.filter(func.json_extract(JobRun.request_json, "$.basis") == str(basis))
        if stock_id is not None:
            query = query.filter(JobRun.target.startswith(stock_id + ":daily:"))
    successor_exists = select(successor.id).where(successor.job_type == JOB_TYPE,
        successor_requirement == successor_identity,
        func.json_extract(successor.result_json, "$.retirement").is_(None),
        func.coalesce(func.json_extract(successor.result_json, "$.resolution.status"), "") != "superseded",
    ).exists()
    return query.filter(
        or_(action.in_((CONTINUE, WAIT_RETRY, READBACK_FAILURE)),
            and_(action == WAIT_SUCCESSOR, successor_exists)),
        func.json_extract(JobRun.result_json, "$.retirement").is_(None),
    )


def _terminal_is_due(state, now):
    if state.get("next_action") in {CONTINUE, WAIT_SUCCESSOR}:
        return True
    retry_at = state.get("next_retry_at")
    if not retry_at:
        return state.get("next_action") == READBACK_FAILURE
    try:
        return datetime.fromisoformat(retry_at) <= now
    except (TypeError, ValueError, OverflowError):
        logger.warning("Historical repair has an invalid retry timestamp")
        return False


def read_pending_historical_repair_stocks(db, *, now, basis=None, repair_scope=None):
    """Read due JobRun obligations during the producer's existing header read.

    This looks up this job type's compact continuation fields, never market
    inputs. A ready header may finish an existing bootstrap but cannot create one.
    """
    action = func.json_extract(JobRun.result_json, "$.next_action")
    retry = func.json_extract(JobRun.result_json, "$.next_retry_at")
    scopes = (repair_scope,) if repair_scope is not None else MAP_REPAIR_SCOPES
    query = _pending_terminal_query(db, basis=basis, scopes=scopes).with_entities(JobRun.target, action, retry)
    rows = query.all()
    return {target.split(":", 1)[0] for target, next_action, retry_at in rows
            if _terminal_is_due({"next_action": next_action, "next_retry_at": retry_at}, now)}


def continue_existing_historical_input_repair(db, *, stock_id, now, repair_scope=None, basis=None, operation_budget=None):
    scopes = (repair_scope,) if repair_scope is not None else MAP_REPAIR_SCOPES
    rows = _pending_terminal_query(db, basis=basis, stock_id=stock_id, scopes=scopes)
    rows = rows.order_by(JobRun.updated_at, JobRun.id)
    disposition = {"submitted": False}
    for job in rows.all():
        if _terminal_is_due(_load(job.result_json), now):
            request = _load(job.request_json)
            disposition = _reconcile_terminal(db, job, request, now=now,
                operation_budget=operation_budget or settings.taiwan_mid_swing_history_external_calls)
            if disposition["submitted"]:
                break
    return disposition


def read_due_mid_swing_history_repairs(db, *, stock_ids, now, after_stock="", repair_scope=None, basis=None, limit=None):
    """Bounded existing JobRun obligations for this tick, including crash recovery.

    Rotation lives in the original research checkpoint; future retries yield.
    Every pending original basis is eligible for that owning tick.
    """
    if not stock_ids:
        return {"stock_ids": [], "obligations": {}, "examined": 0, "after_stock": after_stock}
    symbol = func.substr(JobRun.target, 1, func.instr(JobRun.target, ":") - 1)
    recorded_scope = func.json_extract(JobRun.request_json, "$.repair_scope")
    recorded_basis = func.json_extract(JobRun.request_json, "$.basis")
    scopes = (repair_scope,) if repair_scope else ("mid_swing", "screening_daily")
    due = _pending_terminal_query(db, basis=basis, scopes=scopes).filter(
        symbol.in_(stock_ids), or_(func.json_extract(JobRun.result_json, "$.next_action").in_((CONTINUE, WAIT_SUCCESSOR)),
            and_(func.json_extract(JobRun.result_json, "$.next_action") == READBACK_FAILURE,
                 func.json_extract(JobRun.result_json, "$.next_retry_at").is_(None)),
            func.julianday(func.json_extract(JobRun.result_json, "$.next_retry_at")) <= func.julianday(now.isoformat())),
    )
    ranked = due.with_entities(symbol.label("symbol"), JobRun.id.label("job_id"),
        recorded_basis.label("basis"), recorded_scope.label("scope"),
        func.row_number().over(partition_by=symbol, order_by=(JobRun.updated_at, JobRun.id)).label("rank"),
    ).subquery()
    rows = db.query(ranked).filter(ranked.c.rank == 1).order_by(
        case((ranked.c.symbol > after_stock, 0), else_=1), ranked.c.symbol).limit(limit).all()
    return {"stock_ids": [row.symbol for row in rows], "examined": len(rows),
            "obligations": {row.symbol: {"job_id": row.job_id, "basis": row.basis, "repair_scope": row.scope} for row in rows},
            "after_stock": rows[-1].symbol if rows else after_stock}


def read_mid_swing_repaired_handoffs(db, *, records, after_stock="", basis=None, repair_scope=None, limit):
    """Select recovered original obligations up to the consumer's available capacity."""
    obligations = {}
    for symbol, item in records.items():
        handoff = item.get("repair_handoff") or {}
        job_id = (item.get("repair") or {}).get("job_id") or handoff.get("job_id")
        if job_id:
            obligations[symbol] = (job_id, item, handoff)
    if not obligations or limit <= 0:
        return []

    # Keep the provider ledgers, full method intervals and per-date plans in SQLite.
    # Even a large saved checkpoint needs only these small handoff fields.
    def request(path):
        return func.json_extract(JobRun.request_json, "$." + path)

    def receipt(path):
        return func.json_extract(JobRun.result_json, "$." + path)

    symbol = func.substr(JobRun.target, 1, func.instr(JobRun.target, ":") - 1)
    scope, job_basis = request("repair_scope"), request("basis")
    identity, dependency = receipt("requirement_identity"), receipt("dependency_fingerprint")
    complete = (
        (identity != "") & (dependency != "") & (identity == request("requirement_identity"))
        & (receipt("basis") == job_basis) & (receipt("repair_scope") == scope)
        & (receipt("input_receipt.basis") == job_basis)
        & (receipt("input_receipt.requirement_identity") == identity)
        & (receipt("input_receipt.dependency_fingerprint") == dependency)
        & (receipt("remaining.requirement_identity") == identity)
        & (receipt("remaining.dependency_fingerprint") == dependency)
        & (json_integer(JobRun.result_json, "$.remaining.decision_usable") == 1) & (receipt("remaining.dates") == "{}")
        & (receipt("remaining.blocked") == "[]")
        & (request("stock_id") == symbol)
    )
    legacy = (identity.is_(None) & dependency.is_(None) & request("requirement_identity").is_(None)
              & receipt("receipt_version").is_(None))
    query = db.query(JobRun.id, symbol, job_basis, scope, identity, dependency).filter(
        JobRun.id.in_({value[0] for value in obligations.values()}), JobRun.job_type == JOB_TYPE, JobRun.status == "success",
        scope == repair_scope if repair_scope else scope.in_(("mid_swing", "screening_daily")),
        func.coalesce(request("stock_id"), symbol) == symbol, func.coalesce(receipt("stock_id"), symbol) == symbol,
        receipt("status") == "repaired", receipt("next_action") == "WAIT_ORIGINAL_PRICE_MAP_PRODUCER",
        func.coalesce(receipt("resolution.status"), "") != "superseded", complete | legacy,
    )
    if basis is not None:
        query = query.filter(job_basis == str(basis))

    verified, continuations = [], []
    for job_id, stock_id, day, selected_scope, demand, evidence in query.order_by(
            case((symbol > after_stock, 0), else_=1), symbol):
        reference = obligations.get(stock_id)
        if not reference or reference[0] != job_id:
            continue
        _, item, handoff = reference
        if demand and evidence:
            token = sha256(_dump([demand, evidence]).encode()).hexdigest()
            if handoff.get("receipt_token") == token and handoff.get("status") != "pending":
                continue
            verified.append({"job_id": job_id, "stock_id": stock_id, "job_basis": day,
                "repair_scope": selected_scope, "requirement_identity": demand,
                "dependency_fingerprint": evidence, "receipt_token": token})
            continue
        # A legacy receipt can wake pending work, but cannot attest current inputs.
        if item.get("research_attempts", 0) >= 2:
            continue
        if handoff.get("job_id") == job_id and handoff.get("status") not in {None, "pending"}:
            continue
        if (item.get("reason") == "MID_SWING_HISTORY_REPAIR_PENDING"
                or item.get("detail_pending") is True and not item.get("research_evaluated")
                    and item.get("reason") in {"UNFINISHED_BATCH", "RESEARCH_SAMPLE_ONLY", "TICK_TIME_BUDGET"}
                or handoff.get("job_id") == job_id and handoff.get("status") == "pending"):
            continuations.append({"job_id": job_id, "stock_id": stock_id})
    # With competing work, use the batch for verified inputs while allowing
    # the old cursor to make progress. A single available slot serves a verified handoff.
    take = limit - 1 if continuations and limit > 1 else limit
    selected = verified[:take]
    return selected + continuations[:limit - len(selected)]


def read_mid_swing_repaired_handoff(db, *, records, after_stock="", basis=None, repair_scope=None):
    items = read_mid_swing_repaired_handoffs(db, records=records, after_stock=after_stock,
        basis=basis, repair_scope=repair_scope, limit=1)
    return items[0] if items else None


def _operation_error(attempt):
    receipt = attempt.get("receipt") or {}
    return (attempt.get("status") in {"error", "denied"} or bool(receipt.get("error_type"))
        or str(receipt.get("status", "")).lower() in {"error", "failed", "deny", "denied", "policy_deny"}
        or any(str(row.get("status", "")).lower() in {"error", "failed"} for row in receipt.get("months", [])))


def _retain_failure(attempt, days):
    if _operation_error(attempt):
        failure = {"attempt": attempt["count"], "dates": list(days), "receipt": attempt["receipt"]}
        attempt.setdefault("first_failure", failure)
        attempt["last_failure"] = failure


def _retry_delay(classification, *, streak=1):
    if classification in {"db_busy", "not_dispatched"}:
        return timedelta(seconds=1)
    base = settings.scheduler_market_daily_repair_base_backoff_seconds
    cap = settings.scheduler_market_daily_repair_max_backoff_seconds
    return timedelta(seconds=min(cap, base * 2 ** min(max(streak - 1, 0), 16)))


def _error_receipt(exc):
    return {"status": "unresolved", "error_type": type(exc).__name__,
            "error_message": str(exc)[:320],
            "sqlite_busy": isinstance(exc, SqliteWriteBusyError) or is_sqlite_locked_error(exc)}


def _provider_due(receipt, *, now):
    candidates = []
    for row in _failure_rows(receipt):
        if row.get("retry_at_source") == "local_backoff":
            continue
        if isinstance(row.get("retry_at"), str):
            candidates.append(datetime.fromisoformat(row["retry_at"]))
        elif type(row.get("retry_at")) in (int, float):
            candidates.append(datetime.fromtimestamp(row["retry_at"], timezone.utc))
        if type(row.get("retry_after_seconds")) is int:
            candidates.append(now + timedelta(seconds=row["retry_after_seconds"]))
    return max(candidates, default=None)


def _record_attempt(state, plan, *, key, operation, days, attempt, receipt, now):
    attempt.update(status="attempted", receipt=receipt)
    _retain_failure(attempt, days)
    provider_due = _provider_due(receipt, now=now)
    for day in days:
        claim = attempt["date_attempts"][day]
        # A month response may contain multiple exact-date receipts. Never
        # apply another symbol/date's exhaustion or throttle to this claim.
        rows = [row for row in receipt.get("months", ())
                if not row.get("repair_dates") or day in row["repair_dates"]]
        evidence = {**receipt, "months": rows}
        if rows and all(row.get("status") == "success" for row in rows):
            evidence["status"] = "success"
        prior_family = (claim.get("receipt") or {}).get("family")
        next_family = bool(evidence.get("remaining_report_families") and evidence.get("family")
                           and evidence["family"] != prior_family)
        classification = _failure_class({"receipt": evidence, "next_official_family": next_family})
        streak = claim.get("retry_streak", 0) + 1 if claim.get("last_classification") == classification else 1
        claim.update(status=attempt["status"], receipt=evidence, classification=classification,
                     dependency=_operation_dependency(plan, key, day), retry_streak=streak)
        if classification == "permission_denied":
            state["owner_denied"] = True
        if classification in {"acquired", "next_official_family"}:
            previous = attempt.setdefault("successful_receipts", [])
            if evidence not in previous:
                previous.append(evidence)
        if classification in {"next_official_family", "dispatch_unconfirmed"}:
            claim["retry_at"] = now.isoformat()
        elif classification in _TIMED_RETRY:
            due = provider_due if provider_due and provider_due > now else now + _retry_delay(classification, streak=streak)
            # Honour Retry-After, even on non-429 HTTP responses, across
            # remaining dates in the same original acquisition operation.
            if classification == "throttled" or provider_due and classification == "transport":
                state.setdefault("operation_retry_at", {})[operation] = due.isoformat()
            claim["retry_at"] = due.isoformat()
        else:
            claim["retry_at"] = now.isoformat()
        if classification == "not_dispatched":
            claim["count"] -= 1
    if all(attempt["date_attempts"][day]["classification"] == "not_dispatched" for day in days):
        attempt["count"] -= 1
        state["dispatch"]["charged_operations"] -= 1
    attempt["retry_at"] = min(attempt["date_attempts"][day]["retry_at"] for day in days)


def _claim_attempt(state, *, key, days, now):
    attempts = state.setdefault("attempts", {})
    attempt = attempts.setdefault(key, {"count": 0})
    date_attempts = _date_attempts(attempt)
    for day in days:
        claim = date_attempts.setdefault(day, {"count": 0})
        claim.update(count=claim["count"] + 1, status="attempting",
                     retry_at=(now + _retry_delay("dispatch_unconfirmed")).isoformat(),
                     last_classification=_failure_class(claim), classification="dispatch_unconfirmed")
    attempt.update(count=attempt["count"] + 1, status="attempting", dates=sorted(date_attempts),
                   date_attempts=date_attempts, retry_at=now.isoformat())
    state["dispatch"]["charged_operations"] += 1
    state["dispatch"]["steps"] += 1
    return attempt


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
    workflow = ("active" if job.status in jobs.ACTIVE_STATUSES else "retired" if state.get("retirement")
        else "unknown" if not state else "repaired" if state.get("status") == "repaired"
        else "owner_denied" if state.get("owner_denied") else "due" if step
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
        **{key: state.get(key) or request.get(key) for key in (
            "receipt_version", "requirement_identity", "requirement", "input_receipt",
            "dependency_fingerprint", "research_mode", "knowledge_cutoff", "plan_generation", "resolution")},
        "readiness": state.get("input_receipt"), "remaining": state.get("remaining"),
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
        "date_outcomes": dict(Counter(_failure_class(claim) for attempt in attempts.values()
                                      for claim in _date_attempts(attempt).values())) if attempts_observed else None,
        "next_step": {"month": step[0].split(":", 1)[0], "operation": step[1], "date_count": len(step[2])} if step else None,
        "recent_operations": [{"key": key, "attempt_status": attempt.get("status"), "count": attempt.get("count"),
            "date_count": len(attempt.get("dates", [])), "retry_at": attempt.get("retry_at"),
            "receipt": attempt.get("receipt")} for key, attempt in ordered[:3]] if attempts_observed else None}


def _read_plan(db, request):
    basis = date.fromisoformat(request["basis"])
    options = {key: request[key] for key in ("repair_scope", "research_mode", "frozen_policy", "screening_history_sessions")
               if request.get(key) is not None and (key != "repair_scope" or request[key] != "daily")}
    if request.get("research_mode") == "point_in_time" and request.get("knowledge_cutoff"):
        options["knowledge_cutoff"] = datetime.fromisoformat(request["knowledge_cutoff"])
    observation = readiness.read_taiwan_historical_repair_input(
        db, stock_id=request["stock_id"], to_date=basis, **options)
    plan = readiness.plan_taiwan_historical_input_repair(observation, to_date=basis)
    # Bind retries to actionable evidence for the exact date. Another date's
    # repaired price or an unrelated event-cache revision cannot reopen it.
    by_date = {str(row["trade_date"]): row for row in observation.get("day_states", ())}
    quantity_gaps = set(observation.get("quantity_repair_dates") or ())
    dependencies = plan.setdefault("operation_dependencies", {})
    for day, actions in plan["dates"].items():
        if "daily_backfill" in actions and day in by_date:
            day_state = by_date[day]
            key = day[:7] + ":daily_backfill:" + day
            inputs = [observation.get("venue"), day_state.get("state"), day_state.get("blockers"),
                      day_state.get("expected_session"), day in quantity_gaps]
            if (observation.get("venue") == "TWSE" and day_state.get("state") == "TRADE_ACTIVITY_WITHOUT_PRICE"
                    and "ALTERNATE_OFFICIAL_PRICE_REQUIRED" in day_state.get("blockers", ())):
                from app.market.backfill import twse_alternate_disposition
                disposition = twse_alternate_disposition(db, request["stock_id"], date.fromisoformat(day))
                if disposition not in {"MONTH_ROW_AVAILABLE", "MONTH_REPORT_REQUIRED"}:
                    plan["blocked"].append({"trade_date": day, "reasons": [*day_state["blockers"], disposition]})
                    actions.remove("daily_backfill")
                    continue
                inputs.append(disposition)
            dependencies.setdefault(key, sha256(_dump(inputs).encode()).hexdigest())
    plan["dates"] = {day: actions for day, actions in plan["dates"].items() if actions}
    for day, operations in (plan.get("annual_requests") or {}).items():
        for action, details in operations.items():
            dependencies.setdefault(day[:7] + ":" + action + ":" + day, sha256(_dump(details).encode()).hexdigest())
    return observation, plan


def _readback_state(state, request, observation, plan, *, now, input_revision):
    required_identity = request.get("requirement_identity")
    fresh_identity = observation.get("requirement_identity")
    if required_identity and required_identity != fresh_identity:
        state.update(status="partial", observed_successor_identity=fresh_identity,
                     next_action=WAIT_SUCCESSOR, next_retry_at=None)
        return state
    initial_dates = request.get("dates") or {}
    record_backfill_plan(state, plan["dates"], initial_dates=initial_dates, details=plan.get("annual_requests"),
                         initial_details=request.get("annual_requests"))
    state.update(receipt_version=RECEIPT_VERSION, stock_id=request["stock_id"], basis=request["basis"],
        repair_scope=request.get("repair_scope", "daily"), gap_id=request.get("gap_id"),
        research_mode=(observation.get("requirement") or {}).get("mode", request.get("research_mode")),
        knowledge_cutoff=(observation.get("input_receipt") or {}).get("knowledge_cutoff"),
        requirement_identity=observation.get("requirement_identity"),
        requirement=observation.get("requirement"), input_receipt=observation.get("input_receipt"),
        dependency_fingerprint=observation.get("dependency_fingerprint"), observed_at=now.isoformat(),
        after=_summary(observation), remaining=plan, after_revision=input_revision,
        status="partial", next_retry_at=None)
    if plan["decision_usable"]:
        action = ("USE_CURRENT_CANONICAL_INPUTS" if request.get("repair_scope") == readiness.FIXED_MONTHLY_REPORT_SCOPE
                  else "WAIT_ORIGINAL_PRICE_MAP_PRODUCER")
        state.update(status="repaired", next_action=action)
    elif state.get("owner_denied"):
        state["next_action"] = "REVIEW_OWNER_PERMISSION_DENIED"
    elif _next_step(plan, state, now):
        state["next_action"] = CONTINUE
    else:
        retries = _retry_times(plan, state)
        state["next_action"] = WAIT_RETRY if retries else "REVIEW_CANONICAL_BLOCKERS"
        if retries:
            state["next_retry_at"] = min(retries, key=datetime.fromisoformat)
    return state


def _matching_jobs(db, request, target_prefix):
    scope = request.get("repair_scope", "daily")
    identity = request.get("requirement_identity")
    stored_identity = func.coalesce(func.json_extract(JobRun.request_json, "$.requirement_identity"),
                                    func.json_extract(JobRun.result_json, "$.requirement_identity"))
    identity_match = stored_identity == identity
    if (identity and request.get("research_mode") in (None, "current_basis")
            and not request.get("knowledge_cutoff") and request.get("frozen_policy") is None):
        # A pre-versioned obligation can adopt the reader's default contract
        # after a fresh read of its exact original basis and scope.
        identity_match = or_(identity_match, stored_identity.is_(None))
    query = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target.startswith(target_prefix),
        func.json_extract(JobRun.request_json, "$.basis") == request["basis"],
        func.coalesce(func.json_extract(JobRun.request_json, "$.repair_scope"), "daily") == scope,
        identity_match, func.json_extract(JobRun.result_json, "$.retirement").is_(None),
        func.coalesce(func.json_extract(JobRun.result_json, "$.resolution.status"), "") != "superseded")
    if identity is None:
        for key in ("research_mode", "knowledge_cutoff"):
            field = func.json_extract(JobRun.request_json, "$." + key)
            value = request.get(key)
            query = query.filter(field == value if value is not None else field.is_(None))
        policy = func.json_extract(JobRun.request_json, "$.frozen_policy")
        query = query.filter(policy.is_(None) if request.get("frozen_policy") is None else policy.is_not(None))
    return query


def _find_matching_job(query, request, statuses):
    for job in query.filter(JobRun.status.in_(statuses)).order_by(JobRun.id):
        if (request.get("requirement_identity") is not None
                or _load(job.request_json).get("frozen_policy") == request.get("frozen_policy")):
            return job
    return None


def _reconcile_terminal(db, job, request, *, now, operation_budget, observation=None, plan=None,
                        allow_submit=True, deadline=None, input_revision=None):
    job_id, old_result, old_request = job.id, job.result_json, job.request_json
    if observation is None:
        observation, plan = _read_plan(db, request)
    identity = observation.get("requirement_identity")
    state = _load(old_result)
    original_identity = request.get("requirement_identity") or state.get("requirement_identity")
    if original_identity and original_identity != identity:
        candidate = {**request, "requirement_identity": identity}
        successor = _matching_jobs(db, candidate, request["stock_id"] + ":daily:").filter(
            JobRun.id != job_id, func.json_extract(JobRun.request_json, "$.requirement_identity") == identity,
        ).order_by(JobRun.id).first() if identity else None
        action = WAIT_SUCCESSOR
        state["observed_successor_identity"] = identity
        if successor is not None:
            action = "SUPERSEDED_BY_MATCHING_REQUIREMENT"
            state["resolution"] = {"status": "superseded", "superseded_by": successor.id,
                "basis": request["basis"], "previous_requirement_identity": original_identity,
                "requirement_identity": identity, "dependency_fingerprint": observation.get("dependency_fingerprint"),
                "observed_at": now.isoformat()}
        if allow_submit:
            state.update(next_action=action, next_retry_at=None)
            _cas_terminal_result(db, job_id, old_request, old_result, state, now=now)
        return {"status": "superseded" if successor is not None else "requirement_changed",
                "submitted": False, "pending": successor is None, "job_id": job_id, "next_action": action}
    request = {**request, "dispatch_operation_budget": operation_budget}
    if identity is not None:
        request.update(requirement_identity=identity, requirement=observation.get("requirement"))
    action_ready = _next_step(plan, state, now) is not None
    if action_ready and (not allow_submit or deadline is not None and monotonic() >= deadline):
        return {"status": "budget_deferred", "submitted": False, "pending": True, "job_id": job_id}
    if not allow_submit:
        return {"status": "ready" if plan["decision_usable"] else "cooldown_or_exhausted",
                "submitted": False, "pending": bool(_retry_times(plan, state)), "job_id": job_id,
                "readiness": observation.get("input_receipt") or _summary(observation)}
    if action_ready:
        submitted = jobs.continue_job(db, job_id=job_id, task=run_taiwan_historical_input_repair_job,
                                      expected_result_json=old_result, expected_request_json=old_request, request=request)
        return {"status": "continued", "submitted": submitted, "pending": True, "job_id": job_id}

    # Resolve from this exact demand's canonical read, including when a
    # different Job populated the data. The earlier execution and receipts remain.
    _readback_state(state, request, observation, plan, now=now, input_revision=input_revision)
    if state["status"] != "repaired":
        state.pop("resolution", None)
    if state["status"] == "repaired" and not state.get("resolution"):
        state["resolution"] = {"status": "resolved", "basis": request["basis"],
            "requirement_identity": identity, "dependency_fingerprint": state["dependency_fingerprint"],
            "observed_at": now.isoformat()}
    if not _cas_terminal_result(db, job_id, old_request, old_result, state, now=now):
        return {"status": "changed", "submitted": False, "pending": True, "job_id": job_id}
    return {"status": "ready" if state["status"] == "repaired" else "cooldown_or_exhausted",
        "submitted": False, "pending": state["next_action"] == WAIT_RETRY, "job_id": job_id,
        "readiness": state["input_receipt"] or state["after"], "next_action": state["next_action"],
        "next_retry_at": state["next_retry_at"]}


def _cas_terminal_result(db, job_id, old_request, old_result, state, *, now):
    durable_fields = ("status", "next_action", "next_retry_at", "plan_hash", "requirement_identity",
                      "dependency_fingerprint", "resolution", "observed_successor_identity")
    previous = _load(old_result)
    if all(previous.get(key) == state.get(key) for key in durable_fields):
        return True
    db.rollback()
    changed = db.query(JobRun).filter(JobRun.id == job_id, JobRun.status.in_(jobs.TERMINAL_STATUSES),
        JobRun.result_json == old_result, JobRun.request_json == old_request).update({
            JobRun.result_json: _dump(state), JobRun.result_summary_json: jobs._to_result_summary_json(state),
            JobRun.updated_at: now,
        }, synchronize_session=False)
    db.commit()
    return bool(changed)


def _plan_versions(db, symbol):
    from app.market.price_map_snapshot_repository import read_price_map_external_revision
    from app.market.technical_parameters import get_technical_analysis_parameters
    return (read_input_revisions(db, [symbol]).get(symbol, 0), read_price_map_external_revision(),
            get_technical_analysis_parameters().revision)


def _read_committed_plan(publication, request):
    from app.jobs.postgres_readers import snapshot_session
    with snapshot_session(publication) as db:
        versions = _plan_versions(db, request["stock_id"])
        result = _read_plan(db, request)
        if versions == _plan_versions(db, request["stock_id"]):
            return request, versions, result
    return None


def _verified_plan(db, request):
    """Offload only committed reads, including after a repair commits its step."""
    from app.jobs.postgres_readers import completed_read
    scope = request.get("repair_scope")
    if scope == "price_map_daily" or (scope == "screening_daily" and request.get("frozen_policy")):
        checked = completed_read(db, _read_committed_plan, request)
        if (checked and checked[0] == request and checked[1] == _plan_versions(db, request["stock_id"])):
            return checked[2]
    return _read_plan(db, request)


def admit_taiwan_historical_input_repair(db, *, stock_id, basis, input_revision, now,
                                       repair_scope: Literal["daily", "mid_swing", "screening_daily", "fixed_postclose",
                                                             "price_map_daily", "fixed_monthly_report"] = "daily",
                                       allow_submit: bool = True, deadline: float | None = None,
                                       operation_budget: int = 1, research_mode=None, knowledge_cutoff=None,
                                       frozen_policy=None):
    """Reread the exact demand before opening the JobService admission transaction."""
    if repair_scope != "daily" and repair_scope not in readiness.RESEARCH_REPAIR_SCOPES:
        raise ValueError("Unsupported historical repair scope")
    if type(operation_budget) is not int or not 1 <= operation_budget <= MAX_MISSING_ONLY_FETCH_MONTHS:
        raise ValueError("historical dispatch operation budget exceeds supported bounds")
    request = {"stock_id": stock_id, "timeframe": "daily", "basis": str(basis),
               "input_revision": input_revision, "dispatch_operation_budget": operation_budget}
    if repair_scope != "daily":
        request["repair_scope"] = repair_scope
    if research_mode is not None:
        request["research_mode"] = research_mode
    if knowledge_cutoff is not None:
        request["knowledge_cutoff"] = knowledge_cutoff.isoformat() if isinstance(knowledge_cutoff, datetime) else knowledge_cutoff
    if frozen_policy is not None:
        request["frozen_policy"] = frozen_policy
    before, plan = _verified_plan(db, request)
    request.update(dates=plan["dates"], gap_id=sha256(_dump(plan["dates"]).encode()).hexdigest(),
                   requirement_identity=before.get("requirement_identity"), requirement=before.get("requirement"))
    if plan.get("annual_requests"):
        request["annual_requests"] = plan["annual_requests"]
    prefix = stock_id + ":daily:"
    matches = _matching_jobs(db, request, prefix)
    # Parse only the selected obligation outside the writer reservation. Active
    # ownership is checked again when creating a record.
    active = _find_matching_job(matches, request, jobs.ACTIVE_STATUSES)
    if active is not None:
        if plan["decision_usable"]:
            return {"status": "ready", "submitted": False, "pending": False, "job_id": active.id,
                    "readiness": before.get("input_receipt") or _summary(before),
                    "next_action": "USE_CURRENT_CANONICAL_INPUTS"}
        return {"status": "active", "submitted": False, "pending": True, "job_id": active.id}
    terminal = _find_matching_job(matches, request, jobs.TERMINAL_STATUSES)
    if terminal is not None and (plan["dates"] or not _load(terminal.result_json).get("resolution")):
        return _reconcile_terminal(db, terminal, _load(terminal.request_json), now=now, operation_budget=operation_budget,
            observation=before, plan=plan, allow_submit=allow_submit, deadline=deadline, input_revision=input_revision)
    if not plan["dates"]:
        return {"status": "ready" if plan["decision_usable"] else "not_repairable",
                "submitted": False, "pending": False, "readiness": before.get("input_receipt") or _summary(before),
                "blocked": plan["blocked"],
                "blocked_reason_counts": dict(Counter(reason for row in plan["blocked"] for reason in row["reasons"])),
                "next_action": "USE_CURRENT_CANONICAL_INPUTS" if plan["decision_usable"] else "REVIEW_CANONICAL_BLOCKERS"}
    if not allow_submit or deadline is not None and monotonic() >= deadline:
        return {"status": "budget_deferred", "submitted": False, "pending": True}
    options = {"max_wait_seconds": min(0.2, max(0.001, deadline - monotonic()))} if deadline is not None else {}
    identity = request["requirement_identity"] or sha256(_dump({
        key: request.get(key) for key in ("basis", "research_mode", "repair_scope", "knowledge_cutoff", "frozen_policy")
    }).encode()).hexdigest()
    target = prefix + identity
    try:
        with jobs.job_target_transaction(db, **options):
            existing = db.query(JobRun.id).filter(JobRun.job_type == JOB_TYPE, JobRun.target == target,
                func.json_extract(JobRun.result_json, "$.retirement").is_(None)).first()
            if existing is not None:
                return {"status": "existing", "submitted": False, "pending": True, "job_id": existing.id}
            job, created = jobs.enqueue_job(db, job_type=JOB_TYPE, target=target,
                request=request, task=run_taiwan_historical_input_repair_job, dedupe_active=True,
                message="Queued single-stock bounded historical input repair.")
            return {"status": "queued", "submitted": created, "pending": True, "job_id": job.id}
    except jobs.JobExecutionCapacityFull as exc:
        if not options or str(exc) != "JOB_TARGET_ADMISSION_BUSY":
            raise
        return {"status": "capacity_deferred", "submitted": False, "pending": True,
                "next_action": "WAIT_JOB_ADMISSION_CAPACITY"}


def prepare_taiwan_fixed_monthly_report_history(db, *, stock_id, basis, input_revision, now,
                                                operation_budget=1, allow_submit=True, deadline=None):
    """Admit the fixed owner's separate UI monthly report requirement."""
    scope = readiness.FIXED_MONTHLY_REPORT_SCOPE
    mode = "historical_reconstruction"
    active = _find_active_consumer_job(db, stock_id=stock_id, basis=basis, repair_scope=scope,
        research_mode=mode, knowledge_cutoff=None, frozen_policy=None)
    if active is not None:
        return {"status": "active", "submitted": False, "pending": True, "job_id": active.id,
                "next_action": "WAIT_EXISTING_HISTORY_JOB", "latest_job": summarize_historical_input_job(active, now=now)}
    return admit_taiwan_historical_input_repair(
        db, stock_id=stock_id, basis=basis, input_revision=input_revision, now=now,
        repair_scope=scope, research_mode=mode,
        operation_budget=operation_budget, allow_submit=allow_submit, deadline=deadline,
    )


def _find_active_consumer_job(db, *, stock_id, basis, repair_scope, research_mode, knowledge_cutoff, frozen_policy):
    from app.market.tw_instrument import resolve_taiwan_instrument
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.technical_read_contract import TechnicalResearchRequirement

    mode = research_mode or "current_basis"
    rows = db.query(JobRun).populate_existing().filter(JobRun.job_type == JOB_TYPE,
        JobRun.target.startswith(stock_id + ":daily:"), JobRun.status.in_(jobs.ACTIVE_STATUSES),
        func.json_extract(JobRun.request_json, "$.basis") == str(basis),
        func.json_extract(JobRun.request_json, "$.repair_scope") == repair_scope,
        func.coalesce(func.json_extract(JobRun.request_json, "$.research_mode"), "current_basis") == mode,
    ).order_by(JobRun.id)
    for job in rows:
        request = _load(job.request_json)
        if request.get("frozen_policy") != frozen_policy:
            continue
        if mode == "point_in_time" and (
                knowledge_cutoff is None or not request.get("knowledge_cutoff")
                or datetime.fromisoformat(request["knowledge_cutoff"]) != (
                    datetime.fromisoformat(knowledge_cutoff) if isinstance(knowledge_cutoff, str) else knowledge_cutoff)):
            continue
        identity = request.get("requirement_identity")
        if identity is None and mode == "current_basis" and frozen_policy is None:
            return job  # Legacy pending uses the original default reader on execution.
        try:
            demand = TechnicalResearchRequirement.model_validate(request.get("requirement"))
        except ValueError:
            continue
        if (demand.identity != identity or demand.parameter_revision != get_technical_analysis_parameters().revision
                or (demand.symbol, demand.basis, demand.consumer, demand.mode) != (stock_id, basis, repair_scope, mode)):
            continue
        instrument = resolve_taiwan_instrument(db, stock_id)
        if (demand.venue, demand.instrument_type) != (instrument.venue, instrument.instrument_type.value):
            continue
        if repair_scope == "screening_daily":
            from app.research.observation_screening import read_settings
            from app.research.screening_frozen_settings import parse_frozen_settings

            policy = parse_frozen_settings(frozen_policy) if frozen_policy is not None else read_settings(db)
            if demand.settings_revision != policy.revision:
                continue
        return job
    return None


def _resume_screening_job(db, job_id, *, stock_id, basis, input_revision, now, deadline, operation_budget,
                          research_mode, frozen_policy):
    """Spend this turn on the exact due JobRun selected by the rotation.

    Matching only the latest requirement hash misses both a pre-versioned
    request and an older policy on the same day. Their data may help today's
    projection, but only the original demand can close an old receipt.
    """
    job = db.get(JobRun, job_id, populate_existing=True)
    if (job is None or job.job_type != JOB_TYPE or job.status not in jobs.TERMINAL_STATUSES
            or not job.target.startswith(stock_id + ":daily:")):
        return None
    request, state = _load(job.request_json), _load(job.result_json)
    if (request.get("stock_id") != stock_id or request.get("basis") != str(basis)
            or request.get("repair_scope") != "screening_daily" or request.get("timeframe") != "daily"
            or state.get("retirement") or state.get("resolution") or state.get("owner_denied")
            or state.get("next_action") not in (CONTINUE, WAIT_RETRY, READBACK_FAILURE, WAIT_SUCCESSOR)
            or not _terminal_is_due(state, now)):
        return None
    if not any(request.get(k) for k in ("requirement_identity", "research_mode", "knowledge_cutoff", "frozen_policy")):
        # Older jobs recorded the actual calendar window in the read receipt,
        # before their requests carried a typed research contract. Reconstruct
        # against the owning checkpoint, never claim a historical PIT read.
        window = (state.get("after") or {}).get("history_requirement") or (
            state.get("before") or {}).get("history_requirement")
        if (not window or window.get("to_date") != str(basis)
                or window.get("required_weekly_bars") != 0 or not frozen_policy
                or research_mode not in {"current_basis", "historical_reconstruction"}):
            return None
        request.update(research_mode=research_mode, frozen_policy=frozen_policy,
                       screening_history_sessions=window["required_daily_bars"])
    return _reconcile_terminal(db, job, request, now=now, operation_budget=operation_budget,
                               deadline=deadline, input_revision=input_revision)


def prepare_taiwan_mid_swing_history(db, *, stock_id, basis, input_revision, now, budget, persist, repair_scope="mid_swing",
                                    research_mode=None, knowledge_cutoff=None, frozen_policy=None, due_job_id=None):
    """Reserve a bounded existing JobRun batch from the shared tick budget.

    The worker owns IO and attempt receipts. Fixed research continues its own
    remaining dates through JobService. Other producers retain tick admission.
    """
    if budget["deadline"] is not None and monotonic() >= budget["deadline"]:
        return {"status": "budget_deferred", "submitted": False, "pending": True,
                "canonical_read_observed": False}
    active = _find_active_consumer_job(db, stock_id=stock_id, basis=basis, repair_scope=repair_scope,
        research_mode=research_mode, knowledge_cutoff=knowledge_cutoff, frozen_policy=frozen_policy)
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
    result = None
    if allowed and due_job_id is not None and repair_scope == "screening_daily":
        result = _resume_screening_job(db, due_job_id, stock_id=stock_id, basis=basis,
            input_revision=input_revision, now=now, deadline=budget["deadline"], operation_budget=reserved,
            research_mode=research_mode, frozen_policy=frozen_policy)
    if result is None:
        result = admit_taiwan_historical_input_repair(db, stock_id=stock_id, basis=basis,
            input_revision=input_revision, now=now, repair_scope=repair_scope,
            allow_submit=allowed, deadline=budget["deadline"], operation_budget=reserved or 1,
            research_mode=research_mode, knowledge_cutoff=knowledge_cutoff, frozen_policy=frozen_policy)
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
            "remaining_months", "remaining_dates", "blocked", "next_action", "limitations",
            "retry_at", "retry_after_seconds", "external_call_count", "sqlite_busy")
    rows = [daily for month in receipt.get("months", []) for daily in month.get("daily_receipts", [month])]
    return {**{key: receipt[key] for key in keys if key in receipt}, "months": [
        {key: row.get(key) for key in ("month", "status", "raw_result_id", "http_status_code",
                                      "error_message", "inserted_count", "parsed_count")}
        | {key: row[key] for key in ("fetch_log_id", "requested_dates", "repair_dates", "out_of_scope_count", "preserved_count", "actual_missing_dates",
                "remaining_dates", "blocked", "canonical_qualified", "next_action", "error_type",
                "raw_result_ids", "external_call_count", "source_exhausted", "route_exhaustion", "resource_attempts",
                "resource_id", "data_quality_status", "sqlite_busy", "retry_at", "retry_at_source",
                "retry_after_seconds", "limitations") if key in row}
        for row in rows]}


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
                    and claim.get("count", 0) > 0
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
    scope = request.get("repair_scope", "daily")
    started = monotonic()
    deadline = started + (settings.taiwan_history_completion_time_budget_seconds if reserved > 2 else 30)
    observation, plan = _verified_plan(db, request)
    before = observation
    legacy_tpex_range = (scope == "daily" and before.get("venue") == "TPEX"
                         and request.get("research_mode") != "point_in_time")
    identity = before.get("requirement_identity")
    if request.get("requirement_identity") and request["requirement_identity"] != identity:
        return _readback_state(state, request, observation, plan, now=clock(), input_revision=None)
    if identity and request.get("requirement_identity") is None:
        request.update(requirement_identity=identity, requirement=before.get("requirement"))
        job.request_json = _dump(request)
    state.pop("resolution", None)
    initial_revision = read_input_revisions(db, [symbol]).get(symbol, 0)
    state.update(before=_summary(before), before_revision=initial_revision)
    dispatch = {"reserved_operations": reserved, "charged_operations": 0, "steps": 0,
                "reused_acquisitions": 0, "inserted_rows": 0, "canonical_reads": 1}
    state["dispatch"] = dispatch

    def yield_to_waiting_job():
        if dispatch["steps"] and jobs.history_capacity_requested():
            dispatch["yielded_to_queue"] = True
        return dispatch.get("yielded_to_queue", False)

    for _ in range(reserved * 2):
        _readback_state(state, request, observation, plan, now=clock(), input_revision=initial_revision)
        if state["next_action"] == WAIT_SUCCESSOR:
            break
        step = _next_step(plan, state, clock())
        if not step or dispatch["charged_operations"] >= reserved or deadline - monotonic() <= 1 or _stop_requested() or yield_to_waiting_job():
            break
        key, operation, days = step
        if operation == "daily_backfill" and (scope in readiness.RESEARCH_REPAIR_SCOPES or legacy_tpex_range):
            prior_steps = dispatch["steps"]
            _execute_price_range(db, job, state, plan, basis=basis, symbol=symbol, repair_scope=scope,
                                 deadline=deadline, clock=clock, yield_to_waiting_job=yield_to_waiting_job)
            observation, plan = _verified_plan(db, request)
            dispatch["canonical_reads"] += 1
            if dispatch["steps"] == prior_steps or state.get("owner_denied"):
                break
            continue
        if operation == "daily_backfill" and before.get("venue") == "TPEX":
            days = days[:1]
        previous_attempt = deepcopy(state["attempts"].get(key))
        attempt = _claim_attempt(state, key=key, days=days, now=clock())
        job.result_json = _dump(state)
        db.commit()
        remaining_seconds = deadline - monotonic()
        if remaining_seconds <= 1:
            _restore_undispatched(state, key, previous_attempt)
            job.result_json = _dump(state)
            db.commit()
            break
        try:
            receipt = readiness.execute_taiwan_historical_input_step(db, stock_id=symbol, basis=basis,
                operation=operation, days=days, timeout_seconds=min(8, remaining_seconds), repair_scope=scope,
                planned_dates=plan["dates"],
                **({"annual_requests": plan["annual_requests"]} if plan.get("annual_requests") else {}))
            if receipt.get("acquisition_reused") is True and receipt.get("request_count") == 0:
                dispatch["charged_operations"] -= 1
                dispatch["reused_acquisitions"] += 1
            dispatch["inserted_rows"] += sum(int(row.get("inserted_count") or 0) for row in receipt.get("months", []))
        except Exception as exc:
            db.rollback()
            receipt = _error_receipt(exc)
            logger.exception("Single-stock history repair failed stock=%s month=%s", symbol, key)
        _record_attempt(state, plan, key=key, operation=operation, days=days, attempt=attempt,
                        receipt=_receipt(receipt), now=clock())
        # Save the provider outcome before the next potentially failing readback.
        job.result_json = _dump(state)
        db.commit()
        observation, plan = _verified_plan(db, request)
        dispatch["canonical_reads"] += 1
    remaining = plan
    before_count, after_count = before.get("available_bar_count"), observation.get("available_bar_count")
    dispatch.update(elapsed_seconds=round(monotonic() - started, 6),
                    deadline_reached=monotonic() >= deadline,
                    stop_requested=_stop_requested(),
                    available_bar_delta=after_count - before_count if type(before_count) is int and type(after_count) is int else None,
                    unsupported_operation_dates=len(remaining.get("unsupported_operations", [])))
    # Execution progress stays separate from canonical input qualification.
    state.update(attempted_count=dispatch["steps"], inserted_count=dispatch["inserted_rows"],
                 skipped_count=dispatch["reused_acquisitions"])
    _readback_state(state, request, observation, remaining, now=clock(),
                    input_revision=read_input_revisions(db, [symbol]).get(symbol, 0))
    # A restored pre-IO claim is a slice yield. The next slice has a fresh
    # deadline and JobService can rearm it as soon as capacity opens.
    if (state["next_action"] == CONTINUE and not dispatch["steps"]
            and not dispatch.get("not_dispatched") and not _stop_requested()):
        state.update(next_action=WAIT_RETRY, next_retry_at=(clock() + _retry_delay("not_dispatched")).isoformat())
    return state


def _restore_undispatched(state, key, previous_attempt):
    if previous_attempt is None:
        state["attempts"].pop(key)
    else:
        state["attempts"][key] = previous_attempt
    dispatch = state["dispatch"]
    dispatch["charged_operations"] -= 1
    dispatch["steps"] -= 1
    dispatch["not_dispatched"] = {"status": "budget_deferred", "step_key": key,
                                  "reason": "CLAIM_PERSISTENCE_EXHAUSTED_BUDGET"}


def _retain_range_readback(state, plan, selected, receipt, *, now):
    rows = receipt.get("months", ())
    for row in rows:
        if row.get("status") not in {"skipped_existing", "blocked"} or row.get("repair_dates"):
            continue
        key = row["month"] + ":daily_backfill"
        days = sorted(set(row.get("requested_dates", ())) & set(selected.get(key, ())))
        if not days:
            continue
        attempt = state["attempts"].setdefault(key, {"count": 0, "status": "readback_only"})
        claims = _date_attempts(attempt)
        for day in days:
            claim = claims.setdefault(day, {"count": 0, "status": "readback_only"})
            claim.update(classification="canonical_range_no_action", retry_at=now.isoformat(),
                         dependency=_operation_dependency(plan, key, day),
                         canonical_skip={"status": row["status"], "canonical_qualified": row.get("canonical_qualified"),
                                         "blocked": [item for item in row.get("blocked", ()) if item["trade_date"] == day]})
        attempt.update(date_attempts=claims, dates=sorted(claims))


def _execute_price_range(db, job, state, plan, *, basis, symbol, repair_scope, deadline, clock, yield_to_waiting_job):
    """Bridge the original attempt ledger to the range owner's acquisition boundaries."""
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
        if key in selected:
            break  # Keep a month's fresh dates ahead of retries for that month.
        if repair_scope in {"daily", readiness.FIXED_MONTHLY_REPORT_SCOPE} and selected:
            batch = days + [day for dates in selected.values() for day in dates]
            if (date.fromisoformat(max(batch)) - date.fromisoformat(min(batch))).days > 5000:
                break  # Keep the original writer's per-request span; the next batch can use the older dates.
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
                or deadline - monotonic() <= 1
                or any(day not in selected.get(key, ()) for day in days)):
            return False
        provider_due = state.get("operation_retry_at", {}).get("daily_backfill")
        if provider_due and datetime.fromisoformat(provider_due) > clock():
            return False
        previous = deepcopy(state["attempts"].get(key))
        attempt = _claim_attempt(state, key=key, days=days, now=clock())
        job.result_json = _dump(state)
        db.commit()  # Claim before the monthly provider IO, including on cold restart.
        if deadline - monotonic() <= 1:
            _restore_undispatched(state, key, previous)
            job.result_json = _dump(state)
            db.commit()
            return False
        claims[key] = attempt
        return min(8, deadline - monotonic())

    def record(row):
        key = row["month"] + ":daily_backfill"
        attempt = claims[key]
        days = row.get("repair_dates") or selected[key]
        _record_attempt(state, plan, key=key, operation="daily_backfill", days=days, attempt=attempt,
                        receipt=_receipt({"status": row["status"], "months": [row]}), now=clock())
        if row.get("external_call_count") == 0 and not all(
                attempt["date_attempts"][day]["classification"] == "not_dispatched" for day in days):
            dispatch["reused_acquisitions"] += 1
        dispatch["inserted_rows"] += int(row.get("inserted_count") or 0)
        job.result_json = _dump(state)
        db.commit()  # Keep Raw receipt even when the following canonical read fails.

    def checkpoint(evidence):
        state["range_checkpoint"] = evidence
        job.result_json = _dump(state)
        db.commit()

    days = [day for values in selected.values() for day in values]
    try:
        receipt = readiness.execute_taiwan_historical_price_range(db, stock_id=symbol, basis=basis,
            repair_scope=repair_scope,
            days=days, max_fetch_months=budget, before_month=admit, after_month=record,
            checkpoint=checkpoint, timeout_seconds=min(8, max(0.001, deadline - monotonic())), planned_dates=plan["dates"])
    except Exception as exc:
        db.rollback()
        receipt = _error_receipt(exc)
        for key, attempt in claims.items():
            claimed = [day for day, claim in attempt["date_attempts"].items() if claim["status"] == "attempting"]
            if claimed:
                _record_attempt(state, plan, key=key, operation="daily_backfill", days=claimed, attempt=attempt,
                                receipt=_receipt(receipt), now=clock())
        if not claims:
            raise
        logger.exception("Historical price range failed stock=%s", symbol)
    state["range_receipt"] = _receipt(receipt)
    _retain_range_readback(state, plan, selected, receipt, now=clock())
    if receipt.get("status") == "skipped_unreleased":
        now = clock()
        due = _provider_due(receipt, now=now)
        if due is None or due <= now:
            due = now + _retry_delay("not_yet_published")
        state.setdefault("operation_retry_at", {})["daily_backfill"] = due.isoformat()
    job.result_json = _dump(state)
    db.commit()


def run_taiwan_historical_input_repair_job(job_id: int) -> None:
    def worker(db, progress):
        try:
            state = repair_taiwan_historical_input_job_step(db, job_id)
        except jobs.JobExecutionError:
            raise
        except Exception as exc:
            db.rollback()
            state = _load(jobs.get_job(db, job_id).result_json)
            receipt = _error_receipt(exc)
            classification = _failure_class({"receipt": receipt})
            now = datetime.now(timezone.utc)
            state.update(status="partial", next_action=READBACK_FAILURE, readback_error=receipt,
                         next_retry_at=(now + _retry_delay(classification)).isoformat() if classification in _TIMED_RETRY else None)
            if classification == "permission_denied":
                state.update(owner_denied=True, next_action="REVIEW_OWNER_PERMISSION_DENIED")
            logger.exception("Historical input canonical reread failed job=%s", job_id)
        token = current_job_stop.get()
        action = state.get("next_action")
        should_pause = ("remaining" in state and action in {CONTINUE, WAIT_RETRY}
                        or action == READBACK_FAILURE and state.get("next_retry_at"))
        if token is not None and should_pause:
            db.rollback()
            job = jobs.get_job(db, job_id)
            job.result_json = _dump(state)
            db.commit()
            raise JobPaused({"safe_point": "not_started"},
                            reason="restart_paused" if _stop_requested() else "work_slice")
        return state

    jobs.run_tracked_job(job_id, worker, expected_job_type=JOB_TYPE)
    with jobs.SessionLocal() as db:
        job = jobs.get_job(db, job_id)
        scope = _load(job.request_json).get("repair_scope")
        if job.job_type != JOB_TYPE or scope not in {"fixed_postclose", readiness.FIXED_MONTHLY_REPORT_SCOPE}:
            return
        if scope == readiness.FIXED_MONTHLY_REPORT_SCOPE and job.status not in jobs.TERMINAL_STATUSES:
            return
        from app.db.models import FixedResearchResult
        from sqlalchemy import inspect
        if inspect(db.get_bind()).has_table(FixedResearchResult.__tablename__):
            if scope == readiness.FIXED_MONTHLY_REPORT_SCOPE:
                from app.jobs.tw_fixed_research import wake_after_monthly_history
                wake_after_monthly_history(db, job_id)
            else:
                from app.jobs.tw_fixed_research import wake_after_history
                wake_after_history(db, job_id)


def selected_map_repair(db, *, stock_id, timeframe, submit=False, job_id=None):
    """The existing daily-input owner also supplies completed period windows."""
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_universe
    from app.market.taiwan_rules import expected_daily_research_date
    scope = {"today": "price_map_daily", "daily": "price_map_daily",
             "weekly": "mid_swing", "monthly": "fixed_postclose"}[timeframe]
    now = datetime.now(timezone.utc)
    basis = expected_daily_research_date(now=now)
    output = {"stock_id": stock_id, "timeframe": timeframe, "basis": str(basis), "repair_scope": scope}
    if submit:
        if not any(s.stock_id == stock_id for s in read_price_map_universe(db, stock_ids=(stock_id,))):
            raise ValueError("Outside active Taiwan stock universe")
        result = admit_taiwan_historical_input_repair(db, stock_id=stock_id, basis=basis,
            input_revision=read_input_revisions(db, [stock_id]).get(stock_id, 0), now=now,
            repair_scope=scope, operation_budget=settings.taiwan_mid_swing_history_external_calls)
        output.update({key: result.get(key) for key in ("status", "submitted", "next_action", "blocked_reason_counts")})
        job_id = result.get("job_id")
        if not job_id:
            return output
    query = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target.startswith(stock_id + ":daily:"),
        func.json_extract(JobRun.request_json, "$.repair_scope") == scope)
    if job_id is not None:
        query = query.filter(JobRun.id == job_id)
    else:
        query = query.filter(func.json_extract(JobRun.request_json, "$.basis") == str(basis),
            func.json_extract(JobRun.request_json, "$.knowledge_cutoff").is_(None),
            func.json_extract(JobRun.result_json, "$.retirement").is_(None))
    job = query.order_by(JobRun.id.desc()).first()
    if job is None:
        if job_id is not None:
            raise ValueError("No matching repair")
        return {**output, "status": "unobserved"}
    receipt = summarize_historical_input_job(job, now=now)
    return {**output, **{key: receipt.get(key) for key in ("job_id", "job_basis", "job_status", "job_updated_at",
        "repair_status", "continuation_status", "remaining_date_count", "blocked_count", "blocked_reason_counts",
        "next_retry_at", "next_action")}}
