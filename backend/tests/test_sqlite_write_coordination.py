from __future__ import annotations

import unittest
from unittest.mock import MagicMock, call, patch

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.write_coordination import (
    SqliteWriteBusyError,
    is_sqlite_locked_error,
    run_with_sqlite_write_retry,
)


def _sqlite_session() -> MagicMock:
    db = MagicMock(spec=Session)
    db.get_bind.return_value.dialect.name = "sqlite"
    return db


class SqliteWriteCoordinationTests(unittest.TestCase):
    def test_single_attempt_restores_timeout_and_never_replays_a_mutation(self):
        from sqlalchemy import create_engine
        engine = create_engine("sqlite:///:memory:", connect_args={"timeout": 0.125})
        calls = []
        with Session(engine) as db:
            def action():
                calls.append(db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one())
                raise OperationalError("UPDATE x", {}, Exception("database is locked"))

            with self.assertRaises(SqliteWriteBusyError):
                run_with_sqlite_write_retry(db, action, reserve_writer=True, retry_delays_seconds=())
            self.assertEqual(calls, [125])
            self.assertEqual(db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one(), 125)
        engine.dispose()

    def test_retries_complete_action_after_rolling_back_locked_snapshot(self) -> None:
        db = _sqlite_session()
        action = MagicMock(
            side_effect=[
                OperationalError(
                    "UPDATE radar",
                    {},
                    Exception("database is locked"),
                ),
                {"status": "persisted"},
            ]
        )

        with patch("app.db.write_coordination.time.sleep") as sleep:
            result = run_with_sqlite_write_retry(
                db,
                action,
                retry_delays_seconds=(0.15,),
                reset_session_before_attempt=True,
            )

        self.assertEqual(result, {"status": "persisted"})
        self.assertEqual(action.call_count, 2)
        self.assertEqual(db.rollback.call_count, 3)
        sleep.assert_called_once_with(0.15)

    def test_exhausted_lock_is_exposed_as_retryable_busy_error(self) -> None:
        db = _sqlite_session()
        locked = OperationalError(
            "INSERT snapshot",
            {},
            Exception("database table is locked"),
        )

        with patch("app.db.write_coordination.time.sleep"):
            with self.assertRaises(SqliteWriteBusyError) as raised:
                run_with_sqlite_write_retry(
                    db,
                    MagicMock(side_effect=locked),
                    retry_delays_seconds=(0.0,),
                )

        self.assertIs(raised.exception.__cause__, locked)
        self.assertEqual(db.rollback.call_args_list, [call(), call()])

    def test_non_lock_operational_error_is_not_reclassified(self) -> None:
        db = _sqlite_session()
        error = OperationalError(
            "INSERT snapshot",
            {},
            Exception("disk I/O error"),
        )

        with self.assertRaises(OperationalError) as raised:
            run_with_sqlite_write_retry(db, MagicMock(side_effect=error))

        self.assertIs(raised.exception, error)
        db.rollback.assert_called_once_with()
        self.assertFalse(is_sqlite_locked_error(error))


if __name__ == "__main__":
    unittest.main()


def test_tracked_job_acquires_wal_writer_before_start_and_completion(tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from app.db.models import JobRun
    from app.jobs import service

    path = tmp_path / "journal.sqlite"
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.01})
    sessions = sessionmaker(bind=engine)
    with sqlite3.connect(path) as setup:
        assert setup.execute("pragma journal_mode=WAL").fetchone()[0] == "wal"
    JobRun.__table__.create(engine)
    with sessions.begin() as session:
        session.add(JobRun(id=1, job_type="test.research", status="queued"))
    holder = sqlite3.connect(path)
    busy_codes = []
    observed = []
    @event.listens_for(engine, "handle_error")
    def release_after_real_contention(ctx):
        code = ctx.original_exception.sqlite_errorcode
        busy_codes.append(code)
        assert ctx.statement == "BEGIN IMMEDIATE"
        holder.rollback()

    def worker(session, progress):
        with sessions() as reader:
            observed.append(reader.get(JobRun, 1).status)
        holder.execute("BEGIN IMMEDIATE")
        return {"status": "success", "results": [44, 45, 50, 64]}
    monkeypatch.setattr(service, "SessionLocal", sessions)
    try:
        holder.execute("BEGIN IMMEDIATE")
        service.run_tracked_job(1, worker)
        with sessions() as session:
            import json
            job = session.get(JobRun, 1)
            assert job.status == "success" and json.loads(job.result_json)["results"] == [44,45,50,64]
        assert observed == ["running"]
        assert busy_codes == [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY]
    finally:
        holder.close()
        engine.dispose()
