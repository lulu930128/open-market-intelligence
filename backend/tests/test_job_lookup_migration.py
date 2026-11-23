"""Compare the installed 0105 access path with the migrated job ledger."""
from contextlib import closing
import sqlite3
from statistics import median
from time import perf_counter

from alembic import command
import pytest
from sqlalchemy import create_engine

from app.db.migrations import create_alembic_config
from app.db.models import JobRun


def test_job_lookup_upgrade_and_rollback(tmp_path):
    path = tmp_path / "ledger.sqlite"
    config = create_alembic_config(f"sqlite:///{path.as_posix()}")
    # Leave the surrounding pytest process logging configuration intact.
    config.config_file_name = None
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE job_run(id INTEGER PRIMARY KEY, job_type TEXT,
                target TEXT, status TEXT, created_at TEXT);
            CREATE INDEX ix_job_run_target ON job_run(target);
            CREATE INDEX ix_job_run_job_type ON job_run(job_type);
            CREATE INDEX ix_job_run_status ON job_run(status);
            CREATE INDEX ix_job_run_id ON job_run(id);
            CREATE UNIQUE INDEX uq_job_run_tw_intraday_active_demand ON job_run(job_type,target)
              WHERE job_type='tw.bootstrap_intraday_base_1m' AND substr(target,1,10)='tw-demand:'
              AND status IN ('queued','running');
            CREATE UNIQUE INDEX uq_job_run_us_eod_obligation ON job_run(job_type,target)
              WHERE job_type='us.intraday_eod_obligation';
        """)
        db.executemany("INSERT INTO job_run VALUES (?, 'tw', ?, 'error', '2026-11-20')",
                       ((i, f"target-{i}") for i in range(232977)))
    command.stamp(config, "20261120_0105")

    def observe():
        sql = "SELECT max(id) FROM job_run WHERE job_type=? AND target=?"
        args = ("tw", "missing-tpex")
        with closing(sqlite3.connect(path)) as db:
            plan = str(db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())
            calls = []
            for _ in range(5):
                start = perf_counter()
                assert db.execute(sql, args).fetchone() == (None,)
                calls.append(perf_counter() - start)
            assert db.execute("SELECT COUNT(*), SUM(id) FROM job_run").fetchone() == (
                232977, 232976 * 232977 // 2)
            return plan, median(calls)

    before = observe()
    command.upgrade(config, "20261121_0106")
    after = observe()
    with closing(sqlite3.connect(path)) as db:
        for sql, params, index in (
            ("SELECT id FROM job_run WHERE job_type=? AND status=? ORDER BY id LIMIT 64",
             ("tw", "queued"), "ix_job_run_type_status_id"),
            ("SELECT id FROM job_run WHERE job_type=? AND created_at>=? AND created_at<?",
             ("tw", "2026-11-21", "2026-11-22"), "ix_job_run_type_created"),
        ):
            assert index in str(db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
    command.downgrade(config, "20261120_0105")
    rolled_back = observe()
    assert "ix_job_run_type_target_id" in after[0]
    assert before[0] == rolled_back[0]
    assert "ix_job_run_type_target_id" not in before[0]
    print("job lookup plan and median seconds", before, after, rolled_back)


@pytest.mark.parametrize("conflicting", [False, True])
def test_job_lookup_accepts_matching_metadata_only(tmp_path, conflicting):
    path = tmp_path / "metadata.sqlite"
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url)
    try:
        JobRun.__table__.create(engine)
    finally:
        engine.dispose()
    config = create_alembic_config(url)
    config.config_file_name = None
    command.stamp(config, "20261120_0105")
    if conflicting:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP INDEX ix_job_run_type_target_id")
            db.execute("CREATE INDEX ix_job_run_type_target_id ON job_run(target)")
        with pytest.raises(RuntimeError, match="ix_job_run_type_target_id"):
            command.upgrade(config, "20261121_0106")
    else:
        command.upgrade(config, "20261121_0106")
        command.downgrade(config, "20261120_0105")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261120_0105",)
