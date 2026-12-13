"""PG projections under the Launcher's frozen source. No writes or provider authority."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import multiprocessing
import sys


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
