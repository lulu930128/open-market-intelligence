from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
import sys
from threading import Lock, RLock, get_native_id
import time
from typing import TypeVar

from sqlalchemy.exc import OperationalError
from sqlalchemy import event
from sqlalchemy.orm import Session


SQLITE_WRITE_RETRY_DELAYS_SECONDS = (0.15, 0.35, 0.75)

_SQLITE_WRITE_LOCK = RLock()
_T = TypeVar("_T")
logger = logging.getLogger(__name__)


def _write_call_site():
    """Identify code only; never retain a frame, statement arguments or a payload."""
    frame = sys._getframe(1)
    owner = caller = job_id = None
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module.startswith("app.") and not module.startswith("app.db."):
            site = module + "." + frame.f_code.co_name
            if owner is None:
                owner = site
            elif caller is None and site != owner:
                caller = site
            if job_id is None and "job_id" in frame.f_code.co_varnames:
                value = frame.f_locals.get("job_id")
                if type(value) is int:
                    job_id = value
            if caller and job_id is not None:
                break
        frame = frame.f_back
    return owner or "external_caller", caller, job_id


def observe_sqlite_writers(engine, *, busy_timeout_seconds: float):
    """Observe successful reservations/DML on this canonical Engine only.

    A completed first statement is a lower bound on SQLite's acquire time span:
    the statement may already have been executing or waiting. Release is recorded
    after physical commit/rollback/close. Unknown external writers stay unknown.
    """
    active = {}
    observed_sites = set()
    lock = Lock()

    def released(driver, outcome):
        with lock:
            span = active.pop(id(driver), None)
            if span is None:
                return
            site = (span["owner"], span["caller"])
            first = site not in observed_sites
            observed_sites.add(site)
        held = time.monotonic() - span["confirmed"]
        log = logger.info if first else logger.debug
        if span["contended"] or held >= busy_timeout_seconds:
            log = logger.warning
        log("SQLITE_WRITER_RELEASE owner=%s caller=%s job=%s thread=%s acquired_after_ns=%d acquired_by_ns=%d "
            "released_by_ns=%d confirmed_span_ms=%.3f outcome=%s contended=%s",
            span["owner"], span["caller"], span["job"], span["thread"], span["attempt_ns"], span["confirmed_ns"], time.time_ns(),
            held * 1000, outcome, span["contended"])

    @event.listens_for(engine, "before_cursor_execute")
    def start(connection, cursor, statement, parameters, context, executemany):
        if getattr(cursor.connection, "_write_span_finished", None) is not None:
            return
        if (context.isinsert or context.isupdate or context.isdelete
                or statement.lstrip()[:20].upper().startswith((
                    "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE", "INSERT ", "UPDATE ", "DELETE ", "REPLACE "))):
            context._omi_write_started_ns = time.time_ns()

    @event.listens_for(engine, "after_cursor_execute")
    def observe(connection, cursor, statement, parameters, context, executemany):
        driver = cursor.connection
        if not driver.in_transaction:
            finish = getattr(driver, "_write_span_finished", None)
            if finish is not None:
                finish(driver, "sql_transaction_end")
                driver._write_span_finished = None
            return
        if getattr(driver, "_write_span_finished", None) is not None:
            return
        attempted_ns = getattr(context, "_omi_write_started_ns", None)
        if attempted_ns is None:
            return
        owner, caller, job_id = _write_call_site()
        span = dict(owner=owner, caller=caller, job=job_id, attempt_ns=attempted_ns, confirmed=time.monotonic(),
                    confirmed_ns=time.time_ns(), thread=get_native_id(), contended=False)
        with lock:
            active[id(driver)] = span
        driver._write_span_finished = released

    @event.listens_for(engine, "handle_error")
    def busy(context):
        if not is_sqlite_locked_error(context.original_exception):
            return
        with lock:
            owners = []
            for span in active.values():
                span["contended"] = True
                owners.append((span["owner"], span["caller"], span["job"], span["thread"],
                               span["attempt_ns"], span["confirmed_ns"]))
        started = getattr(context.execution_context, "_omi_write_started_ns", None)
        logger.warning("SQLITE_WRITER_WAIT_FAILED waiter=%s attempt_ns=%s observed_ns=%d confirmed_local_transactions=%s",
                       _write_call_site(), started, time.time_ns(), owners)


class SqliteWriteBusyError(RuntimeError):
    """Raised when a bounded SQLite write retry budget is exhausted."""


def is_sqlite_locked_error(error: BaseException) -> bool:
    driver = getattr(error, "orig", error)
    code = getattr(driver, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 255 in (5, 6)  # SQLITE_BUSY / SQLITE_LOCKED and their extended codes
    normalized = str(driver).lower()
    return (
        "database is locked" in normalized
        or "database table is locked" in normalized
    )


def _uses_sqlite(db: Session) -> bool:
    get_bind = getattr(db, "get_bind", None)
    if not callable(get_bind):
        # Lightweight test/session adapters do not always expose a bind. They
        # still benefit from the in-process coordinator.
        return True
    bind = get_bind()
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", None) == "sqlite"


def _begin_single_attempt(connection):
    """Share the existing SQLite timeout across admission probes only.

    SQLite backs off to long sleeps during a continuous series of short WAL
    commits. A single-attempt writer may miss every free slot. Preserve the
    configured wait and restore the connection setting before the first read.
    """
    import sqlite3

    timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    if timeout <= 1:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        return
    deadline = time.monotonic() + timeout / 1000
    try:
        connection.exec_driver_sql("PRAGMA busy_timeout=1")
        while True:
            try:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                return
            except OperationalError as exc:
                if (getattr(exc.orig, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                        or time.monotonic() >= deadline):
                    raise
    finally:
        connection.exec_driver_sql(f"PRAGMA busy_timeout={int(timeout)}")


def run_with_sqlite_write_retry(
    db: Session,
    action: Callable[[], _T],
    *,
    retry_delays_seconds: Sequence[float] = SQLITE_WRITE_RETRY_DELAYS_SECONDS,
    reset_session_before_attempt: bool = False,
    reserve_writer: bool = False,
    reserve_job_target: bool = False,
) -> _T:
    """Coordinate and retry one complete SQLite-owned write operation.

    ``action`` remains the transaction owner and must commit on success. When
    retrying a read-then-write operation, ``reset_session_before_attempt``
    clears the stale read snapshot before the action rebuilds its inputs.
    BEGIN IMMEDIATE does not imply a PostgreSQL JobRun reservation. Only
    JobRun writers share admission. Other owners reserve their own identities.
    """

    if not _uses_sqlite(db):
        if db.get_bind().dialect.name == "postgresql":
            if reset_session_before_attempt:
                if db.new or db.dirty or db.deleted:
                    raise ValueError("WRITE_RESET_REQUIRES_CLEAN_SESSION")
                db.rollback()
            try:
                if reserve_job_target:
                    from app.db.postgres_coordination import reserve_jobs
                    if not reserve_jobs(db.connection()):
                        raise TimeoutError("JOB_TARGET_ADMISSION_BUSY")
                return action()
            except Exception:
                # A caller-owned unit may include staged work. Only reset
                # transactions whose boundary the caller delegated to us.
                if reserve_writer or reserve_job_target or reset_session_before_attempt:
                    db.rollback()
                raise
        return action()

    delays = tuple(max(float(value), 0.0) for value in retry_delays_seconds)
    for attempt in range(len(delays) + 1):
        try:
            with _SQLITE_WRITE_LOCK:
                if reset_session_before_attempt:
                    db.rollback()
                if reserve_writer:
                    # The owner enters with no pending changes. Acquire before
                    # the first read so another process cannot invalidate the
                    # read snapshot between its existence check and upsert.
                    if delays:
                        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    else:
                        _begin_single_attempt(db.connection())
                return action()
        except OperationalError as exc:
            db.rollback()
            if not is_sqlite_locked_error(exc):
                raise
            if attempt >= len(delays):
                raise SqliteWriteBusyError(
                    f"SQLite write remained busy after bounded retries "
                    f"({getattr(exc.orig, 'sqlite_errorname', 'UNKNOWN')}, "
                    f"code={getattr(exc.orig, 'sqlite_errorcode', None)}, "
                    f"owner={getattr(action, '__qualname__', type(action).__name__)}, "
                    f"statement={((exc.statement or '').split() or ['unknown'])[0]})."
                ) from exc
            time.sleep(delays[attempt])

    raise AssertionError("unreachable SQLite retry state")
