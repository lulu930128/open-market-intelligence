"""One cache-only entry/exit analysis per qualified observation, through JobService."""
from threading import Lock
import json
from datetime import datetime, time, timezone

from app.db.models import JobRun, utc_now
from app.jobs import service as jobs
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
from app.market.tw_swing_screening import SwingRiskBudget
from app.research import trade_journal, observation_screening
from app.research.stock_nomination import StockNomination, create_nominations
from app.research.trade_journal_http_service import JournalHttpError
from app.research.screening_contract import QUALITY_POLICIES, current_screening_observation

JOB_TYPE = "tw.program_nomination"
_command_lock = Lock()
MAX_QUALITY_ANALYSIS_ATTEMPTS = 3


def _write_interrupted(job):
    result = json.loads(job.result_json or "{}")
    # Legacy JobRun retained only the SQLAlchemy error string. Match that exact
    # failed Journal write; arbitrary OperationalError is not retry permission.
    error = job.error_message or ""
    return job.status == "error" and (result.get("reason_codes") == ["RESEARCH_JOURNAL_WRITE_BUSY"]
        or error.startswith("(sqlite3.OperationalError) database is locked\n")
        and "INSERT INTO research_trade_proposal_version" in error)


def _recovery_readiness(db, source):
    """Metadata-only dependency token. Changed frozen inputs need a new observation."""
    from app.research.trade_proposal import content_hash
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision, read_price_map_snapshots
    signal = source.strategy.screening
    if signal is None or signal.policy not in QUALITY_POLICIES or not signal.plan_ready:
        return None
    frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
    if (read_input_revisions(db, [source.symbol]).get(source.symbol, 0) != frozen["input_revision"]
            or read_price_map_external_revision() != frozen["external_revision"]
            or get_technical_analysis_parameters().revision != frozen["technical_parameter_revision"]):
        return None
    row = read_price_map_snapshots(db, [source.symbol], "daily", include_payload=False).get(source.symbol)
    return content_hash([getattr(row, key) if row is not None and key != "published_at" else
        str(row.published_at) if row is not None else None for key in (
            "input_revision", "parameter_revision", "corporate_revision", "methodology_version", "status", "published_at")])


def _observation(db, creation_id):
    versions = trade_journal.list_versions(db, creation_id=creation_id, as_of=utc_now())
    source = versions[-1] if versions else None
    if source is None or source.deleted_at is not None:
        raise JournalHttpError(404, "OBSERVATION_NOT_FOUND", "The observation is unavailable.")
    if source.contract_version != "research.observation.v1":
        raise JournalHttpError(422, "OBSERVATION_REQUIRED", "Only a qualified observation can enter program analysis.")
    return source


def read_analysis(db, creation_id):
    _observation(db, creation_id)
    row = latest_analysis_job(db, creation_id)
    return jobs.serialize_job(row) if row else None


def latest_analysis_job(db, creation_id):
    return db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == creation_id).order_by(JobRun.id.desc()).first()


def analysis_outcome(db, creation_id):
    job = latest_analysis_job(db, creation_id)
    if not job:
        return None
    result = json.loads(job.result_json or "{}")
    return {"id": job.id, "job_status": job.status, "status": result.get("status"), "error": job.error_message,
        "reason_codes": result.get("reason_codes", []), "proposal_refs": result.get("proposal_refs", [])}


def enqueue_analysis(db, creation_id, expected_revision_id):
    with _command_lock:
        source = _observation(db, creation_id)
        if source.revision_id != expected_revision_id:
            raise JournalHttpError(409, "REVISION_CONFLICT", "Reload the observation before analysis.")
        if not current_screening_observation(source):
            raise JournalHttpError(422, "SCREENING_CONFIGURATION_RETIRED", "Historical evidence remains readable; run current research to create a new observation.")
        # Substantive no-setup results are not timer retries.
        previous = latest_analysis_job(db, creation_id)
        readiness = None
        write_interrupted = False
        if previous:
            result = json.loads(previous.result_json or "{}")
            prior_request = json.loads(previous.request_json or "{}")
            if (previous.status in jobs.ACTIVE_STATUSES
                    or previous.status == "success" and result.get("status") != "data_blocked"
                    or previous.status not in {"success", "error"}):
                return jobs.serialize_job(previous)
            readiness = _recovery_readiness(db, source)
            write_interrupted = _write_interrupted(previous)
            attempts = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == creation_id).all()
            if (readiness is None or not write_interrupted and (
                    readiness == result.get("readiness_token", prior_request.get("readiness_token"))
                    or sum(not _write_interrupted(row) for row in attempts) >= MAX_QUALITY_ANALYSIS_ATTEMPTS)):
                return jobs.serialize_job(previous)
        payload = {"creation_id": creation_id, "evidence_hash": source.evidence_hash}
        if write_interrupted:
            payload.update(recovery_of_job_id=previous.id, recovery_reason="RESEARCH_JOURNAL_WRITE_BUSY")
        readiness = readiness or _recovery_readiness(db, source)
        if readiness is not None:
            payload["readiness_token"] = readiness
        db.rollback()
        job, _ = jobs.enqueue_job(db, job_type=JOB_TYPE, target=creation_id, request=payload,
            progress_total=1, task=run_analysis, task_args=(payload,), dedupe_active=True,
            message="Qualified observation: bounded Price Map and entry/exit research.")
        return jobs.serialize_job(job)


def resume_ready_analyses(db, *, basis, after_id=0, limit=10):
    """Rotate bounded existing jobs; only the command owner may enqueue recovery."""
    rows = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.id > after_id,
        JobRun.created_at >= datetime.combine(basis, time.min, timezone.utc)).order_by(JobRun.id).limit(min(max(limit, 1), 10)).all()
    receipts, cursor = [], after_id
    for row in rows:
        cursor = row.id
        if row.status not in {"success", "error"}:
            continue
        versions = trade_journal.list_versions(db, creation_id=row.target, as_of=utc_now())
        source = versions[-1] if versions else None
        if source is None or source.deleted_at is not None or source.evidence.as_of_trade_date != basis:
            continue
        if not current_screening_observation(source):
            continue
        receipt = enqueue_analysis(db, source.creation_id, source.revision_id)
        if receipt["id"] != row.id:
            receipts.append(receipt["id"])
    return {"after_id": cursor if rows else 0, "job_ids": list(dict.fromkeys(receipts)), "inspected": len(rows)}


def analyze(db, payload):
    source = _observation(db, payload["creation_id"])
    if source.evidence_hash != payload["evidence_hash"]:
        raise JournalHttpError(409, "OBSERVATION_CHANGED", "The frozen observation evidence changed.")
    if not current_screening_observation(source):
        return {"observation_source": payload, "stock_id": source.symbol, "execution_ready": False,
            "provider_calls": 0, "proposal_refs": [], "status": "retired",
            "stage": "frozen_observation", "reason_codes": ["SCREENING_CONFIGURATION_RETIRED"]}
    return _analyze_screening(db, source, payload)


def _analyze_screening(db, source, payload):
    import json
    from app.research.observation_screening import _evaluate_screening
    from app.research.screening_frozen_settings import observation_policy
    from app.market.technical_parameters import get_technical_analysis_parameters
    signal = source.strategy.screening
    result = {"observation_source": payload, "stock_id": source.symbol,
              "screening": signal.model_dump(mode="json"), "execution_ready": False,
              "provider_calls": 0, "proposal_refs": []}
    if not signal.plan_ready:
        db.rollback()
        return {**result, "status": "watching", "reason_codes": list(signal.reason_codes), "stage": "signal_observation",
            **({"price_research": signal.price_research.model_dump(mode="json")} if signal.price_research else {})}
    frozen = json.loads(source.evidence.items[0].snapshot_json)["observation"]
    policy = observation_policy(source)
    parameters = get_technical_analysis_parameters()
    if parameters.revision != frozen["technical_parameter_revision"]:
        db.rollback()
        return {**result, "status": "data_blocked", "reason_codes": ["SCREENING_PARAMETER_REVISION_CHANGED"]}
    db.rollback()
    assessment = _evaluate_screening(db, stock_id=source.symbol, basis=source.evidence.as_of_trade_date,
        cutoff=utc_now(), parameters=parameters, policy=policy, inputs_only=True)
    db.rollback()
    if (not assessment["decision_usable"] or assessment["technical_revisions"] != frozen["technical_revisions"]
            or assessment["input_revision"] != frozen["input_revision"]
            or assessment["external_revision"] != frozen["external_revision"]):
        return {**result, "status": "data_blocked", "reason_codes": ["SCREENING_FROZEN_INPUT_CHANGED"]}
    production = produce_taiwan_price_map_snapshots(stock_ids=(source.symbol,), timeframes=("daily",),
        batch_size=1, time_budget_seconds=45, allow_historical_repair=False)
    result["price_map_production"] = production
    if production.get("failed") or production.get("pending_timeframes") or production.get("status") == "migration_required":
        return {**result, "status": "data_blocked", "reason_codes": ["PRICE_MAP_NOT_READY"]}
    config = policy.screening.plan
    request = StockNomination(stock_ids=(source.symbol,), direction="long" if signal.direction == 1 else "short",
        as_of_trade_date=source.evidence.as_of_trade_date, requested_at=utc_now(), nomination_origin="OMI_SCREEN",
        strategy_profile="multi_strategy", horizon_sessions=config.holding_sessions,
        entry_validity_sessions=config.entry_validity_sessions,
        risk=SwingRiskBudget(risk_budget_twd=config.risk_budget_twd, lot_size=config.lot_size,
            max_notional_twd=config.max_notional_twd))
    nomination = create_nominations(db, request, automatic=True, observation_source=payload,
        discovery_context={"scope": "three_family_observation", "observation": payload})
    rows = nomination["scenarios"]
    if signal.reversal_evidence is not None or signal.right_trend is not None or signal.consolidation is not None:
        result["price_research"] = next((row["price_research"] for row in rows if row.get("price_research")), None)
    result["proposal_refs"] = [{key: row["proposal"]["proposal"][key] for key in ("creation_id", "revision_id")}
        for row in rows if row.get("proposal") and row.get("decision_usable") is True]
    result["reason_codes"] = sorted({code for row in rows for code in row["reason_codes"]})
    result["status"] = "nominated" if result["proposal_refs"] else "watching" if rows and all(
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
            if not trade_journal.write_contention(error):
                raise
            db.rollback()
            raise jobs.JobExecutionError(str(error), result={
                "status": "recovery_pending", "observation_source": binding,
                "reason_codes": ["RESEARCH_JOURNAL_WRITE_BUSY"], "proposal_refs": [],
                "next_action": "RESUME_FROZEN_OBSERVATION", "execution_ready": False,
            }) from error
        if "readiness_token" in payload:
            result["readiness_token"] = _recovery_readiness(db, _observation(db, payload["creation_id"])) or payload["readiness_token"]
        progress(current=1, total=1, message=result["status"])
        return result
    jobs.run_tracked_job(job_id, worker)
