"""Detailed US research for one frozen observation; no external acquisition."""
from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from app.db.models import JobRun, utc_now
from app.jobs import service as jobs
from app.research import trade_journal
from app.research.trade_journal_http_service import JournalHttpError
from app.research.trade_proposal import EvidenceItem, PaperCosts, ProposalEvidence, canonical_json, content_hash
from app.us_market import observation_research
from app.us_market.price_map import build_price_map, entry_exit_strategy

JOB_TYPE = "us.program_nomination"
_lock = Lock()


def _observation(db, creation_id):
    versions = trade_journal.list_versions(db, creation_id=creation_id, as_of=utc_now())
    source = versions[-1] if versions else None
    if source is None or source.deleted_at is not None:
        raise JournalHttpError(404, "OBSERVATION_NOT_FOUND", "The observation is unavailable.")
    if source.market != "US" or source.contract_version != "research.observation.v1":
        raise JournalHttpError(422, "US_OBSERVATION_REQUIRED", "US technical observation required.")
    return source


def read_analysis(db, creation_id):
    _observation(db, creation_id)
    row = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == creation_id).order_by(JobRun.id.desc()).first()
    return jobs.serialize_job(row) if row else None


def enqueue_analysis(db, creation_id, expected_revision_id):
    with _lock:
        source = _observation(db, creation_id)
        if source.revision_id != expected_revision_id:
            raise JournalHttpError(409, "REVISION_CONFLICT", "Reload the observation before analysis.")
        previous = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE, JobRun.target == creation_id).order_by(JobRun.id.desc()).first()
        if previous:
            return jobs.serialize_job(previous)
        payload = {"creation_id": creation_id, "evidence_hash": source.evidence_hash}
        db.rollback()
        job, _ = jobs.enqueue_job(db, job_type=JOB_TYPE, target=creation_id, request=payload,
            progress_total=1, task=run_analysis, task_args=(payload,), dedupe_active=True,
            message="US observation: completed daily/weekly Price Map entry and exit analysis.")
        return jobs.serialize_job(job)


def analyze(db, payload):
    source = _observation(db, payload["creation_id"])
    if source.evidence_hash != payload["evidence_hash"]:
        raise JournalHttpError(409, "OBSERVATION_CHANGED", "Observation evidence changed.")
    basis, direction = source.evidence.as_of_trade_date, "long" if source.strategy.direction == 1 else "short"
    db.rollback()
    cutoff = utc_now()
    assessment = observation_research.evaluate_observation(db, symbol=source.symbol, basis=basis, cutoff=cutoff)
    result = {"observation_source": payload, "stock_id": source.symbol, "direction": direction,
              "execution_ready": False, "provider_calls": 0, "proposal_refs": []}
    if direction not in assessment["qualified_directions"]:
        return {**result, "status": "rejected" if assessment["decision_usable"] else "data_blocked",
            "reason_codes": assessment["missing"] or ["TECHNICAL_SCORE_BELOW_THRESHOLD"]}
    price_map = build_price_map(assessment)
    try:
        strategy, levels = entry_exit_strategy(price_map, direction=direction)
    except ValueError as exc:
        return {**result, "status": "rejected" if price_map["status"] == "ready" else "data_blocked",
                "price_map": price_map, "reason_codes": [str(exc)]}
    now = utc_now()
    identity = str(uuid5(NAMESPACE_URL, canonical_json([JOB_TYPE, source.creation_id, source.evidence_hash])))
    existing = trade_journal.list_versions(db, creation_id=identity, as_of=now)
    if existing:
        version = existing[-1]
    else:
        snapshot = {"request": {"market": "US", "nomination_origin": "PROGRAM_NOMINATION"},
            "assessment": {"status": "qualified"}, "observation_source": payload, "observation": assessment,
            "price_map": price_map, "selected_levels": levels}
        evidence = ProposalEvidence(market="US", as_of_trade_date=basis, cutoff=cutoff,
            price_basis="completed_reference_adjusted", items=(EvidenceItem(source_ref=observation_research.SOURCE,
            source_available_at=cutoff, received_at=cutoff, data_revision=content_hash(snapshot), snapshot_json=canonical_json(snapshot)),))
        version = trade_journal.create_proposal(db, market="US", symbol=source.symbol, evidence=evidence,
            strategy=strategy, costs=PaperCosts(version="us.research.costs.unknown.v1"), effective_at=now, now=now,
            change_reason="Qualified US Price Map entry/exit research.", creation_id=identity,
            horizon_sessions=10, workflow_origin="PROGRAM_NOMINATION")
    db.commit()
    return {**result, "status": "nominated", "reason_codes": [], "price_map": price_map,
            "proposal_refs": [] if version.deleted_at else [{"creation_id": version.creation_id}]}


def run_analysis(job_id, payload):
    jobs.run_tracked_job(job_id, lambda db, progress: analyze(db, payload))


def analyze_inline(db, creation_id, expected_revision_id):
    """The scan owns this child synchronously; it never waits on its own queue."""
    with _lock:
        source = _observation(db, creation_id)
        if source.revision_id != expected_revision_id:
            raise JournalHttpError(409, "REVISION_CONFLICT", "Observation changed before analysis.")
        previous = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
            JobRun.target == creation_id).order_by(JobRun.id.desc()).first()
        if previous:
            return jobs.serialize_job(previous)
        payload = {"creation_id": creation_id, "evidence_hash": source.evidence_hash}
        db.rollback()
        job = jobs.create_job(db, job_type=JOB_TYPE, target=creation_id, request=payload)
        job_id = job.id
        jobs.start_job(db, job_id)
    try:
        result = analyze(db, payload)
        row = jobs.complete_job(db, job_id, result=result)
    except Exception as exc:
        row = jobs.fail_job(db, job_id, error_message=str(exc), result={
            "status": "data_blocked", "observation_source": payload, "reason_codes": [str(exc)]})
    return jobs.serialize_job(row)
