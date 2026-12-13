"""Explicit PostgreSQL reservations. Callers continue to own the transaction."""
from contextlib import contextmanager
import time

from sqlalchemy import text

# Two-int advisory namespace separates job decisions, worker leases, and bars.
_NAMESPACE = 0x4F4D49
_JOB = 1
_EOD_WORKER = 2
_US_BARS = 3
_RESEARCH = 4
_PORTFOLIO = 5


def eod_write_key(market, trade_date):
    """One publication identity even when a changing universe creates a new row."""
    return f"eod:{market}:{trade_date.isoformat()}"


def reserve_market_writes(db, keys):
    """Reserve a sorted set of natural writer identities after provider IO."""
    if db.get_bind().dialect.name != "postgresql":
        return
    connection = db.connection()
    if connection.get_isolation_level() != "READ COMMITTED":
        raise RuntimeError("PostgreSQL reservation requires a fresh statement snapshot")
    # Native transaction locks obey the connection's lock_timeout and disappear
    # on rollback. Separate namespace from job/worker leases; a hash collision
    # only serializes two unrelated keys. Sorting is by lock ID on the server.
    connection.execute(text("""SELECT pg_advisory_xact_lock(:ns,h) FROM
        (SELECT DISTINCT hashtext(k) AS h FROM unnest(CAST(:keys AS text[])) k ORDER BY h) locks"""),
        {"ns": _NAMESPACE + 1, "keys": list(keys)})


def _reserve(connection, key, deadline):
    if connection.get_isolation_level() != "READ COMMITTED":
        raise RuntimeError("PostgreSQL reservation requires a fresh statement snapshot")
    while time.monotonic() < deadline:
        if connection.execute(text("SELECT pg_try_advisory_xact_lock(:ns,:key)"),
                              {"ns": _NAMESPACE, "key": key}).scalar_one():
            return True
        time.sleep(min(0.025, max(0, deadline - time.monotonic())))
    return False


def reserve_jobs(connection, *, deadline=None):
    return _reserve(connection, _JOB, time.monotonic() + 30 if deadline is None else deadline)


class ResearchWriteBusy(TimeoutError):
    """No business write was attempted. The caller still owns rollback."""


def reserve_research(connection, *, deadline=None):
    if not _reserve(connection, _RESEARCH, time.monotonic() + 30 if deadline is None else deadline):
        raise ResearchWriteBusy("RESEARCH_WRITE_RESERVATION_TIMEOUT")


def reserve_us_bars(connection):
    # Protect absent rows and new SourceRegistry entries as well as existing
    # bars. No lock is held during acquisition; unrelated datasets may commit.
    if not _reserve(connection, _US_BARS, time.monotonic() + 30):
        raise TimeoutError("US_INTRADAY_RESERVATION_TIMEOUT")


def reserve_portfolio(connection):
    # The receipt revision is a global visibility watermark. Reserve before
    # allocating it so a later revision cannot commit ahead of an earlier one.
    if not _reserve(connection, _PORTFOLIO, time.monotonic() + 30):
        raise TimeoutError("PORTFOLIO_RESERVATION_TIMEOUT")


@contextmanager
def eod_worker(engine):
    # Dedicated physical connection; never return a held session lock to a pool.
    with engine.connect() as connection:
        params = {"ns": _NAMESPACE, "key": _EOD_WORKER}
        try:
            acquired = connection.execute(text("SELECT pg_try_advisory_lock(:ns,:key)"), params).scalar_one()
            connection.commit()
            try:
                yield acquired
            finally:
                if acquired:
                    released = connection.execute(text("SELECT pg_advisory_unlock(:ns,:key)"), params).scalar_one()
                    if not released:
                        raise RuntimeError("US_EOD_LEASE_LOST")
        except BaseException:
            connection.invalidate()
            raise


# pg_get_expr on PostgreSQL 17. Only the known text/varchar forms qualify.
_PREDICATES = {
    "uq_job_run_us_eod_obligation": {
        "((job_type)::text = 'us.intraday_eod_obligation'::text)",
        "(job_type = 'us.intraday_eod_obligation'::text)",
    },
    "uq_job_run_tw_intraday_active_demand": {
        "(((job_type)::text = 'tw.bootstrap_intraday_base_1m'::text) AND "
        "(substr((target)::text, 1, 10) = 'tw-demand:'::text) AND "
        "((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying])::text[])))",
        "((job_type = 'tw.bootstrap_intraday_base_1m'::text) AND "
        "(substr(target, 1, 10) = 'tw-demand:'::text) AND "
        "(status = ANY (ARRAY['queued'::text, 'running'::text])))",
    },
}


def has_job_index(db, name):
    predicate = db.execute(text("""
        SELECT pg_get_expr(i.indpred, i.indrelid)
        FROM pg_index i JOIN pg_class idx ON i.indexrelid=idx.oid
        WHERE i.indrelid=to_regclass('job_run') AND idx.relname=:name
          AND i.indisunique AND i.indisvalid AND i.indisready AND i.indimmediate
          AND i.indnkeyatts=2 AND pg_get_indexdef(idx.oid,1,true)='job_type'
          AND pg_get_indexdef(idx.oid,2,true)='target'
    """), {"name": name}).scalar_one_or_none()
    return predicate in _PREDICATES[name]


def runtime_options():
    return {"options": "-c search_path=omi,pg_catalog -c timezone=UTC -c DateStyle=ISO,YMD"}


class PostgresWriterLease:
    """Own one unpooled native transaction until abort or process exit."""
    def __init__(self, driver, transaction_id):
        self.driver = driver
        self.transaction_id = transaction_id

    @classmethod
    def acquire(cls, engine, publication, deadline):
        import math
        import psycopg
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("POSTGRESQL_WRITER_LEASE_DEADLINE")
        args, kwargs = engine.dialect.create_connect_args(engine.url)
        kwargs.update(runtime_options(), connect_timeout=max(2, math.ceil(remaining)))
        driver = psycopg.connect(*args, **kwargs)
        try:
            ms = int((deadline - time.monotonic()) * 1000)
            if ms <= 0:
                raise TimeoutError("POSTGRESQL_WRITER_LEASE_DEADLINE")
            driver.execute("SELECT set_config('statement_timeout',%s,true),set_config('lock_timeout',%s,true)",
                           (str(ms), str(ms)))
            verify_publication(driver, publication)
            xid = driver.execute("SELECT omi_release.reserve_main_writer(%s)", (publication,)).fetchone()[0]
            return cls(driver, xid)
        except BaseException:
            driver.close()
            raise

    @property
    def held(self):
        if self.driver.closed:
            return False
        try:
            row = self.driver.execute("SELECT txid_current_if_assigned()").fetchone()
            return row == (self.transaction_id,)
        except Exception:
            return False

    def release(self):
        self.driver.close()  # Closing the physical connection rolls back all locks.


def verify_publication(dbapi, expected, *, journal_maintenance=False):
    """Check the connected server on every new physical application connection."""
    if expected is None:
        raise RuntimeError("POSTGRESQL_PUBLICATION_NOT_ATTESTED")
    with dbapi.cursor() as cur:
        cur.execute("""SELECT to_regclass('omi_release.main_publication') IS NOT NULL,
                          current_schema()='omi',current_setting('TimeZone')='UTC',
                          current_setting('session_replication_role')='origin'""")
        if cur.fetchone() != (True, True, True, True):
            raise RuntimeError("POSTGRESQL_PUBLICATION_NOT_ATTESTED")
        cur.execute("""SELECT p.revision,p.system_identifier,d.oid,n.oid,r.oid,p.publication_id
            FROM omi_release.main_publication p
            JOIN pg_database d ON d.datname=current_database() AND d.oid=p.database_oid
            JOIN pg_roles r ON r.rolname=session_user
            JOIN pg_namespace n ON n.oid=p.schema_oid AND n.nspname='omi'
            JOIN pg_class c ON c.oid='omi_release.main_publication'::regclass
            JOIN omi.omi_pg_revision v ON v.version_num=p.revision
            WHERE p.publication_id=%s AND p.system_identifier=(SELECT system_identifier FROM pg_control_system())
              AND r.oid=CASE WHEN %s THEN p.journal_maintenance_oid ELSE p.writer_oid END
              AND coalesce(pg_has_role(r.oid,to_regrole('omi_journal_maintenance'),'MEMBER'),false)=%s
              AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls)
              AND NOT pg_has_role(r.oid,d.datdba,'MEMBER') AND NOT pg_has_role(r.oid,c.relowner,'MEMBER')
              AND NOT has_schema_privilege(r.oid,'stage','USAGE')
              AND NOT has_schema_privilege(r.oid,'omi','CREATE')
              AND NOT has_schema_privilege(r.oid,'omi_release','CREATE')
              AND has_function_privilege(r.oid,'omi_release.reserve_main_writer(uuid)','EXECUTE')=%s
              AND NOT has_table_privilege(r.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')""",
                    (expected, journal_maintenance, journal_maintenance, not journal_maintenance))
        rows = cur.fetchmany(2)
        if len(rows) != 1:
            raise RuntimeError("POSTGRESQL_PUBLICATION_IDENTITY_MISMATCH")
        revision, system, database, schema, writer, publication = rows[0]
        return dict(kind="postgresql_publication", revision=revision, system_identifier=str(system),
                    database_oid=database, schema_oid=schema, writer_oid=writer, publication_id=str(publication))
