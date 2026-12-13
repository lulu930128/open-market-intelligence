"""Complete only reviewed daily-lineage cascades on a disposable database."""

from contextlib import closing, contextmanager
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from app.market.daily_price_repository import TPEX_DAILY_PARSER_VERSION
from app.market.daily_price_transaction import finish_orphaned_daily_lineage_cascades
from app.market.providers.tw_official_daily import TPEX_DAILY_RESOURCE_ID, endpoint_for_resource
from app.sources.defaults import TPEX_DAILY_QUOTES_SOURCE_NAME


@contextmanager
def connect(path):
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        yield db


@pytest.fixture
def scenario(tmp_path):
    path = tmp_path / "market.sqlite"
    body = '[{"SecuritiesCompanyCode":"6488","Close":"95.50"}]'
    sha = hashlib.sha256(body.encode()).hexdigest()
    with connect(path) as db:
        db.executescript("""
            CREATE TABLE source_registry(id INTEGER PRIMARY KEY, source_name TEXT);
            CREATE TABLE raw_fetch_result(id INTEGER PRIMARY KEY, source_id REFERENCES source_registry(id),
                url TEXT, parser_version TEXT, raw_text TEXT, content_hash TEXT);
            CREATE TABLE market_daily_price(id INTEGER PRIMARY KEY, symbol TEXT);
            CREATE TABLE market_daily_price_lineage(id INTEGER PRIMARY KEY, daily_price_id INTEGER UNIQUE
                REFERENCES market_daily_price(id) ON DELETE CASCADE, raw_result_id REFERENCES raw_fetch_result(id),
                evidence_kind TEXT, source_interval TEXT, lineage_digest TEXT,
                component_content_hashes_json TEXT, component_raw_result_ids_json TEXT, materialization_version TEXT);
        """)
        db.execute("INSERT INTO source_registry VALUES(1,?)", (TPEX_DAILY_QUOTES_SOURCE_NAME,))
        db.execute("INSERT INTO raw_fetch_result VALUES(7,1,?,?,?,?)",
                   (endpoint_for_resource(TPEX_DAILY_RESOURCE_ID), TPEX_DAILY_PARSER_VERSION, body, sha))
        db.executemany("INSERT INTO market_daily_price VALUES(?,?)", [(1, "6488"), (2, "3260"), (3, "3105")])
        db.executemany("INSERT INTO market_daily_price_lineage VALUES(?,?,7,'acquired','1d',?,NULL,NULL,NULL)",
                       [(11, 1, sha), (12, 2, sha), (13, 3, sha)])
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DELETE FROM market_daily_price WHERE id IN (1,2)")
        rows = db.execute("SELECT * FROM market_daily_price_lineage WHERE id IN (11,12) ORDER BY id")
        manifest = {"rows": [{"lineage": dict(row)} for row in rows], "raw_receipts": {"7": {"sha256": sha}}}
    return path, manifest


def lineage_ids(db):
    return [row[0] for row in db.execute("SELECT id FROM market_daily_price_lineage ORDER BY id")]


def repair(db, manifest, **options):
    with db:
        db.execute("BEGIN IMMEDIATE")
        return finish_orphaned_daily_lineage_cascades(db, manifest, **options)


def test_exact_cascades_preserve_current_prices_and_shared_raw(scenario):
    path, manifest = scenario
    with connect(path) as db:
        def survivors():
            return [tuple(db.execute(sql).fetchone()) for sql in (
                "SELECT * FROM market_daily_price WHERE id=3",
                "SELECT * FROM market_daily_price_lineage WHERE id=13",
                "SELECT * FROM raw_fetch_result WHERE id=7",
                "SELECT * FROM source_registry WHERE id=1")]

        original = survivors()
        assert len(list(db.execute("PRAGMA foreign_key_check"))) == 2
        result = repair(db, manifest)
        assert result == {"deleted": 2, "raw_receipts": 1, "recovered_commit": False}
        assert lineage_ids(db) == [13]
        assert survivors() == original
        assert not list(db.execute("PRAGMA foreign_key_check"))
        with pytest.raises(RuntimeError, match="LINEAGE_ORPHAN_SET_CHANGED"):
            repair(db, manifest)
        assert repair(db, manifest, recovering=True) == {**result, "recovered_commit": True}


@pytest.mark.parametrize(("mutation", "reason"), [
    ("UPDATE raw_fetch_result SET raw_text='changed'", "LINEAGE_RAW_BODY_UNVERIFIED"),
    ("UPDATE raw_fetch_result SET parser_version='other'", "LINEAGE_RAW_BODY_UNVERIFIED"),
    ("UPDATE raw_fetch_result SET url='other'", "LINEAGE_RAW_BODY_UNVERIFIED"),
    ("UPDATE source_registry SET source_name='other'", "LINEAGE_RAW_BODY_UNVERIFIED"),
    ("manifest_hash", "LINEAGE_RAW_REFERENCE_CHANGED"),
    ("CREATE TABLE consumer(id REFERENCES market_daily_price_lineage(id))", "LINEAGE_HAS_EXTERNAL_REFERENCE_CONTRACT"),
    ("INSERT INTO market_daily_price VALUES(1,'other symbol')", "LINEAGE_ORPHAN_SET_CHANGED"),
])
def test_changed_evidence_or_dependency_preserves_both_rows(scenario, mutation, reason):
    path, manifest = scenario
    with connect(path) as db:
        if mutation == "manifest_hash":
            manifest["raw_receipts"]["7"]["sha256"] = "0" * 64
        else:
            db.execute(mutation)
            if mutation.startswith("CREATE TABLE consumer"):
                db.execute("INSERT INTO consumer VALUES(11)")
        with pytest.raises(RuntimeError, match=reason):
            repair(db, manifest)
        assert lineage_ids(db) == [11, 12, 13]


def test_requires_enabled_foreign_keys_and_caller_transaction(scenario):
    path, manifest = scenario
    with connect(path) as db:
        with pytest.raises(RuntimeError, match="LINEAGE_REPAIR_REQUIRES_FK_WRITE_TRANSACTION"):
            finish_orphaned_daily_lineage_cascades(db, manifest)
        db.execute("PRAGMA foreign_keys=OFF")
        with pytest.raises(RuntimeError, match="LINEAGE_REPAIR_REQUIRES_FK_WRITE_TRANSACTION"):
            repair(db, manifest)
        assert lineage_ids(db) == [11, 12, 13]


def test_second_delete_veto_rolls_back_first_delete_in_callers_transaction(scenario):
    path, manifest = scenario
    with connect(path) as db:
        db.execute("""CREATE TRIGGER veto BEFORE DELETE ON market_daily_price_lineage WHEN OLD.id=12
                      BEGIN SELECT RAISE(ABORT,'fixture veto'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="fixture veto"), db:
            db.execute("BEGIN IMMEDIATE")
            try:
                finish_orphaned_daily_lineage_cascades(db, manifest)
            except sqlite3.IntegrityError:
                assert db.in_transaction and lineage_ids(db) == [12, 13]
                raise
        assert lineage_ids(db) == [11, 12, 13]
        db.execute("DROP TRIGGER veto")
        assert repair(db, manifest)["deleted"] == 2


@pytest.mark.parametrize(("parent", "lineage"), [(4, 11), (1, 14), (1, None)])
def test_recovering_rejects_reused_numeric_identity(scenario, parent, lineage):
    path, manifest = scenario
    with connect(path) as db:
        repair(db, manifest)
        db.execute("INSERT INTO market_daily_price VALUES(?,'replacement')", (parent,))
        if lineage is not None:
            db.execute("""INSERT INTO market_daily_price_lineage SELECT ?,?,raw_result_id,evidence_kind,
                          source_interval,lineage_digest,NULL,NULL,NULL FROM market_daily_price_lineage WHERE id=13""",
                       (lineage, parent))
        before = lineage_ids(db)
        with pytest.raises(RuntimeError, match="LINEAGE_REPAIR_IDENTITY_REUSED"):
            repair(db, manifest, recovering=True)
        assert lineage_ids(db) == before
        assert db.execute("SELECT symbol FROM market_daily_price WHERE id=?", (parent,)).fetchone()[0] == "replacement"


def test_recovering_rejects_partial_prior_commit(scenario):
    path, manifest = scenario
    with connect(path) as db:
        db.execute("DELETE FROM market_daily_price_lineage WHERE id=11")
        with pytest.raises(RuntimeError, match="LINEAGE_ORPHAN_SET_CHANGED"):
            repair(db, manifest, recovering=True)
        assert lineage_ids(db) == [12, 13]


@pytest.mark.skipif(os.name != "nt", reason="uses the Windows compaction file owner")
def test_owner_reopens_committed_cascade_before_receipt_publication(scenario, tmp_path, monkeypatch):
    path, manifest = scenario
    script = Path(__file__).resolve().parents[2] / "scripts" / "omi_sqlite_compaction.py"
    spec = importlib.util.spec_from_file_location(script.stem, script)
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    request = str(uuid4())
    operation = owner.CompactOperation(path, tmp_path, tmp_path, request)
    generation = operation.work / "gen-1"
    generation.mkdir(parents=True)
    operation.fence.write_text(json.dumps(request), encoding="utf-8")
    original = owner.stamp(path)
    operation.progress("COMPACTING", original=original, workspace_id=owner.stamp(operation.work)[:2],
                       generation=generation.name, generation_id=owner.stamp(generation)[:2])
    manifest.update(request_id=request, source_stamp=original, table="market_daily_price_lineage",
                    reason="missing_cascade_parent", counts={"lineages": 2})
    encoded = json.dumps(manifest).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    (tmp_path / (request + ".daily-lineage-evidence.json.gz")).write_bytes(gzip.compress(encoded))
    with connect(path) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
        records = [{"phase": "begin", "source": original, "tables": len(tables)}]
        violations = 0
        for table in tables:
            groups = [dict(row) for row in db.execute("SELECT parent, count(*) AS count FROM pragma_foreign_key_check(?) GROUP BY parent", (table,))]
            records.append({"phase": "table_done", "table": table, "groups": groups})
            violations += sum(row["count"] for row in groups)
    records.append({"phase": "complete", "tables": len(tables), "violations": violations})
    (tmp_path / (request + ".source-fk-inventory.jsonl")).write_text(
        "\n".join(json.dumps(row) for row in records), encoding="utf-8")
    publish = operation.progress

    def interrupt_after_db_commit(phase, **fields):
        if phase == "DAILY_LINEAGE_REPAIRED":
            raise InterruptedError("after SQLite commit")
        publish(phase, **fields)

    monkeypatch.setattr(operation, "progress", interrupt_after_db_commit)
    with pytest.raises(InterruptedError, match="after SQLite commit"):
        operation.repair_daily_lineage(digest)
    with connect(path) as db:
        assert lineage_ids(db) == [13]
        assert not list(db.execute("PRAGMA foreign_key_check"))
    reopened = owner.CompactOperation(path, tmp_path, tmp_path, request)
    assert reopened.state["phase"] == "DAILY_LINEAGE_REPAIR_INTENT"
    reopened.repair_daily_lineage(digest)
    receipt = json.loads(reopened.state_file.read_text(encoding="utf-8"))
    assert receipt["phase"] == "DAILY_LINEAGE_REPAIRED"
    result = receipt["daily_lineage_repair"]
    assert result["completed"] and result["recovered_commit"] and result["deleted"] == 2
    reopened.repair_daily_lineage(digest)
    assert json.loads(reopened.state_file.read_text(encoding="utf-8")) == receipt
