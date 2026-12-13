"""Admit fixed session obligations to JobService and reconcile their canonical evidence."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from time import monotonic

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import defer

from app.db.query_expressions import json_integer, utf8_length
from app.db.models import FixedResearchResult as Result, FixedResearchSession as Day, JobRun
from app.config import settings
from app.jobs import service as jobs
from app.market.trading_calendar import TAIWAN_TZ, latest_completed_taiwan_session_date
from app.market.trading_calendar import has_taiwan_calendar_year, is_taiwan_trading_day
from app.market.tw_bar_service import taiwan_bar_read_scope
from app.research import fixed_postclose, fixed_roster, observation_screening
from app.research.screening_contract import FIXED_SELECTION_LIMITS
from app.research.screening_frozen_settings import parse_frozen_settings
from app.research.trade_proposal import canonical_json, content_hash

logger = logging.getLogger(__name__)
QUARTER_PROJECTION_VERSION = 2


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
REPAIR_CONTRACT = "tw.fixed_postclose.completion.v3"
OPEN_STATUSES = ("PENDING", "DATA_BLOCKED", "WAIT_ANALYSIS")
FINISHED_STATUSES = ("OBSERVED", "NO_SETUP", "SETUP")


def _prepare(*, factory, stock_id, basis, now, current_basis, frozen_policy=None):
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
            research_mode="current_basis" if basis == current_basis else "historical_reconstruction",
            frozen_policy=frozen_policy.model_dump(mode="json") if frozen_policy is not None else None,
            persist=lambda: None)
    production = _produce_maps(factory, stock_id, ("daily", "weekly", "monthly")) if basis == current_basis else None
    return {"history": {key: repair.get(key) for key in ("status", "job_id", "submitted", "reason_codes",
        "reserved_operations", "next_action", "next_retry_at", "latest_job", "readiness", "blocked_reason_counts")}, "price_map": production}


def _produce_maps(factory, stock_id, frames):
    from app.jobs.cooperative import current_job_stop
    from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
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
        if not (production.get("published") or production.get("equivalent_revisions")) or not set(pending) < set(frames):
            break
        frames = pending
    return {**production, "passes": passes}


def _flow_map_claims(db, key, now, frames=("daily", "weekly", "monthly")):
    from app.market.price_map_snapshot_repository import (read_input_revisions, read_price_map_external_revision,
        read_price_map_snapshots, snapshot_storage_available)
    from app.market.price_map_snapshot_transaction import snapshot_claim_skip_reason
    from app.market.taiwan_rules import expected_daily_research_date
    from app.market.technical_parameters import get_technical_analysis_parameters
    if not snapshot_storage_available(db):
        return {}
    basis, symbol = key
    generation = read_input_revisions(db, [symbol]).get(symbol, 0)
    parameters = get_technical_analysis_parameters()
    external = read_price_map_external_revision()
    producer_basis = expected_daily_research_date(now=now)
    claims = {}
    for timeframe in frames:
        header = read_price_map_snapshots(db, [symbol], timeframe, include_payload=False).get(symbol)
        skip = snapshot_claim_skip_reason(header, input_revision=generation, parameter_revision=parameters.revision,
            corporate_revision=external, basis_date=basis, now=now)
        if skip != "current_published":  # Current empty and partial publications stay authoritative.
            claims[timeframe] = skip if producer_basis == basis else "basis_not_released"
    return claims


def _plan_bindings(db, key, refs):
    from app.research.journal_projection import projection
    bindings = {}
    for ref in refs:
        if not ref.get("plan_ready") or ref.get("plan_status") != "AWAITING_ANALYSIS":
            continue
        identity = ref["creation_id"]
        digest = ref.get("evidence_hash")
        if not digest:  # Legacy fixed reports retained the exact immutable revision.
            p = projection.c
            digest = db.scalar(select(func.json_extract(p.summary_json, "$.evidence_hash")).where(
                p.creation_id == identity, p.revision_id == ref["revision_id"], p.market == "TW",
                p.symbol == key[1], func.json_extract(p.summary_json, "$.as_of_trade_date") == str(key[0])))
        if not digest:
            raise ValueError("FIXED_OBSERVATION_ATTACHMENT_UNVERIFIED")
        bindings[identity] = digest
    return bindings


def attach_plan_successors(db, *, key, parent, evidence_hash, refs, settled_job=None):
    """Extend plan scope only to plan-ready children; expedite actual sibling receipts separately."""
    from app.research.journal_projection import projection
    from app.research.trade_journal import _compact_head_field
    from app.research.trade_journal_http_service import JournalHttpError
    p = projection.c
    requested = {(r["creation_id"], r["revision_id"]) for r in refs if r["creation_id"] != parent}
    if not requested:
        return {}
    current = db.scalar(select(func.json_extract(Result.summary_json, "$.fixed_plan_bindings")).where(
        Result.basis == key[0], Result.stock_id == key[1], Result.status == "WAIT_ANALYSIS"))
    bindings = json.loads(current or "{}")
    if bindings.get(parent) != evidence_hash:
        return {}
    scope = (p.market == "TW", p.symbol == key[1],
        _compact_head_field(p, "$.contract_version") == "research.observation.v1",
        _compact_head_field(p, "$.deleted_at").is_(None),
        func.json_extract(p.summary_json, "$.as_of_trade_date") == str(key[0]))
    evidence = func.json_extract(p.summary_json, "$.evidence_hash")
    rows = db.execute(select(p.creation_id, p.revision_id, evidence, json_integer(p.summary_json, "$.screening.plan_ready"))
        .where(*scope, p.revision_id.in_([rev for _, rev in requested])))
    verified = {(identity, rev):(digest, ready) for identity, rev, digest, ready in rows
                if (identity, rev) in requested and digest and ready in (0, 1)}
    if settled_job is not None:
        from app.jobs import tw_program_nomination as program
        job = db.get(JobRun, settled_job)
        request = json.loads(job.request_json or "{}") if job else {}
        result = json.loads(job.result_json or "{}") if job else {}
        admitted = result.get("analysis_jobs") or []
        mismatch = JournalHttpError(422, "FIXED_SUCCESSOR_JOB_BINDING_UNVERIFIED",
            "The fixed parent receipt and its immutable child observation do not match.")
        if (not job or job.job_type != program.JOB_TYPE or job.target != parent or job.status != "success"
                or request.get("creation_id") != parent or request.get("evidence_hash") != evidence_hash
                or result.get("status") != "superseded" or result.get("successor_refs") != refs
                or verified.keys() != requested):
            raise mismatch
        if db.scalar(select(evidence).where(*scope, p.creation_id == parent,
                p.revision_id == request.get("revision_id"))) != evidence_hash:
            raise mismatch
        paused = []
        for i, ref in enumerate(refs):
            pair = ref["creation_id"], ref["revision_id"]
            if pair not in verified or verified[pair][1]:
                continue
            digest = verified[pair][0]
            sibling = db.get(JobRun, admitted[i]) if i < len(admitted) else None
            binding = json.loads(sibling.request_json or "{}") if sibling else {}
            if (not sibling or sibling.job_type != program.JOB_TYPE or sibling.target != pair[0]
                    or binding.get("creation_id") != pair[0] or binding.get("evidence_hash") != digest):
                raise mismatch
            if binding.get("revision_id") != pair[1]:
                # An intervening folder move can retain the exact frozen evidence.
                prior_hash = db.scalar(select(evidence).where(*scope, p.creation_id == pair[0],
                    p.revision_id == binding.get("revision_id")))
                if prior_hash != digest:
                    raise mismatch
            if sibling.status == "paused":
                paused.append((sibling.id, pair[0], digest))
        # Only move the recorded Jobs in the existing lane. Each worker still
        # validates the live Journal head and must publish its own watching result.
        for identity in paused:
            jobs.prioritize_attached_analysis(*identity)
    children = {identity: digest for (identity, _), (digest, ready) in verified.items() if ready}
    if not children or all(bindings.get(k) == v for k, v in children.items()):
        return children
    members = func.json_each(Result.summary_json, "$.fixed_plan_bindings").table_valued("key", "value")
    parent_bound = select(1).select_from(members).where(members.c.key == parent, members.c.value == evidence_hash).exists()
    db.rollback()
    stored = db.execute(update(Result).where(Result.basis == key[0], Result.stock_id == key[1],
        Result.status == "WAIT_ANALYSIS", parent_bound).values(summary_json=func.json_patch(Result.summary_json,
            canonical_json({"fixed_plan_bindings": children})))).rowcount
    db.commit()
    return children if stored else {}


def _handoff_analysis(factory, key):
    """Commit scope before admission, then attach job receipts under the original report CAS."""
    from app.jobs import tw_program_nomination as program
    from app.research.trade_journal_http_service import JournalHttpError
    reconciled = set()
    with factory() as db:
        row = db.execute(select(Result.summary_json, func.json_extract(Result.result_json, "$.observations")).where(
            Result.basis == key[0], Result.stock_id == key[1], Result.status == "WAIT_ANALYSIS")).one_or_none()
        if row is None:
            return reconciled
        raw_summary, raw_refs = row
        summary = json.loads(raw_summary or "{}")
        refs = json.loads(raw_refs or "[]")
        if "fixed_plan_bindings" not in summary:
            summary["fixed_plan_bindings"] = _plan_bindings(db, key, refs)
            new_summary = canonical_json(summary)
            db.rollback()
            stored = db.execute(update(Result).where(Result.basis == key[0], Result.stock_id == key[1],
                Result.status == "WAIT_ANALYSIS", Result.summary_json == raw_summary).values(summary_json=new_summary)).rowcount
            db.commit()
            if not stored:
                return reconciled
    changed = False
    # Reconcile children even when a general worker finished before the fixed result
    # was attached. The original program receipt owns the parent -> child relation.
    todo = [(ref, ref["creation_id"], summary["fixed_plan_bindings"].get(ref["creation_id"])) for ref in refs]
    visited = set()
    while todo:
        ref, identity, digest = todo.pop()
        if not digest or identity in visited:
            continue
        visited.add(identity)
        direct = identity == ref["creation_id"]
        with factory() as db:
            prior = program.analysis_outcome(db, identity)
            if (prior and prior["job_status"] == "paused"
                    and prior.get("observation_source") == {"creation_id": identity, "evidence_hash": digest}):
                jobs.prioritize_attached_analysis(prior["id"], identity, digest)
            if (prior and prior["job_status"] == "success" and prior["status"] == "superseded"
                    and prior.get("observation_source") == {"creation_id": identity, "evidence_hash": digest}):
                try:
                    children = attach_plan_successors(db, key=key, parent=identity, evidence_hash=digest,
                        refs=prior.get("successor_refs") or (), settled_job=prior["id"])
                    recovered = program.recover_superseded_analysis(db, identity, prior["id"]) if children else None
                except JournalHttpError as exc:
                    ref["analysis_admission_error"] = exc.code
                    changed = True
                    continue
                if recovered:
                    if recovered["status"] == "paused":
                        jobs.prioritize_attached_analysis(recovered["id"], identity, digest)
                    if direct:
                        ref["job_id"] = recovered["id"]
                        changed = True
                    continue
                reconciled.add((identity, prior["id"]))
                todo.extend((ref, child, token) for child, token in children.items())
            if ref.get("job_id") or not direct and prior:
                if (direct and prior and ref.get("job_id") != prior["id"]
                        and prior.get("observation_source") == {"creation_id": identity, "evidence_hash": digest}):
                    ref["job_id"] = prior["id"]
                    changed = True
                if (not prior or prior["job_status"] != "success" or not program.selection_only_watch(prior)
                        or prior.get("fixed_selection_reassessment") == digest):
                    continue
                if prior.get("observation_source") != {"creation_id": identity, "evidence_hash": digest}:
                    ref["analysis_admission_error"] = "FIXED_OBSERVATION_JOB_BINDING_UNVERIFIED"
                    changed = True
                    continue
            try:
                head = program._observation_head(db, identity)
                if head.evidence_hash != digest:
                    raise JournalHttpError(422, "FIXED_OBSERVATION_EVIDENCE_CHANGED", "Frozen observation evidence changed.")
                receipt = program.enqueue_analysis(db, identity, head.revision_id)
            except JournalHttpError as exc:
                if exc.code == "REVISION_CONFLICT":
                    raise  # Resume the same binding after the concurrent Journal change.
                ref.update(analysis_admission_error=exc.code)
                changed = True
            else:
                if receipt["status"] == "paused":
                    jobs.prioritize_attached_analysis(receipt["id"], identity, digest)
                if direct and ref.get("job_id") != receipt["id"]:
                    ref["job_id"] = receipt["id"]
                    changed = True
    if changed:
        with factory.begin() as db:
            document = func.json_set(Result.result_json, "$.observations", func.json(canonical_json(refs)))
            db.execute(update(Result).where(Result.basis == key[0], Result.stock_id == key[1],
                Result.status == "WAIT_ANALYSIS",
                func.json_extract(Result.result_json, "$.observations") == raw_refs).values(result_json=document,
                    summary_json=func.json_set(Result.summary_json, "$.result_bytes", utf8_length(document))))
    return reconciled


def _settle_analysis(factory, key, due_now):
    from app.jobs.tw_program_nomination import analysis_outcome, selection_only_watch
    from app.jobs.service import ACTIVE_STATUSES
    reconciled = _handoff_analysis(factory, key)
    with factory.begin() as db:
        row = db.get(Result, key)
        if row.status != "WAIT_ANALYSIS":
            return {"status": row.status}
        report = json.loads(row.result_json)
        bindings = json.loads(row.summary_json or "{}").get("fixed_plan_bindings", {})
        outcomes = [{"job_status": "error", "status": "data_blocked", "reason_codes": [ref["analysis_admission_error"]]}
                    for ref in report["observations"] if ref.get("analysis_admission_error")]
        todo = [(ref["creation_id"], frozenset()) for ref in report["observations"]
                if ref.get("job_id") and not ref.get("analysis_admission_error")]
        awaiting = any(ref.get("plan_status") == "AWAITING_ANALYSIS" and not ref.get("job_id")
                       and not ref.get("analysis_admission_error") for ref in report["observations"])
        visited = set()
        while todo:
            identity, ancestors = todo.pop()
            if identity in ancestors:
                outcomes.append({"creation_id": identity, "job_status": "error", "status": "data_blocked",
                    "reason_codes": ["SCREENING_SUCCESSOR_CYCLE"]})
                continue
            if identity in visited:
                continue
            visited.add(identity)
            outcome = analysis_outcome(db, identity)
            if (identity in bindings and outcome and outcome["job_status"] == "success" and selection_only_watch(outcome)
                    and outcome.get("fixed_selection_reassessment") != bindings[identity]):
                awaiting = True  # A shared running job may have settled after the handoff check.
            if (outcome and outcome["job_status"] == "success" and outcome["status"] == "superseded"
                    and outcome.get("successor_refs")):
                if (identity in bindings and outcome.get("observation_source") == {
                        "creation_id": identity, "evidence_hash": bindings[identity]}
                        and (identity, outcome["id"]) not in reconciled):
                    awaiting = True
                todo.extend((ref["creation_id"], ancestors | {identity}) for ref in outcome["successor_refs"])
            else:
                outcomes.append({**outcome, "creation_id": identity} if outcome else None)
        pending = awaiting or any(o and o["job_status"] in ACTIVE_STATUSES for o in outcomes)
        if pending:
            row.next_check = None
        else:
            failed = [o for o in outcomes if not o or o["job_status"] != "success"
                or o["status"] not in {"watching", "nominated", "historical_research"}
                or o["status"] == "nominated" and not o["proposal_refs"]
                or o["status"] == "historical_research" and not o.get("historical_refs")]
            if failed:
                row.status = "DATA_BLOCKED"
                report["reason_codes"] = list(dict.fromkeys([*report["reason_codes"], "PROGRAM_ANALYSIS_BLOCKED",
                    *(code for o in failed if o for code in o["reason_codes"])]))
            elif any(o["status"] == "nominated" and o["proposal_refs"] for o in outcomes):
                row.status = "SETUP"
            elif any(o["status"] == "historical_research" for o in outcomes):
                row.status = "OBSERVED"
                report["historical_refs"] = [ref for outcome in outcomes for ref in outcome.get("historical_refs", ())]
                report["reason_codes"] = ["HISTORICAL_ENTRY_SESSION_PASSED"]
            else:
                row.status = "NO_SETUP"
                report["reason_codes"] = list(dict.fromkeys(["NO_QUALIFIED_TRADE_SETUP",
                    *(code for o in outcomes for code in o["reason_codes"])]))
            row.next_check = None
            report.update(status=row.status, analysis_checked_at=due_now.replace(tzinfo=timezone.utc).isoformat())
            report["program_leaf_outcomes"] = [{k: o[k] for k in ("creation_id", "id", "job_status", "status",
                "error", "reason_codes", "proposal_refs", "historical_refs", "research_warnings") if k in o}
                for o in outcomes if o]
            for name in ("proposal_refs", "historical_refs"):
                refs = [ref for o in outcomes if o for ref in o.get(name, ())]
                if refs:
                    report[name] = refs
            report["research_warnings"] = list(dict.fromkeys([*report.get("research_warnings", ()),
                *(w for ref in report["observations"] for w in ref.get("research_warnings", ())),
                *(w for o in outcomes if o for w in o.get("research_warnings", ()))]))
            row.result_json = canonical_json(report)
            row.summary_json = canonical_json({**json.loads(row.summary_json), "reason_codes": report["reason_codes"],
                "result_bytes": len(row.result_json.encode("utf-8"))})
        return {"scope": "fixed_postclose", "status": row.status, "basis_trade_date": str(key[0]),
            "stock_id": key[1], "execution_ready": False}


def _fixed_source_versions(day, symbols, *, timeframes=("daily", "weekly", "monthly"), cached_inputs=None):
    from app.jobs.scheduler import _taiwan_swing_source_versions
    return _taiwan_swing_source_versions(day, symbols, timeframes=timeframes,
                                         fixed_scope=True, cached_inputs=cached_inputs)


def _resume_blocked_cycle(factory, key, raw_summary):
    """Recover a completed cyclic handoff under the original fixed day/symbol CAS."""
    from app.jobs import tw_program_nomination as program
    from app.research.trade_journal import read_journal_head, reserve_write
    from app.research.trade_journal_http_service import JournalHttpError
    summary = json.loads(raw_summary)
    bound = summary.get("fixed_plan_bindings") or {}
    with factory() as db:
        if not bound or not _context_currently_enabled(db, key):
            return False
        receipts = []
        for identity, digest in bound.items():
            job = program.latest_analysis_job(db, identity)
            if not job:
                continue
            request = json.loads(job.request_json or "{}")
            if request.get("creation_id") != identity or request.get("evidence_hash") != digest:
                continue
            head = read_journal_head(db, creation_id=identity, as_of=program.utc_now())
            if (not head or head.deleted_at or head.contract_version != "research.observation.v1"
                    or head.market != "TW" or head.symbol != key[1] or head.basis != str(key[0]) or head.evidence_hash != digest):
                continue
            result = json.loads(job.result_json or "{}")
            receipts.append((identity, digest, job.id, job.status, head.revision_id, result.get("status"),
                             (request.get("recovery_reason"), request.get("recovery_of_job_id"), request.get("successor_job_id")),
                             result.get("successor_refs"), result.get("analysis_jobs")))
        token = content_hash(receipts)
        if token == summary.get("cycle_probe"):
            return False
        recovered = None
        for identity, digest, jid, state, _, outcome, recovery, _, _ in receipts:
            if recovery[0] == "SCREENING_SUCCESSOR_CYCLE" and recovery[1] and jid != summary.get("cycle_recovery_job_id"):
                # The program Job may already have committed before the fixed row was updated.
                original = db.get(JobRun, recovery[1])
                old_request = json.loads(original.request_json or "{}") if original else {}
                if (original and original.target == identity and old_request.get("evidence_hash") == digest and
                        any(child.id == recovery[2] for _, child in program._successor_jobs(db, original))):
                    recovered = {"id": jid, "status": state}
            elif state == "success" and outcome == "superseded":
                try:
                    recovered = program.recover_superseded_analysis(db, identity, jid)
                except JournalHttpError as exc:
                    if exc.code not in {"OBSERVATION_NOT_FOUND", "OBSERVATION_REQUIRED"}:
                        raise
            if recovered:
                if recovered["status"] == "paused":
                    jobs.prioritize_attached_analysis(recovered["id"], identity, digest)
                break
        db.rollback()
        reserve_write(db)
        if not _context_currently_enabled(db, key):
            return False
        summary["cycle_probe"] = token
        values = {}
        if recovered:
            previous_reasons = summary.get("reason_codes") or []
            reasons = [reason for reason in previous_reasons if reason not in {
                "SCREENING_SUCCESSOR_CYCLE", "PROGRAM_ANALYSIS_BLOCKED"}]
            summary["prior_cycle_reason_codes"] = previous_reasons
            summary["reason_codes"] = reasons
            summary["cycle_recovery_job_id"] = recovered["id"]
            values.update(status="WAIT_ANALYSIS", next_check=None,
                result_json=func.json_set(Result.result_json, "$.status", "WAIT_ANALYSIS", "$.reason_codes",
                                          func.json(canonical_json(reasons))))
        summary_text = canonical_json(summary)
        if recovered:
            summary_text = func.json_set(summary_text, "$.result_bytes", utf8_length(values["result_json"]))
        changed = db.execute(update(Result).where(Result.basis == key[0], Result.stock_id == key[1],
            Result.status == "DATA_BLOCKED", Result.summary_json == raw_summary).values(
                summary_json=summary_text, **values)).rowcount
        db.commit()
        return bool(changed and recovered)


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
            jobs.require_job_admission()
            candidate = through + timedelta(days=1)
            if not has_taiwan_calendar_year(candidate.year):
                break
            if is_taiwan_trading_day(candidate):
                _ensure_day(db, candidate, fixed_roster.roster_on(changes, candidate),
                    fixed_roster.policy_on(db, candidate, policy), due_now)
                db.commit()  # Release SQLite between recovered sessions; the date/symbol keys deduplicate replay.
            through = candidate
        jobs.require_job_admission()
        _ensure_day(db, basis, fixed_roster.roster_on(changes, basis), fixed_roster.policy_on(db, basis, policy), due_now)
        db.commit()
        rows = db.execute(select(Result.basis, Result.stock_id, Result.status, Result.summary_json)
            .where(Result.status.in_(OPEN_STATUSES), Result.basis <= basis)
            .order_by(Result.basis.desc(), Result.position)).all()
        blocked = defaultdict(dict)
        keys = []
        cycles = {}
        for day, symbol, status, raw_summary in rows:
            summary = json.loads(raw_summary or "{}")
            if (status == "DATA_BLOCKED" and summary.get("fixed_plan_bindings")
                    and "SCREENING_SUCCESSOR_CYCLE" in (summary.get("reason_codes") or ())):
                cycles[day, symbol] = raw_summary
            if status == "DATA_BLOCKED" and summary.get("repair_contract") == REPAIR_CONTRACT and summary.get("input_token"):
                blocked[day][symbol] = summary
            elif (day, symbol) not in cycles:
                keys.append((day, symbol))
        repair_ids = {item["repair_job_id"] for group in blocked.values() for item in group.values()
                      if item.get("repair_job_id")}
        active = set(db.scalars(select(JobRun.id).where(JobRun.id.in_(repair_ids),
            JobRun.status.in_(jobs.ACTIVE_STATUSES)))) if repair_ids else set()
    if source_versions is None:
        source_versions = _fixed_source_versions
    for day, group in blocked.items():
        jobs.require_job_admission()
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
    due_keys = set(keys)
    for key in dict.fromkeys([*keys, *cycles]):
        try:
            jobs.require_job_admission()
            if key in cycles and not _resume_blocked_cycle(factory, key, cycles[key]) and key not in due_keys:
                continue
            dispatched += dispatch_one(factory, key, now=now, scheduled=scheduled)
        except jobs.JobAdmissionClosed:
            break
        except Exception as exc:
            failures.append({"basis": str(key[0]), "stock_id": key[1], "error": type(exc).__name__})
            logger.exception("Fixed research admission failed for %s", key)
    try:
        jobs.require_job_admission()
        dispatched += _resume_finished(factory, now=now, review_plans=True)
        jobs.require_job_admission()
        dispatched += _dispatch_monthly_reports(factory, basis, now, scheduled)
    except jobs.JobAdmissionClosed:
        pass
    except Exception as exc:
        failures.append({"scope": "fixed_terminal_context", "error": type(exc).__name__})
        logger.exception("Fixed terminal context recovery remains pending")
    return {"scope": "fixed_postclose", "basis_trade_date": str(basis), "open": len(rows),
        "dispatched": dispatched, "failures": failures}


def _dispatch_monthly_reports(factory, basis, now, scheduled):
    """The stock-detail monthly report has its own seed; it never gates a fixed strategy."""
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    with factory() as db:
        day = db.get(Day, basis)
        if not day:
            return 0
        enabled = json.loads(day.enabled_json)
        rows = db.execute(select(Result.stock_id, Result.summary_json).where(Result.basis == basis,
            Result.stock_id.in_(enabled), Result.status.in_((*FINISHED_STATUSES, "DATA_BLOCKED")),
            Result.result_json.is_not(None))).all()
        receipts = {stock: json.loads(summary or "{}").get("monthly_report_repair", {}) for stock, summary in rows}
        revisions = {}
        for start in range(0, len(rows), 5000):  # canonical revision owner's read page
            revisions.update(read_input_revisions(db, [row[0] for row in rows[start:start+5000]]))
        ids = [item["job_id"] for item in receipts.values() if item.get("job_id")]
        active = set(db.scalars(select(JobRun.id).where(JobRun.id.in_(ids), JobRun.status.in_(jobs.ACTIVE_STATUSES)))) if ids else set()
        external = read_price_map_external_revision()
    dispatched = 0
    for symbol, previous in receipts.items():
        if jobs.job_admission_closed():
            break
        if previous.get("job_id") in active:
            continue
        changed = (previous.get("input_revision") != revisions.get(symbol, 0)
                   or previous.get("external_revision") != external and previous.get("status") != "ready")
        due = previous.get("next_retry_at")
        if previous and not changed and ((due and datetime.fromisoformat(due) > now)
                                        or (not due and not previous.get("pending"))):
            continue
        dispatched += dispatch_one(factory, (basis, symbol), now=now, scheduled=scheduled, monthly_report=previous)
    return dispatched


def _prepare_monthly_report(factory, key, now):
    from app.jobs.taiwan_historical_input_repair import prepare_taiwan_fixed_monthly_report_history
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    basis, symbol = key
    with factory() as db:
        if not _context_currently_enabled(db, key):
            return {"scope": "fixed_monthly_report", "status": "PAUSED"}
        revision = read_input_revisions(db, [symbol]).get(symbol, 0)
        external = read_price_map_external_revision()
        receipt = prepare_taiwan_fixed_monthly_report_history(db, stock_id=symbol, basis=basis,
            input_revision=revision, now=now, operation_budget=settings.taiwan_mid_swing_history_external_calls)
        monthly = {k: receipt[k] for k in ("status", "job_id", "pending", "next_action", "next_retry_at",
            "blocked_reason_counts", "blocked") if k in receipt}
        readiness = receipt.get("readiness") or {}
        monthly.update(input_revision=revision, external_revision=external, observed_at=now.isoformat(),
            requirement_identity=readiness.get("requirement_identity"),
            dependency_fingerprint=readiness.get("dependency_fingerprint"))
        db.rollback()
        with jobs.job_target_transaction(db):
            if _context_currently_enabled(db, key):
                db.execute(update(Result).where(Result.basis == basis, Result.stock_id == symbol).values(
                    summary_json=func.json_set(Result.summary_json, "$.monthly_report_repair", func.json(canonical_json(monthly)))))
                db.commit()
        return {"scope": "fixed_monthly_report", "stock_id": symbol, "basis_trade_date": str(basis), **monthly}


def _institutional_context(evidence):
    evidence = evidence or {}
    status = evidence.get("status", "not_recorded")
    dates = evidence.get("expected_trade_dates")
    if dates is None and len(evidence.get("trade_dates") or ()) == 5:
        # Only the original five expected sessions could enter _read_institutional.
        dates = evidence["trade_dates"]
    return {"status": status, "dates": dates} if status in {"unknown", "partial"} else {"status": status}


def _context_currently_enabled(db, key):
    day = db.get(Day, key[0])
    return bool(day and key[1] in json.loads(day.enabled_json) and any(stock.enabled and stock.stock_id == key[1]
        for stock in fixed_roster.roster_on(fixed_roster.read_timeline(db)).stocks))


def _matches_context(row, summary, refresh):
    context = summary.get("institutional_context") or {}
    if row.status not in FINISHED_STATUSES or summary.get("cutoff") != refresh["prior_cutoff"]:
        return False
    if refresh.get("legacy_plan"):
        return summary.get("legacy_plan_review") is True
    return context.get("status") in {"unknown", "partial"} and context.get("dates") == refresh["dates"]


def _legacy_plan_review(refs):
    return any(ref.get("plan_ready") is True and ref.get("plan_status") == "QUALIFICATION_BLOCKED"
        and ref.get("reason_codes") and set(ref["reason_codes"]) <= FIXED_SELECTION_LIMITS for ref in refs)


def _qualified_flow_token(db, key, dates, now):
    from app.market.tw_swing_screening import SwingScreenRequest, _read_institutional
    request = SwingScreenRequest(stock_ids=(key[1],), as_of_trade_date=key[0], requested_at=now)
    flow = _read_institutional(db, request, key[1], dates)
    return content_hash(flow.model_dump(mode="json")) if flow.status == "qualified" else None


def wake_after_institutional(factory, *, stock_ids, trade_dates, now):
    """Only the symbols and dates acknowledged by the committed source parse."""
    return _resume_finished(factory, now=now, stock_ids=stock_ids, trade_dates=set(trade_dates))


def _resume_finished(factory, *, now, stock_ids=None, trade_dates=None, review_plans=False):
    if trade_dates is not None and not trade_dates:
        return 0
    with factory() as db:
        enabled = {s.stock_id for s in fixed_roster.roster_on(fixed_roster.read_timeline(db)).stocks if s.enabled}
        if stock_ids is not None:
            enabled.intersection_update(stock_ids)
        if not enabled:
            return 0
        flow = func.json_extract(Result.summary_json, "$.institutional_context.status")
        pending = or_(flow.is_(None), flow.in_(("unknown", "partial")))
        if review_plans:
            plan = json_integer(Result.summary_json, "$.legacy_plan_review")
            pending = or_(pending, plan.is_(None), plan == 1,
                func.coalesce(json_integer(Result.summary_json, "$.quarter_receipt_checked"), 0) != QUARTER_PROJECTION_VERSION,
                (Result.status == "NO_SETUP") & func.json_extract(Result.summary_json, "$.fixed_plan_bindings").is_(None)
                & or_(*(func.instr(func.json_extract(Result.summary_json, "$.reason_codes"), code) > 0
                        for code in FIXED_SELECTION_LIMITS)))
        query = select(Result.basis, Result.stock_id, Result.status, Result.summary_json).where(
            Result.status.in_(FINISHED_STATUSES), Result.stock_id.in_(enabled), pending)
        if trade_dates:
            query = query.where(Result.basis >= min(trade_dates))
        rows = db.execute(query).all()
    dispatched = 0
    for row in rows:
        try:
            jobs.require_job_admission()
            dispatched += _resume_finished_row(factory, row, now, trade_dates, review_plans)
        except jobs.JobAdmissionClosed:
            break
        except Exception:
            logger.exception("Fixed terminal report recovery remains pending for %s on %s", row.stock_id, row.basis)
    if review_plans and not jobs.job_admission_closed():
        _enrich_arrived_quarters(factory, enabled, now)
    return dispatched


def _commit_context(db, key, status, raw_summary, summary, document=None, *, next_status=None):
    from app.research.trade_journal import reserve_write
    values = {"summary_json": canonical_json(summary)}
    if next_status:
        values.update(status=next_status, next_check=None)
    if document is not None:
        values.update(result_json=document, summary_json=func.json_set(values["summary_json"], "$.result_bytes",
            utf8_length(document)))
    db.rollback()
    reserve_write(db)
    if not _context_currently_enabled(db, key):
        return False
    changed = db.execute(update(Result).where(Result.basis == key[0], Result.stock_id == key[1],
        Result.status == status, Result.summary_json == raw_summary).values(**values)).rowcount
    db.commit()
    return bool(changed)


def _newer_quarter(evidence, prior_period):
    return (evidence.get("status") in {"partial", "available", "available_with_legacy_semantics"} and evidence.get("period")
        and evidence.get("raw_result_id") is not None and evidence.get("received_at")
        and evidence["period"] > (prior_period or ""))


def _enrich_arrived_quarters(factory, enabled, now):
    """Add late receipts only as separately timestamped, current-comparable background."""
    from fastapi.encoders import jsonable_encoder
    from app.db.models import FinancialMetricQuarterly as Quarter, RawFetchResult as Raw
    basis = latest_completed_taiwan_session_date(now)
    completed_month = basis.month if (basis + timedelta(days=1)).day == 1 else basis.month - 1
    last_closed = f"{basis.year}Q{completed_month // 3}"
    period = func.json_extract(Result.summary_json, "$.latest_quarter_period")
    newer = select(Quarter.id).join(Raw, (Raw.id == Quarter.raw_result_id) & (Raw.source_id == Quarter.source_id)).where(
        Quarter.stock_id == Result.stock_id, Quarter.period > period, Quarter.period <= last_closed,
        Raw.error_message.is_(None), Raw.fetched_at <= now.astimezone(timezone.utc).replace(tzinfo=None)).exists()
    with factory() as db:
        rows = db.execute(select(Result.stock_id, Result.status, Result.summary_json).where(
            Result.basis == basis, Result.stock_id.in_(enabled), Result.status.in_(FINISHED_STATUSES),
            func.json_extract(Result.summary_json, "$.quarter_research_mode") == "current_basis", newer)).all()
    for symbol, status, raw_summary in rows:
        if jobs.job_admission_closed():
            break
        try:
            with factory() as db:
                summary = json.loads(raw_summary)
                candidate = fixed_postclose._visible_quarter(db, symbol, basis, now)
                if not _newer_quarter(candidate, summary.get("latest_quarter_period")):
                    continue
                summary["latest_quarter_period"] = candidate["period"]
                background = jsonable_encoder({**candidate, "knowledge_cutoff": now, "research_cutoff": summary["cutoff"]})
                document = func.json_set(Result.result_json, "$.fundamentals.current_comparable_quarterly_financials",
                    func.json(canonical_json(background)))
                _commit_context(db, (basis, symbol), status, raw_summary, summary, document)
        except Exception:
            logger.exception("Fixed quarterly context remains pending for %s on %s", symbol, basis)


def _resume_finished_row(factory, row, now, trade_dates, review_plans):
    day, symbol, status, raw_summary = row
    key = (day, symbol)
    summary = json.loads(raw_summary or "{}")
    context = summary.get("institutional_context")
    quarter_projection_due = review_plans and summary.get("quarter_receipt_checked") != QUARTER_PROJECTION_VERSION
    legacy_watch = (review_plans and status == "NO_SETUP" and "fixed_plan_bindings" not in summary
                    and bool(FIXED_SELECTION_LIMITS.intersection(summary.get("reason_codes") or ())))
    with factory() as db:
        if not _context_currently_enabled(db, key):
            return False
        if (legacy_watch or context is None or "legacy_plan_review" not in summary
                or quarter_projection_due):
            # One projection per legacy report. Never load its technical/Map payload into the job.
            value, refs, quarter_raw, current_quality, mode = db.execute(select(func.json_extract(Result.result_json, "$.institutional"),
                func.json_extract(Result.result_json, "$.observations"),
                func.json_extract(Result.result_json, "$.fundamentals.quarterly_financials"),
                func.json_extract(Result.result_json, "$.fundamentals.current_comparable_quarterly_financials.quality"),
                func.json_extract(Result.result_json, "$.context.mode")).where(
                    Result.basis == day, Result.stock_id == symbol)).one()
            if context is None:
                context = _institutional_context(json.loads(value) if value else None)
                if context.get("status") in {"unknown", "partial"} and context["dates"] is None:
                    from app.market.technical_evidence import daily_research_seed_bars
                    from app.market.technical_parameters import get_technical_analysis_parameters
                    from app.market.tw_bar_service import TaiwanBarService
                    bars = TaiwanBarService(db).read_bars(instrument_id=symbol, interval="1d",
                        to_time=datetime.combine(day, datetime.max.time(), TAIWAN_TZ), include_partial=False,
                        requested_at=datetime.fromisoformat(summary["cutoff"]), analysis_anchor=day, price_view="analysis",
                        limit=daily_research_seed_bars(get_technical_analysis_parameters()))
                    context["dates"] = [str(value) for value in bars.expected_sessions[-5:]]
            refs = json.loads(refs or "[]")
            summary.update(institutional_context=context, legacy_plan_review=_legacy_plan_review(refs))
            document = None
            if quarter_projection_due and summary.get("quarter_receipt_checked"):
                # Reproject stored evidence without rereading a newer quarter at an older cutoff.
                for name, old_quality in (
                    ("quarterly_financials", json.loads(quarter_raw or "{}").get("quality")),
                    ("current_comparable_quarterly_financials", json.loads(current_quality or "null")),
                ):
                    if old_quality:
                        quality = fixed_postclose.quarter_quality(old_quality)
                        if quality != old_quality:
                            base = Result.result_json if document is None else document
                            document = func.json_set(base, f"$.fundamentals.{name}.quality", func.json(canonical_json(quality)))
            elif quarter_projection_due:
                # A corrected *read* of the original cutoff can enrich this optional
                # field without changing the historical research or producing a new plan.
                if quarter_raw and summary.get("cutoff"):
                    from fastapi.encoders import jsonable_encoder
                    old_quarter = json.loads(quarter_raw)
                    new_quarter = fixed_postclose._visible_quarter(db, symbol, day, datetime.fromisoformat(summary["cutoff"]))
                    period = old_quarter.get("period") or ""
                    if _newer_quarter(new_quarter, period):
                        period = new_quarter["period"]
                        document = func.json_set(Result.result_json, "$.fundamentals.quarterly_financials",
                            func.json(canonical_json(jsonable_encoder(new_quarter))))
                    summary["latest_quarter_period"] = period
            if quarter_projection_due:
                summary.update(quarter_receipt_checked=QUARTER_PROJECTION_VERSION, quarter_research_mode=mode)
            resume_watch = False
            if legacy_watch:
                from app.jobs.tw_program_nomination import analysis_outcome, selection_only_watch
                bindings = _plan_bindings(db, key, refs)
                summary["fixed_plan_bindings"] = bindings
                for identity, digest in bindings.items():
                    prior = analysis_outcome(db, identity)
                    if (prior and prior["job_status"] == "success" and selection_only_watch(prior)
                            and prior.get("fixed_selection_reassessment") != digest
                            and prior.get("observation_source") == {"creation_id": identity, "evidence_hash": digest}):
                        resume_watch = True
                        break
            if not _commit_context(db, key, status, raw_summary, summary, document,
                                   next_status="WAIT_ANALYSIS" if resume_watch else None):
                return False
            if resume_watch:
                return dispatch_one(factory, key, now=now, scheduled=summary.get("invocation") == "scheduled")
        refresh = {"prior_cutoff": summary.get("cutoff")}
        if review_plans and summary.get("legacy_plan_review"):
            refresh["legacy_plan"] = True
        else:
            dates = tuple(date.fromisoformat(value) for value in context.get("dates") or ())
            if len(dates) != 5 or trade_dates is not None and not trade_dates.intersection(dates):
                return False
            token = _qualified_flow_token(db, key, dates, now)
            if not token:
                return False
            refresh.update(dates=list(context["dates"]), evidence_token=token)
    wait = context.get("blocked_refresh") or {}
    if wait.get("evidence_token") and wait["evidence_token"] == refresh.get("evidence_token"):
        if _fixed_source_versions(day, [symbol])[symbol] == wait["input_token"]:
            pending = wait.get("pending_map_frames")
            if day != latest_completed_taiwan_session_date(now):
                return False
            if pending is None:
                # Previous receipts never handed these specific publication gaps to the Map owner.
                if not any(code.endswith(("SNAPSHOT_REVISION_STALE", "SNAPSHOT_NOT_COMPUTED", "SNAPSHOT_MISSING"))
                           for code in wait.get("reason_codes", ())):
                    return False
            else:
                with factory() as db:
                    if not pending or None not in _flow_map_claims(db, key, now, pending).values():
                        return False
    return dispatch_one(factory, key, now=now, scheduled=summary.get("invocation") == "scheduled", context_refresh=refresh)


def _repair_due(summary, now, active_ids):
    if summary.get("snapshot_pending"):
        return True
    retry = summary.get("repair_retry_at")
    if retry:
        return datetime.fromisoformat(retry) <= now
    return (summary.get("repair_status") in {"active", "queued", "continued", "capacity_deferred", "budget_deferred"}
        and summary.get("repair_job_id") not in active_ids)


def dispatch_one(factory, key, *, now, scheduled, wake_job_id=None, context_refresh=None, monthly_report=None):
    """The same SQLite target fence spans obligation check and JobService admission."""
    basis, symbol = key
    target = f"{basis}:{symbol}"
    with factory() as db, jobs.job_target_transaction(db):
        row = db.get(Result, (basis, symbol), options=[defer(Result.result_json)])
        if not row:
            return False
        summary = json.loads(row.summary_json or "{}")
        if context_refresh:
            if (not _matches_context(row, summary, context_refresh)
                    or not _context_currently_enabled(db, key)):
                return False
        elif monthly_report is not None:
            if summary.get("monthly_report_repair", {}) != monthly_report:
                return False
            if row.status not in (*FINISHED_STATUSES, "DATA_BLOCKED") or not _context_currently_enabled(db, key):
                return False
        elif row.status not in OPEN_STATUSES:
            return False
        if jobs.find_active_job_by_target(db, job_type=JOB_TYPE, target=target):
            return False
        if wake_job_id is not None and summary.get("repair_job_id") != wake_job_id:
            return False
        request = {"basis": str(basis), "symbol": symbol, "scheduled": scheduled, "repair_wakeup": wake_job_id}
        if monthly_report is not None:
            request["monthly_report"] = True
        if context_refresh:
            request["context_refresh"] = context_refresh
        prior = db.scalar(select(JobRun).where(JobRun.job_type == JOB_TYPE, JobRun.target == target)
            .order_by(JobRun.id.desc()).limit(1))
        if prior:
            return jobs.continue_job(db, job_id=prior.id, task=run_research,
                expected_request_json=prior.request_json, expected_result_json=prior.result_json, request=request)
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


def wake_after_monthly_history(db, job_id):
    """Re-read this report after its own durable repair publishes a terminal receipt."""
    from app.db.session import SessionLocal
    repair = jobs.get_job(db, job_id)
    if not repair or repair.status not in jobs.TERMINAL_STATUSES:
        return
    request = json.loads(repair.request_json or "{}")
    if request.get("repair_scope") != "fixed_monthly_report":
        return
    key = date.fromisoformat(request["basis"]), request["stock_id"]
    raw = db.scalar(select(Result.summary_json).where(Result.basis == key[0], Result.stock_id == key[1]))
    summary = json.loads(raw or "{}")
    receipt = summary.get("monthly_report_repair", {})
    if receipt.get("job_id") != job_id or receipt.get("status") not in {"queued", "active", "continued"}:
        return
    db.rollback()
    dispatch_one(SessionLocal, key, now=datetime.now(TAIWAN_TZ),
        scheduled=summary.get("invocation") == "scheduled", monthly_report=receipt)


def wake_after_history(db, job_id):
    from app.db.session import SessionLocal
    history_job = jobs.get_job(db, job_id)
    if not history_job or not history_job.target:
        return
    symbol = history_job.target.split(":", 1)[0]
    rows = db.execute(select(Result.basis, Result.stock_id, Result.summary_json).where(
        Result.stock_id == symbol, Result.status == "DATA_BLOCKED",
        json_integer(Result.summary_json, "$.repair_job_id") == job_id)).all()
    db.rollback()
    for basis, stock_id, summary in rows:
        dispatch_one(SessionLocal, (basis, stock_id), now=datetime.now(TAIWAN_TZ),
            scheduled=json.loads(summary).get("invocation") == "scheduled", wake_job_id=job_id)


def run_research(job_id: int) -> None:
    from app.db.session import SessionLocal

    cached_inputs = {}
    def versions(day, symbols):
        return _fixed_source_versions(day, symbols, cached_inputs=cached_inputs)

    def worker(db, progress):
        request = json.loads(jobs.get_job(db, job_id).request_json)
        db.rollback()
        if request.get("monthly_report"):
            return _prepare_monthly_report(SessionLocal, (date.fromisoformat(request["basis"]), request["symbol"]), datetime.now(TAIWAN_TZ))
        return evaluate_obligation(factory=SessionLocal, key=(date.fromisoformat(request["basis"]), request["symbol"]),
            scheduled=request["scheduled"], force=bool(request.get("repair_wakeup")), clock=lambda: datetime.now(TAIWAN_TZ),
            source_versions=versions, context_refresh=request.get("context_refresh"))
    jobs.run_tracked_job(job_id, worker, expected_job_type=JOB_TYPE)
    # Producers that publish before the terminal Job transition cannot acquire
    # this target yet. Recheck the committed inputs after releasing the claim.
    with SessionLocal() as db:
        job = db.get(JobRun, job_id)
        if job is None or job.status != "success":
            return
        outcome = json.loads(job.result_json or "{}")
        if outcome.get("scope") == "fixed_monthly_report":
            if outcome.get("status") in {"queued", "active", "continued"} and outcome.get("job_id"):
                wake_after_monthly_history(db, outcome["job_id"])
            return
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


def evaluate_obligation(*, factory, key, scheduled, force, clock, source_versions, context_refresh=None):
    now = clock()
    day, symbol = key
    current_basis = latest_completed_taiwan_session_date(now)
    due_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    started = monotonic()
    flow_refresh = bool(context_refresh and not context_refresh.get("legacy_plan"))
    flow_map_pending = []
    flow_map_unavailable = []
    with factory() as db:
        row = db.get(Result, key, options=[defer(Result.result_json)])
        previous_summary = json.loads(row.summary_json or "{}")
        if context_refresh:
            if not _matches_context(row, previous_summary, context_refresh) or not _context_currently_enabled(db, key):
                return {"status": row.status, "reason": "FIXED_CONTEXT_SUPERSEDED"}
            if flow_refresh:
                dates = tuple(map(date.fromisoformat, context_refresh["dates"]))
                if _qualified_flow_token(db, key, dates, now) != context_refresh["evidence_token"]:
                    return {"status": row.status, "reason": "FIXED_CONTEXT_SUPERSEDED"}
        elif row.status not in OPEN_STATUSES:
            return {"status": row.status}
        waiting_analysis = row.status == "WAIT_ANALYSIS"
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
    bindings = {}
    try:
        current_research = day == current_basis and policy.revision == frozen_policy.revision
        if flow_refresh and current_research:
            # The official flow commit can invalidate price-map dependencies. Publish
            # only due frames before taking the new cutoff; never reacquire the flow.
            with factory() as db:
                claims = _flow_map_claims(db, key, clock())
            due = tuple(frame for frame, skip in claims.items() if skip is None)
            flow_map_pending = [frame for frame, skip in claims.items() if skip]
            if due:
                production = _produce_maps(factory, symbol, due)
                preparation["price_map"] = production
                flow_map_pending.extend(production.get("pending_timeframes", ()))
            if claims:
                with factory() as db:
                    flow_map_unavailable = list(_flow_map_claims(db, key, clock(), tuple(claims)))
                flow_map_pending = [frame for frame in flow_map_pending if frame in flow_map_unavailable]
        cutoff = clock()
        input_token = source_versions(day, [symbol])[symbol]
        with factory() as db, taiwan_bar_read_scope():
            result = fixed_postclose.evaluate(db, stock_id=symbol, basis=day, cutoff=cutoff, policy=frozen_policy,
                historical=day != current_basis or policy.revision != frozen_policy.revision)
        period_maps = (result.get("price_map") or {}).get("period_maps") or {}
        missing_maps = [period for period, item in period_maps.items() if item.get("status") in {"missing", "stale", "partial"}]
        if not flow_refresh and (result["status"] == "DATA_BLOCKED" or missing_maps):
            preparation = _prepare(factory=factory, stock_id=symbol, basis=day, now=now, current_basis=current_basis,
                                   frozen_policy=frozen_policy)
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
            with factory() as db:
                bindings = _plan_bindings(db, key, result["observations"])
            if bindings:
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
        if context_refresh:
            summary = json.loads(row.summary_json or "{}")
            if not _matches_context(row, summary, context_refresh) or not _context_currently_enabled(db, key):
                return {"status": row.status, "reason": "FIXED_CONTEXT_SUPERSEDED"}
            if failed_before_result:
                return {"status": row.status, "reason": "FIXED_CONTEXT_REFRESH_INCOMPLETE",
                        "reason_codes": result["reason_codes"]}
        if flow_refresh:
            flow = result.get("institutional") or {}
            flow_token = content_hash({k: v for k, v in flow.items() if k != "expected_trade_dates"})
            current_flow_token = _qualified_flow_token(db, key, dates, clock())
            if (flow.get("status") != "qualified" or flow.get("trade_dates") != context_refresh["dates"]
                    or flow_token != context_refresh["evidence_token"] or current_flow_token != flow_token
                    or result["status"] == "DATA_BLOCKED" or flow_map_unavailable):
                reasons = list(dict.fromkeys([*result["reason_codes"],
                    *(f"{frame.upper()}_MAP_PUBLICATION_PENDING" for frame in flow_map_unavailable)]))
                if input_token is not None:
                    summary["institutional_context"]["blocked_refresh"] = {
                        "input_token": input_token, "evidence_token": context_refresh["evidence_token"],
                        "pending_map_frames": flow_map_pending,
                        "reason_codes": reasons}
                    row.summary_json = canonical_json(summary)
                    db.commit()
                return {"status": row.status, "reason": "FIXED_CONTEXT_REFRESH_INCOMPLETE",
                    "reason_codes": reasons}
        if failed_before_result and previous_summary:
            # A transient reader error cannot destroy the preceding detailed evidence or change its cutoff.
            summary = {**previous_summary, "latest_preparation": preparation, "last_probe": now.isoformat(),
                "reason_codes": result["reason_codes"], "input_token": None}
        else:
            row.result_json = canonical_json(result)
            summary = {**{k: result.get(k) for k in ("stock_name", "cutoff", "reason_codes", "direction_summary", "invocation", "slot_started_at",
                "policy_revision", "elapsed_seconds")}, "input_token": input_token,
                "institutional_context": _institutional_context(result.get("institutional")), "legacy_plan_review": False,
                "fixed_plan_bindings": bindings,
                "quarter_receipt_checked": QUARTER_PROJECTION_VERSION, "quarter_research_mode": (result.get("context") or {}).get("mode"),
                "latest_quarter_period": ((result.get("fundamentals") or {}).get("quarterly_financials") or {}).get("period") or "",
                "result_bytes": len(row.result_json.encode("utf-8"))}
        if row.status == "PAUSED":
            return {"status": "PAUSED"}
        repair = preparation.get("history") or {}
        if previous_summary.get("monthly_report_repair"):
            summary["monthly_report_repair"] = previous_summary["monthly_report_repair"]
        summary.update(repair_contract=REPAIR_CONTRACT, snapshot_pending=(preparation.get("price_map") or {}).get("pending_timeframes", []),
            repair_job_id=repair.get("job_id"), repair_status=repair.get("status"),
            repair_retry_at=repair.get("next_retry_at") or (repair.get("latest_job") or {}).get("next_retry_at"))
        row.summary_json = canonical_json(summary)
        row.status = result["status"]
        retry_at = summary.get("repair_retry_at")
        row.next_check = datetime.fromisoformat(retry_at).astimezone(timezone.utc).replace(tzinfo=None) if retry_at else None
        db.commit()
    if result["status"] == "WAIT_ANALYSIS":
        _handoff_analysis(factory, key)
    return {"status": result["status"], "scope": "fixed_postclose", "stock_id": symbol,
        "pending_repair_id": repair.get("job_id") if repair.get("status") in {"queued", "active", "continued"} else None,
        "basis_trade_date": str(day), "elapsed_seconds": result["elapsed_seconds"], "execution_ready": False}
