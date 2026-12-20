"""PG projections under the Launcher's frozen source. No writes or provider authority."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import multiprocessing
import sys
from threading import BoundedSemaphore, Lock
from concurrent.futures.process import BrokenProcessPool
import logging


def admitted_release():
    from app.config import settings

    release = sys.modules.get("_omi_owned_release")
    if (settings.postgres_publication_id and getattr(release, "verified", False)
            and getattr(release, "reader_stdin_detached", False)):
        return release
    return None


def reader_pool(release, width):
    return ProcessPoolExecutor(max_workers=width, mp_context=multiprocessing.get_context("spawn"),
                               initializer=release.reader_initializer())


class ResearchReaders:
    """Two nominations, three map reads, two checks and one market scan.

    Every caller waits for its own projection. No writes, continuation queue
    or detached work survives the owning job.
    """
    def __init__(self):
        self.lock = Lock()
        self.pool = None
        self.closed = False
        self._running = self._idle = 0

    def read(self, operation, *args):
        return self._read(operation, args, idle_only=False)

    def try_idle_read(self, operation, *args):
        """No cold pool or queued screen load. A busy reader is a local read."""
        return self._read(operation, args, idle_only=True)

    def _read(self, operation, args, *, idle_only):
        from app.config import settings

        release = admitted_release()
        if release is None:
            return None
        pool = future = None
        completed = False
        try:
            if not self.lock.acquire(blocking=not idle_only):
                return None
            try:
                if self.closed:
                    return None
                # Only successful reads make capacity available. Keep the
                # last two slots for the original research callers.
                if idle_only and (self.pool is None or not self._idle or self._running >= 6):
                    return None
                if self.pool is None:
                    self.pool = reader_pool(release, 8)
                pool = self.pool
                future = pool.submit(operation, settings.postgres_publication_id, *args)
                self._running += 1
                self._idle = max(0, self._idle - 1)
            finally:
                self.lock.release()
            result = future.result()
            completed = True
            return result
        except Exception as exc:
            if isinstance(exc, BrokenProcessPool) and pool is not None:
                with self.lock:
                    if self.pool is pool:
                        self.pool = None
                        self._running = self._idle = 0
                        pool.shutdown(wait=True, cancel_futures=True)
            # Discard failed speculative reads. The owner can repeat its
            # original local read, never a claim, publication or acquisition.
            logging.getLogger(__name__).warning("Research reader unavailable operation=%s error=%s",
                                                operation.__name__, type(exc).__name__)
            return None
        finally:
            if future is not None:
                with self.lock:
                    if pool is self.pool:
                        self._running -= 1
                        if completed:
                            self._idle = max(0, min(8 - self._running, self._idle + 1))

    def shutdown(self):
        with self.lock:
            self.closed = True
            pool, self.pool = self.pool, None
            self._running = self._idle = 0
        if pool is not None:
            pool.shutdown(wait=True)


research_readers = ResearchReaders()
_completed_slots = BoundedSemaphore(2)
_screening_slot = BoundedSemaphore(1)


def _completed_map_snapshot(publication, parameters):
    from app.market.tw_price_map_screening import build_tw_price_map_screening_snapshot

    with snapshot_session(publication) as db:
        return build_tw_price_map_screening_snapshot(db, parameters=parameters)


def read_map_screening(db, *, parameters):
    """Keep the request lease while a full daily scan reads one PG snapshot."""
    from app.db.session import engine
    from app.market.tw_price_map_screening import (
        build_tw_price_map_screening_snapshot, normalize_price_map_scan_parameters,
    )

    request = normalize_price_map_scan_parameters(parameters)
    if (request["lane"] == "completed_daily" and not request["stock_ids"]
            and admitted_release() is not None and db.get_bind() is engine
            and engine.dialect.name == "postgresql" and not db.in_transaction()
            and _screening_slot.acquire(blocking=False)):
        try:
            value = research_readers.read(_completed_map_snapshot, parameters)
            if value is not None:
                return value
        finally:
            _screening_slot.release()
    return build_tw_price_map_screening_snapshot(db, parameters=parameters)


def completed_read(db, operation, *args):
    """A child cannot see parent writes or inherit a pinned snapshot.

    Only borrow capacity for a clean READ COMMITTED session. A transaction
    that flushed or wrote via SQL already has an assigned PostgreSQL xid.
    Leave the transaction, any locks and every write with the existing owner.
    """
    if (admitted_release() is None or db.get_bind().dialect.name != "postgresql"
            or db.new or db.dirty or db.deleted or db.in_nested_transaction()
            or not _completed_slots.acquire(blocking=False)):
        return None
    try:
        if db.in_transaction() and not db.connection().exec_driver_sql(
                "SELECT pg_current_xact_id_if_assigned() IS NULL AND "
                "current_setting('transaction_isolation') = 'read committed'").scalar_one():
            return None
        return research_readers.read(operation, *args)
    finally:
        _completed_slots.release()


@contextmanager
def snapshot_session(publication):
    from sqlalchemy import event
    from app.config import settings
    from app.db.session import SessionLocal

    if publication is None or settings.postgres_publication_id != publication:
        raise RuntimeError("READER_PUBLICATION_CHANGED")
    with SessionLocal() as db:
        if db.get_bind().dialect.name != "postgresql":
            raise RuntimeError("READER_REQUIRES_POSTGRES")
        txn = db.begin()

        @event.listens_for(db, "after_begin")
        def set_reader_mode(session, transaction, connection):
            if transaction is not txn:
                raise RuntimeError("READER_TRANSACTION_CHANGED")
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")

        db.connection()
        yield db
        if txn is not db.get_transaction() or db.new or db.dirty or db.deleted:
            raise RuntimeError("READER_TRANSACTION_CHANGED")
        db.rollback()
