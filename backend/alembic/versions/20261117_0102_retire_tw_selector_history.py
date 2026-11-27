"""Precisely purge retired TW selector research; never touch broker/account ledgers.

The Journal Owner's immutable triggers are restored inside the same transaction.
Volume events, current evidence, independent Mid-Swing, US and manual orders survive.
"""
from collections import Counter, defaultdict
import json

from alembic import op
import sqlalchemy as sa

revision = "20261117_0102"
down_revision = "20261106_0101"
branch_labels = None
depends_on = None
JOURNAL = "research_trade_proposal_version"
CANDIDATES = "research_candidate_revision"
PENDING = "research_candidate_pending_revision"
CURRENT = {"reversal": ("reversal_evidence", "tw.left_reversal.v1"),
           "trend": ("right_trend", "tw.right_preparation.v1"),
           "range": ("consolidation", "tw.consolidation.v1")}
POLICIES = {"tw.screening.three_families.v1", "tw.screening.three_families.v2", "tw.screening.research_directions.v3"}


def retired_reason(value):
    if value.get("market", "TW") != "TW":
        return None
    strategy = value.get("strategy") or {}
    signal = strategy.get("screening") or {}
    if signal.get("family") == "volume":
        return None  # The independent volume event was retained, not superseded.
    if signal.get("policy") in POLICIES and signal.get("family") in CURRENT:
        field, version = CURRENT[signal["family"]]
        if (signal.get(field) or {}).get("version") != version:
            return "superseded_" + signal["family"]
    if strategy.get("version") == "tw.research.observation.v1":
        return "tw_factor_score_observation"
    if strategy.get("version") == "tw.nomination.zone_rebound.v1":
        return "tw_daily_zone_selector"
    return None


def snapshots(value):
    return [json.loads(item["snapshot_json"]) for item in value.get("evidence", {}).get("items", ())]


def cleanup_plan(connection):
    """Read-only exact matching; no date cutoff or broad deletion heuristic."""
    tables = set(sa.inspect(connection).get_table_names())
    rows = [dict(row) for row in connection.execute(sa.text(f"SELECT * FROM {JOURNAL}")).mappings()]
    chains = defaultdict(list)
    for row in rows:
        row["value"] = json.loads(row["payload_json"])
        chains[row["creation_id"]].append(row)
    retired, reasons = set(), {}
    for identity, chain in chains.items():
        matches = [retired_reason(row["value"]) for row in chain]
        if any(matches):
            if not all(matches):
                raise ValueError("MIXED_CURRENT_AND_RETIRED_RESEARCH_CHAIN:" + identity)
            retired.add(identity)
            reasons[identity] = matches[-1]
    # A program plan derived from a retired score is part of that research chain;
    # explicit independent Mid-Swing has no such observation_source.
    for identity, chain in chains.items():
        if identity in retired:
            continue
        linked = [snapshot.get("observation_source", {}).get("creation_id")
            for row in chain for snapshot in snapshots(row["value"]) if isinstance(snapshot, dict)]
        if set(linked) & retired and all(row["value"].get("market", "TW") == "TW"
                and row["value"].get("strategy", {}).get("version") == "tw.nomination.mid_swing.v1"
                and not row["value"].get("strategy", {}).get("screening") for row in chain):
            retired.add(identity)
            reasons[identity] = "retired_observation_program_plan"
    selected = [row for row in rows if row["creation_id"] in retired]
    revisions = {row["revision_id"] for row in selected}
    # Candidate rows are research only unless they carry a native/manual order link.
    candidates = [dict(r) for r in connection.execute(sa.text(f"SELECT * FROM {CANDIDATES}")).mappings()] if CANDIDATES in tables else []
    pending = [dict(r) for r in connection.execute(sa.text(f"SELECT * FROM {PENDING}")).mappings()] if PENDING in tables else []
    protected = set()
    for row in pending:
        value = json.loads(row["payload"])
        if value.get("state") in {"SELECTING", "SELECTED", "SELECTION_UNKNOWN"} or any(value.get(k)
                for k in ("native", "invalidated_native", "execution_receipt", "preparation")):
            protected.add(row["candidate_id"])
    for row in candidates:
        value = json.loads(row["payload"])
        if value.get("kind") == "manual_stage" or value.get("manual_stage"):
            protected.add(row["candidate_id"])
    candidate_ids = set()
    for row in candidates:
        value = json.loads(row["payload"])
        raw = value.get("raw") or {}
        ref = (raw.get("reference_notes") or {}).get("research_proposal") or {}
        if (ref.get("proposal_id") in retired or ref.get("revision_id") in revisions) and row["candidate_id"] not in protected:
            candidate_ids.add(row["candidate_id"])
    jobs = [dict(r) for r in connection.execute(sa.text("SELECT id, target, status FROM job_run WHERE job_type='tw.program_nomination'")).mappings()
        if r["target"] in retired] if "job_run" in tables else []
    if any(r["status"] in {"queued", "running", "paused"} for r in jobs):
        raise ValueError("RETIRED_RESEARCH_ANALYSIS_STILL_ACTIVE")
    return {"creation_ids": sorted(retired), "revisions": [(r["revision_id"], r["revision"]) for r in selected],
        "candidate_ids": sorted(candidate_ids), "job_ids": [r["id"] for r in jobs],
        "counts": {"proposal_chains": len(retired), "proposal_versions": len(selected),
            "research_candidates": sum(r["candidate_id"] in candidate_ids for r in candidates),
            "research_pending": sum(r["candidate_id"] in candidate_ids for r in pending),
            "program_jobs": len(jobs), "retained_versions": len(rows)-len(selected),
            "protected_candidate_versions": sum(r["candidate_id"] in protected for r in candidates)},
        "reasons": dict(Counter(reasons.values()))}


def purge(connection):
    # Native transaction is required because SQLite DDL must roll back with data.
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    plan = cleanup_plan(connection)
    triggers = []
    if connection.dialect.name == "sqlite":
        triggers = connection.execute(sa.text("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN "
            "('research_proposal_no_delete','research_candidate_revision_no_delete','research_candidate_pending_revision_no_delete')")).all()
        for name, _ in triggers:
            connection.exec_driver_sql(f'DROP TRIGGER "{name}"')
    try:
        for table in (PENDING, CANDIDATES):
            for identity in plan["candidate_ids"]:
                connection.execute(sa.text(f"DELETE FROM {table} WHERE candidate_id=:identity"), {"identity": identity})
        for identity in plan["job_ids"]:
            connection.execute(sa.text("DELETE FROM job_run WHERE id=:identity AND job_type='tw.program_nomination'"), {"identity": identity})
        # Self-referencing supersedes FK: remove children before their parents.
        for identity, _ in sorted(plan["revisions"], key=lambda item: item[1], reverse=True):
            connection.execute(sa.text(f"DELETE FROM {JOURNAL} WHERE revision_id=:identity"), {"identity": identity})
    finally:
        for _, sql in triggers:
            connection.exec_driver_sql(sql)
    if cleanup_plan(connection)["creation_ids"]:
        raise RuntimeError("RETIRED_RESEARCH_PURGE_INCOMPLETE")
    return plan


def upgrade():
    receipt = purge(op.get_bind())
    op.get_context().config.attributes["retired_screening_cleanup"] = receipt


def downgrade():
    raise RuntimeError("Authorized retired research was deleted. Restore the owner backup to recover it.")
