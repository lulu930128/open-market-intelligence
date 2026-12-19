"""One cache-only entry/exit analysis per qualified observation, through JobService."""
from threading import Lock
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import date, datetime

from app.db.models import JobRun, utc_now
from app.jobs import service as jobs
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
from app.market.taiwan_rules import expected_daily_research_date
from app.market.tw_swing_screening import SwingRiskBudget
from app.market.stock_price_map import reconstruct_tw_price_map
from app.research import trade_journal, observation_screening
from app.research.stock_nomination import StockNomination, PreparedObservationInputs, create_nominations, fixed_plan_attached
from app.research.trade_journal_http_service import JournalHttpError
from app.research.screening_contract import DIRECTION_POLICY, FIXED_SELECTION_LIMITS, QUALITY_POLICIES, current_screening_observation

JOB_TYPE = "tw.program_nomination"
# Bump this contract when changing accepted frozen formats or admission semantics.
FROZEN_SUPPORT_CONTRACT = f"tw.nomination.frozen_support.v1:{DIRECTION_POLICY}"
_command_lock = Lock()
_probe_page = ContextVar("nomination_recovery_page", default=None)


@contextmanager
def _page_inputs():
    handle = _probe_page.set({"cutoff": utc_now()})
    try:
        yield
    finally:
        _probe_page.reset(handle)


def _write_interrupted(job):
    result = json.loads(job.result_json or "{}")
    # Legacy JobRun retained only the SQLAlchemy error string. Match that exact
    # failed Journal write; arbitrary OperationalError is not retry permission.
    error = job.error_message or ""
    return job.status == "error" and (result.get("reason_codes") in (
        ["RESEARCH_JOURNAL_WRITE_BUSY"], ["SCREENING_INPUT_CHANGED_DURING_NOMINATION"])
        or error.startswith("(sqlite3.OperationalError) database is locked\n")
        and "INSERT INTO research_trade_proposal_version" in error)


def _research_cutoff(source, frozen, *, probe=False):
    mode = (frozen.get("research_evaluation_context") or {}).get("mode")
    return _research_time(source.evidence.as_of_trade_date, source.evidence.cutoff, mode, probe=probe)


def _research_time(basis, original_cutoff, mode, *, probe):
    page = _probe_page.get() if probe else None
    cutoff = original_cutoff if mode == "point_in_time" else (page["cutoff"] if page else utc_now())
    historical = (mode in {"historical_reconstruction", "point_in_time"} or
                  basis != expected_daily_research_date(now=cutoff))
    return cutoff, "point_in_time" if mode == "point_in_time" else ("historical_reconstruction" if historical else "current_basis")


def _frozen_probe_scope(source, head, *, supported=True):
    if not supported:
        return {"contract": FROZEN_SUPPORT_CONTRACT, "head": asdict(head), "supported": False}
    frozen = json.loads(source.evidence.items[0].snapshot_json).get("observation") or {}
    signal = source.strategy.screening
    return {"contract": FROZEN_SUPPORT_CONTRACT, "head": asdict(head), "supported": True,
            "mode": (frozen.get("research_evaluation_context") or {}).get("mode"),
            "technical_parameter_revision": frozen.get("technical_parameter_revision"),
            "policy": signal.policy if signal else None, "plan_ready": bool(signal and signal.plan_ready)}


def _recovery_probe_hint(db, head, scope):
    """Compact invalidation hints for a previously *measured* semantic token."""
    from sqlalchemy import func, inspect, select
    from app.db.models import (InstitutionalTradeDaily, MarginTradingDaily, MarketDailyPrice,
                               MarketDailyPriceRevision, RawFetchResult, StockMaster, TaiwanPriceMapSnapshot)
    from app.market import exchange_calendar_cache, tw_corporate_events
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.next_session_plan import _target_session_state, next_taiwan_trading_day
    from app.market.price_map_snapshot_repository import (METHODOLOGY_VERSION, read_input_revisions,
        read_price_map_external_revision, snapshot_storage_available)
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.technical_report import _daily_context, _margin_balance_change
    from app.market.trading_calendar import TAIWAN_TZ
    from app.research.trade_proposal import content_hash, utc_text

    if scope["policy"] not in QUALITY_POLICIES or not scope["plan_ready"]:
        return None
    if not scope["technical_parameter_revision"] or not snapshot_storage_available(db):
        return None
    dependencies = (MarketDailyPrice, MarketDailyPriceRevision, InstitutionalTradeDaily, MarginTradingDaily, RawFetchResult, StockMaster)
    available_tables = set(inspect(db.connection()).get_table_names())
    if ({m.__table__.name for m in dependencies} | {trade_journal.projection.name}) - available_tables:
        return None
    symbol, basis = head.symbol, date.fromisoformat(head.basis)
    cutoff, mode = _research_time(basis, datetime.fromisoformat(head.cutoff), scope["mode"], probe=True)
    generation = read_input_revisions(db, [symbol]).get(symbol)
    if generation is None:
        return None
    stock = db.execute(select(StockMaster.market, StockMaster.instrument_type, StockMaster.is_active).where(
        StockMaster.stock_id == symbol)).first()
    if stock is None:
        return None
    # Use the repository's actual PIT identities. This includes an identical
    # earlier successful receipt for a legacy projection without retained OHLC.
    # Read receipt metadata only; individual bar/method calculations stay lazy.
    prices = TaiwanOfficialDailyBarRepository(db, available_at=cutoff)._price_rows(symbols=(symbol,), end_date=basis)
    receipts = db.execute(select(prices.id, prices.raw_result_id, RawFetchResult.content_hash,
        RawFetchResult.parser_version, RawFetchResult.status_code, RawFetchResult.error_message,
        RawFetchResult.fetched_at).select_from(prices).outerjoin(RawFetchResult, RawFetchResult.id == prices.raw_result_id)
        .order_by(prices.id, prices.raw_result_id))
    visibility = content_hash([[*row[:-1], row[-1].isoformat() if row[-1] else None] for row in receipts])
    parameters = get_technical_analysis_parameters()
    aux = _daily_context(db, symbol, parameters, to_date=basis, requested_at=cutoff, include_indicator=False)
    net, margin = aux["institutional"], aux["margin"]
    context = [net.total_institutional_net if net else None, _margin_balance_change(margin)]
    journal = trade_journal.projection.c
    # Journal revisions are append-only. Include previously recorded signal
    # heads entering the knowledge window, including with a backdated basis.
    journal_count, journal_latest = db.execute(select(func.count(), func.max(journal.recorded_at)).where(
        journal.market == "TW", journal.symbol == symbol, journal.recorded_at <= utc_text(cutoff))).one()
    publication = None
    if mode == "current_basis":
        table = TaiwanPriceMapSnapshot
        row = db.execute(select(table.claim_token, table.basis_date, table.status, table.published_at,
            table.input_revision, table.parameter_revision, table.corporate_revision, table.methodology_version)
            .where(table.stock_id == symbol, table.timeframe == "daily")).first()
        publication = [str(item) for item in row] if row else None
    # A PIT read can depend on the original receipt timestamp even when the
    # current semantic cache contents are equivalent. Its Writer atomically
    # replaces the file. Unknown/cache read errors do not justify reuse.
    stamps = []
    for path in (tw_corporate_events._resolved_path(), exchange_calendar_cache._resolved_path()):
        try:
            stamp = path.stat()
        except FileNotFoundError:
            return None
        stamps.append([stamp.st_ino, stamp.st_mtime_ns, stamp.st_size])
    # The page has one explicit knowledge time. Global bulletin and calendar
    # files are atomically replaced; verify their identity for every symbol.
    page = _probe_page.get()
    if page is not None and page.get("stamps") == stamps:
        external = page["external"]
    else:
        external = read_price_map_external_revision()
        if page is not None:
            page.update(stamps=stamps, external=external)
    session_day = next_taiwan_trading_day(basis, include_value=False)
    local = cutoff.astimezone(TAIWAN_TZ)
    phase = [_target_session_state(day, local) for day in (basis, session_day)]
    return content_hash(["tw.nomination.recovery_probe.v2", scope, str(basis), mode, utc_text(cutoff) if mode == "point_in_time" else None,
        str(session_day), phase, parameters.revision, METHODOLOGY_VERSION,
        generation, list(stock), visibility, context, journal_count, journal_latest, publication,
        stamps, external])


def _watch_demand(signal):
    from app.research.screening_contract import observation_map_demand
    price = getattr(signal, "price_research", None)
    return observation_map_demand(getattr(signal, "state", None), price.status, price.reason_codes) if price else None


def _needs_watch_map(signal):
    return _watch_demand(signal) in {"publication_required", "input_unresolved"}


def _legacy_map_gap(result):
    from app.research.screening_contract import observation_map_demand
    price = result.get("price_research") or {}
    return (result.get("status") == "watching" and "map_review" not in result
            and observation_map_demand((result.get("screening") or {}).get("state"),
                price.get("status"), price.get("reason_codes", ())) in {"publication_required", "input_unresolved"})


def _recovery_readiness(db, source):
    """Recover on changed inputs; unrelated publications cannot exhaust an observation."""
    from app.research.trade_proposal import content_hash
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.price_map_snapshot_repository import read_price_map_dependency_fingerprint, read_price_map_snapshots
    from app.research.screening_frozen_settings import observation_policy
    signal = source.strategy.screening
    demand = _watch_demand(signal)
    if demand == "publication_required" and not signal.plan_ready:
        from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
        symbol = source.symbol
        row = read_price_map_snapshots(db, [symbol], "daily", include_payload=False).get(symbol)
        return content_hash([source.evidence_hash, read_input_revisions(db, [symbol]).get(symbol),
            read_price_map_external_revision(), get_technical_analysis_parameters().revision,
            [row.status, str(row.basis_date), row.claim_token] if row else None])
    if signal is None or (demand != "input_unresolved" and (signal.policy not in QUALITY_POLICIES or not signal.plan_ready)):
        return None
    frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
    parameters = get_technical_analysis_parameters()
    basis = source.evidence.as_of_trade_date
    cutoff, research_mode = _research_cutoff(source, frozen, probe=True)
    observed = observation_screening._evaluate_screening(db, stock_id=source.symbol, basis=basis, cutoff=cutoff,
        parameters=parameters, policy=observation_policy(source), inputs_only=True, prior_assessment=frozen,
        research_mode=research_mode)
    token = observed.get("dependency_fingerprint") or observed.get("technical_revisions")
    if not token:
        return None
    if research_mode != "current_basis":
        map_token = read_price_map_dependency_fingerprint(db, stock_id=source.symbol, timeframe="daily",
            basis_date=basis, parameters=parameters, cutoff=cutoff)
    else:
        row = read_price_map_snapshots(db, [source.symbol], "daily", include_payload=False).get(source.symbol)
        if row:
            from sqlalchemy import func
            from app.db.models import TaiwanPriceMapSnapshot
            dependencies = db.query(func.json_extract(TaiwanPriceMapSnapshot.payload_json, "$.dependency_fingerprint"),
                func.json_extract(TaiwanPriceMapSnapshot.payload_json, "$.basis_revision")).filter_by(
                    stock_id=source.symbol, timeframe="daily").one()
            map_token = [row.status, str(row.basis_date), row.methodology_version, *dependencies]
        else:
            map_token = None
    return content_hash([token, parameters.revision, map_token])


def _observation_head(db, creation_id):
    head = trade_journal.read_journal_head(db, creation_id=creation_id, as_of=utc_now())
    if head is None and trade_journal.expired(db, creation_id):
        raise JournalHttpError(410, "RESEARCH_SCREEN_EXPIRED", "Expired Taiwan screen evidence was reclaimed.")
    if head is None or head.deleted_at is not None:
        raise JournalHttpError(404, "OBSERVATION_NOT_FOUND", "The observation is unavailable.")
    if head.contract_version != "research.observation.v1":
        raise JournalHttpError(422, "OBSERVATION_REQUIRED", "Only a qualified observation can enter program analysis.")
    return head


def _observation(db, creation_id):
    return trade_journal.materialize_journal_head(db, _observation_head(db, creation_id))


def read_analysis(db, creation_id):
    _observation_head(db, creation_id)
    row = latest_analysis_job(db, creation_id)
    return jobs.serialize_job(row) if row else None


def latest_analysis_job(db, creation_id):
    return db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == creation_id).order_by(JobRun.id.desc()).first()


def selection_only_watch(result):
    reasons = result.get("reason_codes") or ()
    return (result.get("status") == "watching" and bool(reasons) and set(reasons) <= FIXED_SELECTION_LIMITS
            and not result.get("proposal_refs") and not result.get("historical_refs"))


def _fixed_upgrade(db, head, job):
    if job is None or job.status != "success" or not selection_only_watch(json.loads(job.result_json or "{}")):
        return False
    request = json.loads(job.request_json or "{}")
    return (request.get("creation_id") == head.creation_id and request.get("evidence_hash") == head.evidence_hash
            and request.get("fixed_selection_reassessment") != head.evidence_hash
            and fixed_plan_attached(db, basis=date.fromisoformat(head.basis), stock_id=head.symbol,
                                    creation_id=head.creation_id, evidence_hash=head.evidence_hash))


def analysis_outcome(db, creation_id):
    job = latest_analysis_job(db, creation_id)
    if not job:
        return None
    result = json.loads(job.result_json or "{}")
    request = json.loads(job.request_json or "{}")
    return {"id": job.id, "job_status": job.status, "status": result.get("status"), "error": job.error_message,
        "reason_codes": result.get("reason_codes", []), "proposal_refs": result.get("proposal_refs", []),
        "research_warnings": result.get("research_warnings", []),
        "observation_source": {k: request.get(k) for k in ("creation_id", "evidence_hash")},
        "fixed_selection_reassessment": request.get("fixed_selection_reassessment"),
        "historical_refs": result.get("historical_refs", []), "successor_refs": result.get("successor_refs", [])}


def enqueue_analysis(db, creation_id, expected_revision_id):
    from sqlalchemy.exc import IntegrityError
    head = _observation_head(db, creation_id)
    if head.revision_id != expected_revision_id:
        raise JournalHttpError(409, "REVISION_CONFLICT", "Reload the observation before analysis.")
    try:
        return _admit_analysis(db, head, latest_analysis_job(db, creation_id))
    except IntegrityError as exc:
        if str(exc.orig) != "RESEARCH_SCREEN_EXPIRED":
            raise
        db.rollback()
        raise JournalHttpError(410, "RESEARCH_SCREEN_EXPIRED", "Expired Taiwan screen evidence was reclaimed.") from exc


def enqueue_checkpoint_analysis(db, creation_id, revision_id):
    """Expired checkpoint demand is terminal. Preserve retry for every other error."""
    try:
        return enqueue_analysis(db, creation_id, revision_id)
    except JournalHttpError as exc:
        if exc.code != "RESEARCH_SCREEN_EXPIRED":
            raise
        return None


def _successor_jobs(db, job):
    if job is None or job.job_type != JOB_TYPE or job.status != "success":
        return
    result = json.loads(job.result_json or "{}")
    if result.get("status") != "superseded":
        return
    refs, ids = result.get("successor_refs") or [], result.get("analysis_jobs") or []
    if len(refs) != len(ids):
        return
    for ref, job_id in zip(refs, ids):
        child = db.get(JobRun, job_id)
        if child and child.job_type == JOB_TYPE and child.target == ref.get("creation_id"):
            yield ref, child


def recover_superseded_analysis(db, creation_id, job_id):
    """Resume the original observation when a mislabelled successor returned its exact Job receipt."""
    job = latest_analysis_job(db, creation_id)
    if job is None or job.id != job_id:
        return None
    request = json.loads(job.request_json or "{}")
    parent_ref = {"creation_id": creation_id, "revision_id": request.get("revision_id")}
    parent_binding = {"creation_id": creation_id, "evidence_hash": request.get("evidence_hash")}
    for ref, child in _successor_jobs(db, job):
        if not any(back == parent_ref and target.id == job_id for back, target in _successor_jobs(db, child)):
            continue
        head = _observation_head(db, creation_id)
        child_head = _observation_head(db, child.target)
        child_request = json.loads(child.request_json or "{}")
        if (head.evidence_hash != parent_binding["evidence_hash"] or child_head.symbol != head.symbol
                or child_head.basis != head.basis or child_head.revision_id != ref["revision_id"]
                or child_head.evidence_hash != child_request.get("evidence_hash")):
            continue
        source = trade_journal.materialize_journal_head(db, child_head)
        frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
        context = frozen.get("research_evaluation_context") or {}
        if (context.get("supersedes_observation") != parent_binding or context.get("mode") != "historical_reconstruction"
                or frozen.get("map_read_mode") != "current_basis"):
            continue
        child_job_id = child.id
        db.rollback()
        with _command_lock:
            if (_observation_head(db, creation_id) != head or _observation_head(db, child_head.creation_id) != child_head
                    or latest_analysis_job(db, creation_id).id != job_id
                    or latest_analysis_job(db, child_head.creation_id).id != child_job_id):
                return None
            payload = {**parent_binding, "revision_id": head.revision_id, "recovery_of_job_id": job_id,
                "recovery_reason": "SCREENING_SUCCESSOR_CYCLE", "successor_job_id": child_job_id}
            db.rollback()
            resumed, _ = jobs.enqueue_job(db, job_type=JOB_TYPE, target=creation_id, request=payload,
                progress_total=1, task=run_analysis, task_args=(payload,), dedupe_active=True,
                message="Re-evaluating the bound observation after a mismatched Price Map read mode.")
            return jobs.serialize_job(resumed)
    return None


def _remember_probe(db, previous, probe):
    """Keep the owner's other result fields and only replace the same latest job snapshot."""
    from sqlalchemy import func, select
    from sqlalchemy.orm import aliased
    old_id, old_status, old_result, target = previous.id, previous.status, previous.result_json, previous.target
    result = json.loads(old_result or "{}")
    if result.get("recovery_probe") != probe:
        result["recovery_probe"] = probe
        db.rollback()
        other = aliased(JobRun)
        latest = select(func.max(other.id)).where(other.job_type == JOB_TYPE, other.target == target).scalar_subquery()
        db.query(JobRun).filter(JobRun.id == latest, JobRun.id == old_id, JobRun.status == old_status,
            JobRun.result_json == old_result).update({JobRun.result_json: json.dumps(result)}, synchronize_session=False)
        db.commit()
    return latest_analysis_job(db, target)


def _admit_analysis(db, head, previous):
    creation_id = head.creation_id
    def terminal(previous, upgrade=False):
        if not previous:
            return False
        result = json.loads(previous.result_json or "{}")
        return (previous.status not in {"success", "error"}
                or previous.status == "success" and result.get("status") != "data_blocked" and not upgrade
                   and not _legacy_map_gap(result))

    # Canonical reads can be expensive. Never hold command admission while
    # assessing an old basis; re-read immutable identity and job state after.
    measured_job_id = previous.id if previous else None
    fixed_upgrade = _fixed_upgrade(db, head, previous)
    prior_result = json.loads(previous.result_json or "{}") if previous else {}
    prior_request = json.loads(previous.request_json or "{}") if previous else {}
    saved_probe = prior_result.get("recovery_probe") or prior_request.get("recovery_probe") or {}
    scope = saved_probe.get("scope") or {}
    # This provenance was recorded only after verifying the immutable proposal
    # and applying current_screening_observation. Older receipts materialize once.
    identical_head = (isinstance(scope, dict) and scope.get("contract") == FROZEN_SUPPORT_CONTRACT
                      and scope.get("head") == asdict(head))
    retired = JournalHttpError(422, "SCREENING_CONFIGURATION_RETIRED",
        "Historical evidence remains readable; run current research to create a new observation.")
    if identical_head and scope.get("supported") is False:
        raise retired
    known_scope = (identical_head and scope.get("supported") is True
                   and {"mode", "policy", "plan_ready", "technical_parameter_revision"} <= scope.keys())
    hint = _recovery_probe_hint(db, head, scope) if known_scope else None
    reused = bool(hint and saved_probe.get("hint") == hint and saved_probe.get("token"))
    if reused:
        readiness = saved_probe["token"]
    else:
        source = trade_journal.materialize_journal_head(db, head)
        if not current_screening_observation(source):
            if previous is not None and not terminal(previous):
                _remember_probe(db, previous, {"scope": _frozen_probe_scope(source, head, supported=False)})
            raise retired
        if terminal(previous, fixed_upgrade):
            return jobs.serialize_job(previous)
        verified_scope = _frozen_probe_scope(source, head)
        if not known_scope or scope != verified_scope:
            hint = _recovery_probe_hint(db, head, verified_scope)
        scope = verified_scope
        # The first worker always reads its frozen inputs. Only an actual
        # blocked result needs a second, comparable recovery token.
        defer_probe = previous is None and bool(hint) and not fixed_upgrade
        readiness = None if fixed_upgrade or defer_probe else _recovery_readiness(db, source)
    db.rollback()
    # Compare again after expensive work, in a fresh read transaction and
    # outside admission. Cached tokens already name a completed stable probe.
    changed = not reused and hint is not None and _recovery_probe_hint(db, head, scope) != hint
    db.rollback()
    with _command_lock:
        if _observation_head(db, creation_id) != head:
            raise JournalHttpError(409, "REVISION_CONFLICT", "Reload the observation before analysis.")
        previous = latest_analysis_job(db, creation_id)
        fixed_upgrade = fixed_upgrade and _fixed_upgrade(db, head, previous)
        if previous and (terminal(previous, fixed_upgrade) or previous.id != measured_job_id):
            return jobs.serialize_job(previous)
        # Do not attach a result to a generation that changed during the
        # canonical read. A new observation's first worker revalidates itself.
        if changed:
            if previous:
                return jobs.serialize_job(previous)
            hint = readiness = None
        probe = {"scope": scope, "hint": hint, "token": readiness} if hint and readiness else None
        write_interrupted = False
        interrupted_watch = False
        projection_failed = False
        if previous and not fixed_upgrade:
            result = json.loads(previous.result_json or "{}")
            prior_request = json.loads(previous.request_json or "{}")
            write_interrupted = _write_interrupted(previous)
            projection_failed = (
                previous.status == "error" and trade_journal.failed_direction_projection(previous.error_message)
                and prior_request.get("revision_id") == head.revision_id
                and prior_request.get("evidence_hash") == head.evidence_hash
                and prior_request.get("recovery_reason") != "DIRECTION_PROJECTION_REPAIRED"
            )
            # A frozen watch-only analysis returns without writing a proposal or
            # computing a readiness token. After an owned restart the same head
            # can therefore finish safely even with no new market inputs.
            interrupted_watch = (
                previous.status == "error" and previous.error_message == "Job interrupted by application restart."
                and not result and scope.get("plan_ready") is False
                and prior_request.get("revision_id") == head.revision_id
                and prior_request.get("evidence_hash") == head.evidence_hash
            )
            if not interrupted_watch and not projection_failed and (readiness is None or (not write_interrupted and
                    readiness == result.get("readiness_token", prior_request.get("readiness_token")))):
                if probe and not reused:
                    previous = _remember_probe(db, previous, probe)
                return jobs.serialize_job(previous)
        payload = {"creation_id": creation_id, "revision_id": head.revision_id, "evidence_hash": head.evidence_hash}
        if fixed_upgrade or prior_request.get("fixed_selection_reassessment") == head.evidence_hash:
            payload["fixed_selection_reassessment"] = head.evidence_hash
        if projection_failed:
            payload.update(recovery_of_job_id=previous.id, recovery_reason="DIRECTION_PROJECTION_REPAIRED")
        elif write_interrupted:
            payload.update(recovery_of_job_id=previous.id,
                recovery_reason=(result.get("reason_codes") or ["RESEARCH_JOURNAL_WRITE_BUSY"])[0])
        elif interrupted_watch:
            payload.update(recovery_of_job_id=previous.id, recovery_reason="RESTART_INTERRUPTED_WATCH_ANALYSIS")
        if readiness is not None:
            payload["readiness_token"] = readiness
        if probe:
            payload["recovery_probe"] = probe
        elif not previous and hint:
            payload["recovery_probe"] = {"scope": scope, "hint": hint}
        db.rollback()
        job, _ = jobs.enqueue_job(db, job_type=JOB_TYPE, target=creation_id, request=payload,
            progress_total=1, task=run_analysis, task_args=(payload,), dedupe_active=True,
            message="Qualified observation: bounded Price Map and entry/exit research.")
        return jobs.serialize_job(job)


_RECOVERY_SCAN_LIMIT = 4096


def _recovery_scan_end(db, after_id):
    # Bound JSON decoding even when an entire run of old jobs is ineligible.
    # A sparse global job sequence must not create empty ID-only windows.
    return (db.query(JobRun.id).filter(JobRun.job_type == JOB_TYPE, JobRun.id > after_id)
            .order_by(JobRun.id).offset(_RECOVERY_SCAN_LIMIT - 1).limit(1).scalar())


def _recovery_jobs(db, *, basis, after_id, limit, through_id=None):
    """A single ordered page, even when adjacent jobs contain invalid JSON."""
    from sqlalchemy import case, exists, func, literal, or_, select, true
    from sqlalchemy.orm import aliased
    from app.db.query_expressions import parsed_json_document
    from app.research.screening_contract import CLOSED_OBSERVATION_STATES, STRATEGY_ONLY_MAP_REASONS

    newer = aliased(JobRun)
    rows = db.query(JobRun).filter(
        JobRun.job_type == JOB_TYPE, JobRun.id > after_id,
        ~exists(select(newer.id).where(
            newer.job_type == JOB_TYPE, newer.target == JobRun.target, newer.id > JobRun.id,
        )),
    )
    if through_id is not None:
        # Newer attempts beyond this page still supersede earlier work.
        rows = rows.filter(JobRun.id <= through_id)
    raw = JobRun.result_json
    document = parsed_json_document(db, raw)
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB
        # Both possible matches require one of these exact ASCII strings.
        # Escaped spellings still take the full JSON path. Never qualify by text.
        possible = or_(func.strpos(raw, str(basis)) > 0, func.strpos(raw, '"data_blocked"') > 0,
                       func.strpos(raw, r"\u") > 0)
        # OFFSET 0 keeps PostgreSQL from inlining the validation and cast
        # at every field access. Unlike a materialized scan, LIMIT can stop early.
        decoded = (select(case((possible, document)).label("receipt"))
                   .correlate(JobRun).offset(0).lateral())
        rows = rows.join(decoded, true())
        value = decoded.c.receipt
        status = value["status"].astext
        price_status = value[("price_research", "status")].astext
        reviewed = value["map_review"].is_not(None)
        screening_date = value[("screening", "basis_date")].astext
        state = value[("screening", "state")].astext
        reasons = value[("price_research", "reason_codes")]
        strategy_only = ((func.jsonb_typeof(reasons) == "array") & (reasons != literal([], type_=JSONB))
                         & reasons.contained_by(literal(sorted(STRATEGY_ONLY_MAP_REASONS), type_=JSONB)))
    else:
        status = func.json_extract(document, "$.status")
        price_status = func.json_extract(document, "$.price_research.status")
        reviewed = func.json_type(document, "$.map_review").is_not(None)
        screening_date = func.json_extract(document, "$.screening.basis_date")
        state = func.json_extract(document, "$.screening.state")
        path = "$.price_research.reason_codes"
        codes = func.json_each(document, path).table_valued("type", "value")
        other_code = exists(select(1).select_from(codes).where(or_(
            codes.c.type != "text", codes.c.value.not_in(STRATEGY_ONLY_MAP_REASONS),
        )).correlate(JobRun))
        strategy_only = (func.json_array_length(document, path) > 0) & ~other_code
    # Only skip conclusively closed/strategy-only watches before LIMIT. Keep
    # mixed, missing and unknown reasons for the normal owner readiness check.
    open_watch = or_(state.is_(None), state.not_in(CLOSED_OBSERVATION_STATES))
    return rows.filter(or_(
        JobRun.status == "error",
        status == "data_blocked",
        (status == "watching") & (price_status == "data_unknown") & ~reviewed
        & (screening_date == str(basis)) & open_watch & ~func.coalesce(strategy_only, False),
    )).order_by(JobRun.id).limit(max(limit, 1)).populate_existing().all()


@_page_inputs()
def resume_ready_analyses(db, *, basis, after_id=0, limit=10, should_yield=None):
    """Rotate bounded existing jobs; only the command owner may enqueue recovery."""
    through_id = _recovery_scan_end(db, after_id)
    rows = _recovery_jobs(db, basis=basis, after_id=after_id, limit=limit, through_id=through_id)
    receipts, cursor, inspected, yielded = [], after_id, 0, False
    for row in rows:
        if should_yield and should_yield(inspected):
            yielded = True
            break
        cursor = row.id
        inspected += 1
        if row.status not in {"success", "error"}:
            continue
        try:
            try:
                prior = json.loads(row.result_json or "{}")
                request = json.loads(row.request_json or "{}")
            except (ValueError, TypeError):
                logging.getLogger(__name__).warning("Invalid recovery JSON on nomination job %s", row.id)
                continue
            if not isinstance(prior, dict) or not isinstance(request, dict):
                logging.getLogger(__name__).warning("Invalid recovery envelope on nomination job %s", row.id)
                continue
            if row.status == "success" and prior.get("status") == "watching" and not _legacy_map_gap(prior):
                continue
            head = _observation_head(db, row.target)
            if date.fromisoformat(head.basis) > basis:
                continue
            receipt = _admit_analysis(db, head, row)
        except JournalHttpError as exc:
            if exc.code in {"OBSERVATION_NOT_FOUND", "OBSERVATION_REQUIRED", "RESEARCH_SCREEN_EXPIRED",
                                   "SCREENING_CONFIGURATION_RETIRED", "REVISION_CONFLICT"}:
                continue
            raise
        if receipt["id"] != row.id:
            receipts.append(receipt["id"])
    if not yielded and len(rows) < max(limit, 1) and through_id is not None:
        # Exhausted this slice, not the ledger. A full or interrupted page
        # must resume immediately after its last inspected candidate instead.
        cursor, yielded = through_id, True
    elif not rows:
        cursor = 0
    return {"after_id": cursor, "job_ids": list(dict.fromkeys(receipts)),
            "inspected": inspected, "yielded": yielded}


def analyze(db, payload):
    source = _observation(db, payload["creation_id"])
    if source.evidence_hash != payload["evidence_hash"]:
        raise JournalHttpError(409, "OBSERVATION_CHANGED", "The frozen observation evidence changed.")
    if not current_screening_observation(source):
        return {"observation_source": payload, "stock_id": source.symbol, "execution_ready": False,
            "provider_calls": 0, "proposal_refs": [], "status": "retired",
            "stage": "frozen_observation", "reason_codes": ["SCREENING_CONFIGURATION_RETIRED"]}
    return _analyze_screening(db, source, payload)


def _pause_nomination(db, state=None):
    from app.jobs.cooperative import checkpoint_after_transaction, current_job_stop
    from app.jobs.resumption import period_binding

    token = current_job_stop.get()
    if not token or token.task_identity != (__name__, "run_analysis") or not token.requested.is_set():
        return
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("NOMINATION_HANDOFF_PENDING_WRITES")
    # Only called after the read phase or a committed observation. No child
    # is assumed accepted until enqueue_analysis has returned its receipt.
    db.rollback()
    if state is not None:
        # Bind exactly the JSON form that JobService will persist, including
        # any repair receipt that preceded this reevaluation.
        state = json.loads(jobs._to_json(state))
    checkpoint_after_transaction(db, {
        "safe_point": "tw_nomination_handoff", "job_id": token.job_id, "state": state,
        "binding": period_binding(token.task_identity, (token.task_args, state)),
    })


def _handoff_successors(db, result, state):
    refs, ids = state["successor_refs"], state["analysis_jobs"]
    for ref in refs[len(ids):]:
        try:
            child = enqueue_analysis(db, ref["creation_id"], ref["revision_id"])
        except jobs.JobAdmissionClosed:
            if "input_repair" in result:
                state["input_repair"] = result["input_repair"]
            _pause_nomination(db, state)
            raise
        ids.append(child["id"])
    return {**result, "status": "data_blocked" if state["blocked"] else "superseded",
            "stage": "source_reevaluated",
            "reason_codes": ["SCREENING_FROZEN_INPUT_CHANGED", *state["missing"]],
            "incomplete_families": state["blocked"], "successor_refs": refs, "analysis_jobs": ids}


def _read_nomination_score(publication, options):
    from app.jobs.postgres_readers import snapshot_session
    with snapshot_session(publication) as db:
        return observation_screening._evaluate_screening(db, **options)


def _nomination_score(db, **options):
    from app.jobs.postgres_readers import research_readers
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.market.technical_parameters import get_technical_analysis_parameters

    token = jobs.current_job_stop.get()
    if (token and token.task_identity == (__name__, "run_analysis") and not token.requested.is_set()
            and not db.in_transaction() and db.get_bind().dialect.name == "postgresql"):
        value = research_readers.read(_read_nomination_score, options)
        if value is not None:
            symbol = options["stock_id"]
            valid = (value.get("stock_id") == symbol and value.get("basis_date") == str(options["basis"])
                     and value.get("settings_revision") == options["policy"].revision
                     and value.get("technical_parameter_revision") == get_technical_analysis_parameters().revision
                     == options["parameters"].revision
                     and value.get("input_revision") == read_input_revisions(db, [symbol]).get(symbol, 0)
                     and value.get("external_revision") == read_price_map_external_revision())
            db.rollback()
            if valid:
                return value
    return observation_screening._evaluate_screening(db, **options)


def _analyze_screening(db, source, payload):
    import json
    from app.research.screening_frozen_settings import observation_policy
    from app.market.technical_parameters import get_technical_analysis_parameters
    signal = source.strategy.screening
    result = {"observation_source": payload, "stock_id": source.symbol,
              "screening": signal.model_dump(mode="json"), "execution_ready": False,
              "provider_calls": 0, "proposal_refs": []}
    token = jobs.current_job_stop.get()
    checkpoint = (token.resume_checkpoint if token else None) or {}
    if checkpoint.get("safe_point") == "tw_nomination_handoff" and checkpoint["state"] is not None:
        state = checkpoint["state"]
        if "input_repair" in state:
            result["input_repair"] = state["input_repair"]
        if not observation_policy(source).automatic_analysis:
            raise ValueError("NOMINATION_HANDOFF_POLICY_CHANGED")
        for i, ref in enumerate(state["successor_refs"]):
            child = _observation(db, ref["creation_id"])
            if (child.symbol != source.symbol or child.evidence.as_of_trade_date != source.evidence.as_of_trade_date
                    or child.revision_id != ref["revision_id"]):
                raise ValueError("NOMINATION_HANDOFF_CHILD_CHANGED")
            if i < len(state["analysis_jobs"]):
                receipt = db.get(JobRun, state["analysis_jobs"][i])
                if (not receipt or receipt.job_type != JOB_TYPE or receipt.target != child.creation_id
                        or json.loads(receipt.request_json or "{}").get("evidence_hash") != child.evidence_hash):
                    raise ValueError("NOMINATION_HANDOFF_RECEIPT_CHANGED")
        return _handoff_successors(db, result, state)
    input_gap = _watch_demand(signal) == "input_unresolved"
    if not signal.plan_ready and not input_gap:
        db.rollback()
        if _needs_watch_map(signal):
            from app.research.observation_summary import published_maps
            frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
            cutoff, mode = _research_cutoff(source, frozen)
            basis = source.evidence.as_of_trade_date
            if mode == "current_basis":
                production = produce_taiwan_price_map_snapshots(stock_ids=(source.symbol,), timeframes=("daily",),
                    allow_historical_repair=True)
                result["price_map_production"] = production
                cutoff = utc_now()
                current = published_maps(db, [source.symbol], cutoff, verify_dependencies=True).get(source.symbol)
                review = current if current and current["basis_date"] == str(basis) else None
            else:
                reconstructed = reconstruct_tw_price_map(db, source.symbol, basis, cutoff, get_technical_analysis_parameters())
                review = dict(basis_date=str(basis), revision=reconstructed.payload.get("basis_revision"),
                    status=reconstructed.status, usable=bool(reconstructed.payload.get("decision_usable")))
            result["map_review"] = {"scope": mode, "checked_at": cutoff.isoformat(), "publication": review}
            if not review or not review["usable"]:
                return {**result, "status": "data_blocked", "stage": "observation_price_map",
                        "reason_codes": ["PRICE_MAP_NOT_READY", *signal.reason_codes]}
        return {**result, "status": "watching", "reason_codes": list(signal.reason_codes), "stage": "signal_observation",
            **({"price_research": signal.price_research.model_dump(mode="json")} if signal.price_research else {})}
    frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
    policy = observation_policy(source)
    parameters = get_technical_analysis_parameters()
    basis = source.evidence.as_of_trade_date
    cutoff, research_mode = _research_cutoff(source, frozen)
    context = frozen.get("research_evaluation_context") or {}
    db.rollback()
    if input_gap:
        from app.config import settings
        from app.jobs.taiwan_historical_input_repair import admit_taiwan_historical_input_repair
        from app.market.price_map_snapshot_repository import read_input_revisions
        generation = read_input_revisions(db, [source.symbol]).get(source.symbol, 0)
        repair = admit_taiwan_historical_input_repair(db, stock_id=source.symbol, basis=basis,
            input_revision=generation, now=utc_now(), repair_scope="screening_daily",
            operation_budget=settings.taiwan_mid_swing_history_external_calls,
            research_mode=research_mode, knowledge_cutoff=cutoff if research_mode == "point_in_time" else None,
            allow_submit=research_mode != "point_in_time", frozen_policy=frozen["settings"])
        result["input_repair"] = repair
        db.rollback()
        if research_mode != "point_in_time":
            cutoff = utc_now()
    assessment = _nomination_score(db, stock_id=source.symbol, basis=basis,
        cutoff=cutoff, parameters=parameters, policy=policy, inputs_only=True, prior_assessment=frozen, research_mode=research_mode)
    db.rollback()
    if not assessment["decision_usable"]:
        return {**result, "status": "data_blocked", "reason_codes": assessment.get("missing") or ["SCREENING_INPUT_UNUSABLE"]}
    if frozen.get("dependency_fingerprint"):
        same_inputs = assessment.get("dependency_fingerprint") == frozen["dependency_fingerprint"]
    else:
        same_inputs = all(assessment.get(key) == frozen.get(key) for key in
                          ("technical_revisions", "input_revision", "external_revision"))
    parameter_match = parameters.revision == frozen["technical_parameter_revision"]
    latest = None
    if input_gap or not same_inputs or not parameter_match:
        from app.jobs.tw_fixed_research import attach_plan_successors
        fixed_parent = fixed_plan_attached(db, basis=basis, stock_id=source.symbol, creation_id=source.creation_id,
                                         evidence_hash=source.evidence_hash)
        successor_mode = "point_in_time" if research_mode == "point_in_time" else "historical_reconstruction"
        db.rollback()  # Release the fixed-parent lookup before the independent projection.
        latest = _nomination_score(db, stock_id=source.symbol, basis=basis, cutoff=cutoff,
            parameters=parameters, policy=policy, research_mode=successor_mode)
        latest["research_evaluation_context"] = {**context, "mode": successor_mode,
            "basis_trade_date": basis.isoformat(), "knowledge_cutoff": cutoff.isoformat(),
            "settings_revision": policy.revision, "supersedes_observation": payload}
        if fixed_parent:
            latest["research_evaluation_context"]["selection_scope"] = "fixed_postclose"
        # A qualified reconstruction can match the original immutable observation
        # even when the live publication was replaced. In that case its plan is
        # still owed; deduplicating the observation is not a watching outcome.
        if (latest.get("decision_usable") and frozen.get("dependency_fingerprint")
                and latest["dependency_fingerprint"] == frozen["dependency_fingerprint"]
                and parameter_match):
            if input_gap:
                return {**result, "status": "data_blocked", "stage": "screening_inputs",
                        "reason_codes": list(signal.price_research.reason_codes)}
            assessment, research_mode = latest, successor_mode
            latest = None
    if latest is not None:
        _pause_nomination(db)
        blocked = observation_screening.incomplete_families(latest)
        saved = observation_screening.save_observation(db, stock_id=source.symbol, basis=basis, cutoff=cutoff,
            assessment=latest) if latest.get("decision_usable") else {"candidates": []}
        refs = [row["proposal"]["proposal"] for row in saved["candidates"] if row.get("proposal")]
        successors = [{"creation_id": row["creation_id"], "revision_id": row["revision_id"]}
                      for row in refs if row["creation_id"] != source.creation_id]
        if fixed_parent and successors:
            attach_plan_successors(db, key=(basis, source.symbol), parent=source.creation_id,
                                   evidence_hash=source.evidence_hash, refs=successors)
        if successors and policy.automatic_analysis:
            return _handoff_successors(db, result, {
                "successor_refs": successors, "analysis_jobs": [], "blocked": blocked,
                "missing": list(latest.get("missing", ())),
            })
        return {**result, "status": "data_blocked" if blocked or not latest["decision_usable"] else
                "superseded" if successors else "watching", "stage": "source_reevaluated",
                "reason_codes": ["SCREENING_FROZEN_INPUT_CHANGED", *latest.get("missing", ())],
                "incomplete_families": blocked, "successor_refs": successors, "analysis_jobs": []}
    historical_map = None
    if research_mode != "current_basis":
        historical_map = reconstruct_tw_price_map(db, source.symbol, basis, cutoff, parameters)
        result["price_map_production"] = {"scope": "historical_reconstruction", "basis": str(basis),
            "knowledge_cutoff": cutoff.isoformat(), "computed_at": historical_map.computed_at.isoformat(),
            "basis_revision": historical_map.payload.get("basis_revision"), "status": historical_map.status}
        db.rollback()
    else:
        production = produce_taiwan_price_map_snapshots(stock_ids=(source.symbol,), timeframes=("daily",),
            batch_size=1, time_budget_seconds=45, allow_historical_repair=False)
        result["price_map_production"] = production
        if production.get("failed") or production.get("pending_timeframes") or production.get("status") == "migration_required":
            return {**result, "status": "data_blocked", "reason_codes": ["PRICE_MAP_NOT_READY"]}
        cutoff = utc_now()  # current snapshot was published after acquisition began
    config = policy.screening.plan
    request = StockNomination(stock_ids=(source.symbol,), direction="long" if signal.direction == 1 else "short",
        as_of_trade_date=basis, requested_at=cutoff, nomination_origin="OMI_SCREEN",
        strategy_profile="multi_strategy", horizon_sessions=config.holding_sessions,
        entry_validity_sessions=config.entry_validity_sessions,
        risk=SwingRiskBudget(risk_budget_twd=config.risk_budget_twd, lot_size=config.lot_size,
            max_notional_twd=config.max_notional_twd))
    prepared = PreparedObservationInputs(source.creation_id, frozen.get("dependency_fingerprint", ""),
        assessment["input_revision"], assessment["external_revision"], historical_map)
    nomination = create_nominations(db, request, automatic=True, observation_source=payload, prepared_inputs=prepared,
        discovery_context={"scope": "three_family_observation", "observation": payload})
    rows = nomination["scenarios"]
    if signal.reversal_evidence is not None or signal.right_trend is not None or signal.consolidation is not None:
        result["price_research"] = next((row["price_research"] for row in rows if row.get("price_research")), None)
    result["research_warnings"] = list(dict.fromkeys(w for row in rows for w in row.get("research_warnings", ())))
    result["proposal_refs"] = [{key: row["proposal"]["proposal"][key] for key in ("creation_id", "revision_id")}
        for row in rows if row.get("proposal") and (row.get("decision_usable") is True or row.get("research_plan_available") is True)]
    result["historical_refs"] = [row["historical_ref"] for row in rows if row.get("historical_ref")]
    result["reason_codes"] = sorted({code for row in rows for code in row["reason_codes"]})
    result["status"] = "nominated" if result["proposal_refs"] else "historical_research" if result["historical_refs"] else "watching" if rows and all(
        row.get("research_outcome") == "valid_no_setup" for row in rows) else "data_blocked"
    result["stage"] = "entry_exit_structure"
    return result


def run_analysis(job_id, payload):
    def worker(db, progress):
        db.rollback()  # End JobService's post-start read transaction.
        binding = {key: payload[key] for key in ("creation_id", "evidence_hash")}
        try:
            result = analyze(db, binding)
        except Exception as error:
            if isinstance(error, ValueError) and str(error) in {"SCREENING_INPUT_CHANGED_BEFORE_PLAN", "OBSERVATION_INPUT_REVISION_CHANGED"}:
                reason = "SCREENING_INPUT_CHANGED_DURING_NOMINATION"
            elif trade_journal.write_contention(error):
                reason = "RESEARCH_JOURNAL_WRITE_BUSY"
            else:
                raise
            db.rollback()
            raise jobs.JobExecutionError(str(error), result={
                "status": "recovery_pending", "observation_source": binding,
                "reason_codes": [reason], "proposal_refs": [],
                "next_action": "RESUME_FROZEN_OBSERVATION", "execution_ready": False,
            }) from error
        if "readiness_token" in payload:
            result["readiness_token"] = payload["readiness_token"]
        elif result.get("status") == "data_blocked" and (probe := payload.get("recovery_probe")):
            # Never attach today's measurement to a previously blocked read
            # if the version, inputs or scope changed during analysis.
            db.rollback()
            head = _observation_head(db, binding["creation_id"])
            if asdict(head) == probe["scope"]["head"] and _recovery_probe_hint(db, head, probe["scope"]) == probe["hint"]:
                source = trade_journal.materialize_journal_head(db, head)
                token = _recovery_readiness(db, source)
                db.rollback()
                if (token and _recovery_probe_hint(db, head, probe["scope"]) == probe["hint"]
                        and _observation_head(db, binding["creation_id"]) == head):
                    result.update(readiness_token=token, recovery_probe={**probe, "token": token})
            db.rollback()
        progress(current=1, total=1, message=result["status"])
        return result
    jobs.run_tracked_job(job_id, worker)
