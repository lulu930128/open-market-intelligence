"""Local release owner. Invoked only after omi-postgres-stage.ps1 Check."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from uuid import uuid4

import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.db.postgres_profile import _dpapi, local_port, seal
from postgres.catalog import head_revision, upgrade_catalog


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def exclusive(path, content):
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def save(path, data):
    exclusive(path, json.dumps(data, indent=2, sort_keys=True).encode())


def archive(directory):
    files = {}
    for folder in ("backend/app", "backend/alembic", "backend/postgres", "backend/market_sessions", "market_sessions", "scripts"):
        for source in (ROOT / folder).rglob("*"):
            if not source.is_file() or "__pycache__" in source.parts or source.suffix.lower() not in (
                ".py", ".sql", ".ini", ".ps1", ".vbs", ".cs", ".yaml", ".toml", ".json", ".csv", ".txt"
            ):
                continue
            if source.is_symlink() or not source.resolve().is_relative_to(ROOT):
                raise ValueError("Archive source alias")
            files[source.relative_to(ROOT).as_posix()] = source
    for name in ("backend/owned_backend_entry.py", "backend/requirements.txt", "alembic.ini"):
        files[name] = ROOT / name
    for name, source in files.items():
        dest = directory / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        exclusive(dest, source.read_bytes())
    save(directory / "manifest.json", {name: digest(directory / name) for name in files})
    return digest(directory / "manifest.json")


def check_archive(directory):
    for name, expected in json.loads((directory / "manifest.json").read_bytes()).items():
        if digest(directory / name) != expected or digest(ROOT / name) != expected:
            raise ValueError("Changed release input: " + name)


def admin(profile, query):
    local_port(profile["container"])
    result = subprocess.run(["docker", "exec", "-i", "-u", "postgres", profile["container"],
                             "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", profile["database"]],
                            input=query, capture_output=True, text=True, timeout=75)
    if result.returncode:
        # Never surface SQL, credential verifiers or private row values.
        raise RuntimeError("PostgreSQL release command failed: " + str(result.returncode))
    return result.stdout.strip()


def provision(root, record, pg):
    path = root / "release.dpapi"
    if not path.exists():
        profile = dict(container=record["container"], database=record["database"], publication=str(uuid4()),
                       writer=dict(user="omi_app", password=secrets.token_hex(32)),
                       maintenance=dict(user="omi_retention", password=secrets.token_hex(32)))
        exclusive(path, seal(profile))
    profile = json.loads(_dpapi(path.read_bytes(), protect=False))
    if (profile["container"] != record["container"] or profile["database"] != pg.info.dbname
            or str(pg.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0]) != str(record["system"])
            or pg.execute("SELECT count(*) FROM omi_release.main_publication").fetchone()[0]):
        raise ValueError("Unrecognized or already published target")
    roles = pg.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('omi_app','omi_retention','omi_journal_maintenance')").fetchall()
    if not roles:
        sql = ["BEGIN", "CREATE ROLE omi_journal_maintenance NOLOGIN"]
        for key, user in (("writer","omi_app"), ("maintenance","omi_retention")):
            verifier = pg.pgconn.encrypt_password(profile[key]["password"].encode(), user.encode(), b"scram-sha-256")
            sql.append(f"CREATE ROLE {user} LOGIN PASSWORD '{verifier.decode()}'")
        admin(profile, ";".join(sql + ["GRANT omi_journal_maintenance TO omi_retention", "COMMIT;"]))
    elif len(roles) != 3:
        raise ValueError("Incomplete release roles")
    return profile


def grants(profile, *, read_only=False):
    from app.research.retention_references import SOURCES
    from app.research.screen_reclamation import JOB_FOREIGN_KEYS
    references = sorted(set(SOURCES) | {table for table, _ in JOB_FOREIGN_KEYS})
    if not all(re.fullmatch("[a-z_0-9]+", name) for name in references + [profile["database"]]):
        raise ValueError("Invalid reference")
    admin(profile, f"""
        BEGIN;
        SET LOCAL search_path=omi,pg_catalog;
        REVOKE ALL ON DATABASE {profile["database"]} FROM PUBLIC;
        GRANT CONNECT ON DATABASE {profile["database"]} TO omi_app, omi_retention;
        GRANT USAGE ON SCHEMA omi,omi_release TO omi_app,omi_journal_maintenance;
        GRANT SELECT ON omi_release.main_publication TO omi_app,omi_journal_maintenance;
        GRANT EXECUTE ON FUNCTION omi_release.reserve_main_writer(uuid) TO omi_app;
        GRANT SELECT ON ALL TABLES IN SCHEMA omi TO omi_app,omi_journal_maintenance;
        COMMIT;
    """)
    if read_only:
        return
    admin(profile, f"""
        BEGIN;
        SET LOCAL search_path=omi,pg_catalog;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA omi TO omi_app,omi_journal_maintenance;
        GRANT INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA omi TO omi_app;
        REVOKE INSERT,UPDATE,DELETE ON omi_pg_revision,research_journal_permit,research_proposal_expired FROM omi_app;
        REVOKE UPDATE,DELETE ON research_trade_proposal_version FROM omi_app;
        GRANT INSERT,UPDATE,DELETE ON research_screen_backlog,research_screen_due,research_screen_predecessor,
            research_proposal_retention_cursor,research_proposal_expired,research_proposal_active_retirement,
            research_proposal_list_revision,research_trade_proposal_version,research_retention_dirty,
            research_retention_ref,research_journal_permit TO omi_journal_maintenance;
        GRANT DELETE ON job_run TO omi_journal_maintenance;
        GRANT MAINTAIN ON {",".join(references)} TO omi_journal_maintenance;
        COMMIT;
    """)


def receipt(conn, publication, source, reconciliation, recovery):
    conn.execute(sa.text("""INSERT INTO omi_release.main_publication
        (publication_id,system_identifier,database_oid,schema_oid,writer_oid,journal_maintenance_oid,
         revision,frozen_source_sha256,reconciliation_sha256,rollback_rehearsal_sha256)
        SELECT :publication,system_identifier,d.oid,'omi'::regnamespace,'omi_app'::regrole,'omi_retention'::regrole,
               :revision,:source,:reconciliation,:recovery
        FROM pg_control_system(), pg_database d WHERE d.datname=current_database()"""),
        dict(publication=publication, revision=head_revision(), source=source,
             reconciliation=reconciliation, recovery=recovery))


def install(directory, profile):
    data = directory / "data"
    data.mkdir(exist_ok=True)
    publication = profile["publication"]
    profile_path = data / f".omi-{publication}.dpapi"
    if not profile_path.exists():
        exclusive(profile_path, seal(profile))
    if json.loads(_dpapi(profile_path.read_bytes(), protect=False)) != profile:
        raise RuntimeError("Conflicting profile")
    marker = data / ".omi-primary-publication"
    if not marker.exists():
        temporary = data / (".publish-" + uuid4().hex)
        exclusive(temporary, publication.encode("ascii"))
        # Atomic and exclusive on NTFS. A partial marker never becomes visible.
        temporary.rename(marker)
    if marker.read_text(encoding="ascii").strip() != publication:
        raise RuntimeError("Conflicting publication")


PROBE = """
import sys,time
from pathlib import Path
from sqlalchemy import text
from app.config import settings
from app.db.session import engine, SessionLocal, journal_maintenance_sessions
from app.db.migrations import get_database_revision
from app.db.postgres_coordination import PostgresWriterLease
from app.settings.store import get_setting_payload, save_setting_payload
from app.config import PROJECT_ROOT
assert PROJECT_ROOT == Path.cwd()
assert str(settings.postgres_publication_id) == sys.argv[1]
assert get_database_revision(existing_only=True) == sys.argv[2]
with SessionLocal() as db:
    assert db.scalar(text("SELECT current_user")) == 'omi_app'
    if sys.argv[3] == 'write':
        save_setting_payload(db, 'omi.rehearsal', {'id':sys.argv[1]})
    elif sys.argv[3] == 'read':
        assert get_setting_payload('omi.rehearsal', db=db, fallback_on_error=False) == {'id':sys.argv[1]}
    else:
        assert db.scalar(text("SELECT EXISTS(SELECT FROM job_run)")) == (sys.argv[3] != "empty")
        assert not db.scalar(text("SELECT has_table_privilege('job_run','INSERT')"))
        assert not db.scalar(text("SELECT has_schema_privilege('stage','USAGE')"))
        assert db.scalar(text("SELECT count(*) FROM taiwan_quote_contract_snapshot WHERE captured_at IS NULL")) == int(sys.argv[4])
with journal_maintenance_sessions() as factory, factory() as db:
    assert db.scalar(text("SELECT current_user")) == 'omi_retention'
lease=PostgresWriterLease.acquire(engine, settings.postgres_publication_id,time.monotonic()+20)
lease.driver.rollback()
lease.driver.close()
print('verified')
"""


def probe(directory, profile, action, unknown=0):
    env = dict(os.environ, PYTHONPATH=str(directory / "backend"))
    for key in ("DATABASE_URL", "OMI_STAGE_PASSWORD","POSTGRES_PUBLICATION_ID","POSTGRES_JOURNAL_MAINTENANCE_URL"):
        env.pop(key, None)
    result = subprocess.run([sys.executable, "-B", "-c", PROBE, profile["publication"], head_revision(), action, str(unknown)],
                            env=env, cwd=directory, capture_output=True, text=True, timeout=60)
    if result.returncode or not result.stdout.strip().endswith("verified"):
        frames = re.findall(r'File "[^"]*[\\/]([^"\\/]+)", line (\d+)', result.stderr)
        raise RuntimeError(f"Application check failed {action}: {frames[-6:]}")


def rehearse(root, profile, password):
    attempt = uuid4().hex
    recovery = dict(profile, database="omi_recovery_" + attempt, publication=str(uuid4()))
    folder = root / ("recovery-" + attempt)
    bundle = archive(folder)
    print("archived", folder.name, flush=True)
    admin(profile, f"CREATE DATABASE {recovery['database']} OWNER omi_loader TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';")
    engine = sa.create_engine(sa.URL.create("postgresql+psycopg",username="omi_loader",password=password,
        host="127.0.0.1",port=local_port(profile["container"]),database=recovery["database"]), hide_parameters=True)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA stage")
        conn.exec_driver_sql("REVOKE ALL ON SCHEMA stage FROM PUBLIC")
        if upgrade_catalog(conn) != head_revision():
            raise ValueError("Catalog drift")
        receipt(conn, recovery["publication"], bundle, digest(Path(__file__)), digest(ROOT / "backend/app/db/session.py"))
    engine.dispose()
    grants(recovery, read_only=True)
    install(folder, recovery)
    check_archive(folder)
    probe(folder, recovery, "empty")
    grants(recovery)
    probe(folder, recovery, "write")
    probe(folder, recovery, "read")
    result = dict(bundle=folder.name, manifest_sha256=bundle, revision=head_revision(),
                  fixture=recovery["database"], separate_process_readback=True, production=False)
    save(root / ("rollback-" + attempt + ".json"), result)
    print(json.dumps(result))


def require_frozen(root, publication):
    import sqlite3
    import time
    from contextlib import closing
    from app.config import DEFAULT_DB_PATH
    final = root / "final"
    frozen = json.loads((final / "lock.json").read_bytes())
    if (not re.fullmatch("[0-9a-f]{32}", frozen["nonce"])
            or (final / ("release-" + frozen["nonce"])).exists()
            or abs(time.time() - (final / "heartbeat").stat().st_mtime) > 20
            or (ROOT / "data/.omi-pg-freeze").read_text(encoding="ascii").strip() != publication):
        raise RuntimeError("Lost writer freeze")
    with closing(sqlite3.connect(DEFAULT_DB_PATH.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
        else:
            raise RuntimeError("Source no longer reserved")


def publish(root, record, password, *, applied, rollback):
    """Commit publication once. Credentials and marker installed only after reconciliation."""
    import omi_postgres_import as im
    from omi_postgres_compare import replay
    from omi_postgres_publish import require_private_guards

    if not re.fullmatch(r"applied-delta-[a-f0-9]{32}\.json", applied) or not re.fullmatch(
            r"rollback-[a-f0-9]{32}\.json", rollback):
        raise ValueError("Exact receipts required")
    profile = json.loads(_dpapi((root / "release.dpapi").read_bytes(), protect=False))
    publication = profile["publication"]
    require_frozen(root, publication)
    recovery = json.loads((root / rollback).read_bytes())
    applied_result = json.loads((root / applied).read_bytes())
    bundle = root / rollback.replace("rollback-", "recovery-").removesuffix(".json")
    if (recovery["bundle"] != bundle.name or not recovery["separate_process_readback"]
            or digest(bundle / "manifest.json") != recovery["manifest_sha256"]
            or recovery["revision"] != head_revision()):
        raise ValueError("Unverified application fallback")
    check_archive(bundle)
    baseline = json.loads((root / "snapshot.json").read_text(encoding="utf-8-sig"))
    final = json.loads((root / "final/snapshot.json").read_bytes())
    tables = im.inventory()
    if (baseline["sha256"] != applied_result["baseline"] or final["sha256"] != applied_result["final"]
            or applied_result["tables"] != len(tables) or applied_result["scope"] != "private_final_backup"
            or final["integrity_check"] != "ok" or final["snapshot"]["revision"] != im.REVISION
            or not Path(final["source"]).samefile(ROOT / "data/open_market_intelligence.db")
            or (root / "final/snapshot.db").stat().st_size != final["size_bytes"]
            or profile["container"] != record["container"] or profile["database"] != record["database"]):
        raise ValueError("Frozen backup or target drift")
    port = local_port(record["container"])
    def connect():
        return im.connect(record["id"], port, password, autocommit=False)
    engine = sa.create_engine("postgresql+psycopg://", creator=connect, poolclass=sa.pool.NullPool,
                              hide_parameters=True)
    audit = root / ("reconciled-" + publication + ".json")
    with engine.begin() as conn:
        if not conn.exec_driver_sql(f"SELECT pg_try_advisory_xact_lock({im.LOCK})").scalar_one():
            raise RuntimeError("Migration active")
        conn.exec_driver_sql("LOCK TABLE omi_release.main_publication IN EXCLUSIVE MODE")
        system, db, revision = conn.exec_driver_sql("""SELECT system_identifier,current_database(),version_num
            FROM pg_control_system(),omi.omi_pg_revision""").one()
        if (str(system) != str(record["system"]) or db != record["database"] or revision != head_revision()
                or tuple(conn.exec_driver_sql("SELECT baseline,final FROM stage._applied_delta").one())
                != (baseline["sha256"], final["sha256"])
                or set(conn.exec_driver_sql("SELECT relation FROM stage._typed_complete").scalars()) != set(tables)
                or conn.exec_driver_sql("SELECT EXISTS(SELECT FROM pg_constraint WHERE connamespace="
                                        "'omi'::regnamespace AND NOT convalidated)").scalar_one()):
            raise RuntimeError("Final private database mismatch")
        prior = conn.exec_driver_sql("""SELECT publication_id::text,frozen_source_sha256,reconciliation_sha256,
                                           rollback_rehearsal_sha256 FROM omi_release.main_publication""").first()
        if not prior:
            require_private_guards(conn.connection.driver_connection)
            checks = replay(root / "final/snapshot.db", im.source_connection, connect, tables,
                            im.identity_for(tables, baseline["sha256"]), typed=True, final_hash=final["sha256"])
            unknown = conn.exec_driver_sql("""SELECT count(*) FROM omi_release.quote_clock_evidence
                WHERE phase='pg_temp' AND capture_zone='unknown'""").scalar_one()
            if checks["pending_bar_tables"]:
                raise ValueError("Incomplete market readback")
            report = dict(samples=checks, applied_sha256=digest(root / applied), frozen_source=final["sha256"],
                          rows=applied_result["rows"], unknown=unknown, publication=publication,
                          max_job_id=conn.exec_driver_sql("SELECT max(id) FROM omi.job_run").scalar_one())
            if not audit.exists():
                save(audit, report)
            if json.loads(audit.read_bytes()) != report:
                raise RuntimeError("Reconciliation drift")
            require_frozen(root, publication)
            receipt(conn, publication, final["sha256"], digest(audit), digest(root / rollback))
        elif tuple(prior) != (publication, final["sha256"], digest(audit), digest(root / rollback)):
            raise ValueError("Conflicting publication")
    engine.dispose()
    report = json.loads(audit.read_bytes())
    print(json.dumps(report), flush=True)
    grants(profile, read_only=True)
    require_frozen(root, publication)
    install(ROOT, profile)
    probe(ROOT, profile, "verify", report["unknown"])
    print("READ_ONLY_PUBLICATION_VERIFIED", flush=True)


def enable_writes(root, record):
    profile = json.loads(_dpapi((root / "release.dpapi").read_bytes(), protect=False))
    if profile["database"] != record["database"] or profile["container"] != record["container"]:
        raise RuntimeError("Target drift")
    publication = profile["publication"]
    audit = root / ("reconciled-" + publication + ".json")
    require_frozen(root, publication)
    if admin(profile, "SELECT publication_id::text||':'||reconciliation_sha256 FROM omi_release.main_publication") != (
            publication + ":" + digest(audit)):
        raise RuntimeError("Publication evidence mismatch")
    probe(ROOT, profile, "verify", json.loads(audit.read_bytes())["unknown"])
    subprocess.run(["docker", "update", "--restart", "unless-stopped", profile["container"]],
                   capture_output=True, check=True, timeout=30)
    grants(profile)
    print("PG_WRITER_ENABLED", publication)



def restore_test(root, record, pg, password, backup_dir):
    """Export one PG snapshot. Restore to a fresh, unprivileged database and compare counts."""
    import psycopg
    import shutil
    import time
    from omi_postgres_import import ident
    profile = json.loads(_dpapi((root / "release.dpapi").read_bytes(), protect=False))
    if (profile["container"] != record["container"] or profile["database"] != pg.info.dbname
            or not backup_dir.is_dir() or backup_dir.is_symlink() or any(backup_dir.iterdir())
            or shutil.disk_usage(backup_dir).free < 250 * 1024**3):
        raise ValueError("Unverified backup target or insufficient capacity")
    port = local_port(profile["container"])
    attempt = uuid4().hex
    recovery = dict(profile, database="omi_restore_" + attempt)
    target = backup_dir / (attempt + ".dump")
    docker = ["docker", "exec", "-i", "-u", "postgres", profile["container"]]
    started = time.monotonic()

    def measure(conn):
        names = conn.execute("""SELECT schemaname,tablename FROM pg_tables WHERE schemaname IN ('omi','omi_release')
                                ORDER BY 1,2""").fetchall()
        totals = {}
        for schema, name in names:
            totals[schema + "." + name] = conn.execute(
                f"SELECT count(*) FROM {ident(schema)}.{ident(name)}").fetchone()[0]
        publication = conn.execute("""SELECT publication_id::text,revision,frozen_source_sha256,
            reconciliation_sha256,rollback_rehearsal_sha256 FROM omi_release.main_publication""").fetchall()
        if len(publication) != 1 or publication[0][0] != profile["publication"]:
            raise RuntimeError("Wrong backup identity")
        return dict(counts=totals, publication=publication)

    with pg.transaction():
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snap = pg.execute("SELECT pg_export_snapshot()").fetchone()[0]
        print("SNAPSHOT_EXPORTED", attempt, flush=True)
        with target.open("xb") as out:
            result = subprocess.run([*docker, "pg_dump", "-Fc", "-Z1", "--snapshot", snap,
                                     "-n", "omi", "-n", "omi_release", "-d", pg.info.dbname],
                                    stdout=out, stderr=subprocess.PIPE, timeout=10800)
            if result.returncode:
                raise RuntimeError("Incomplete PostgreSQL backup")
            os.fsync(out.fileno())
        before = measure(pg)
    meta = dict(file=target.name, bytes=target.stat().st_size, sha256=digest(target),
                database=recovery["database"], backup_seconds=round(time.monotonic() - started, 3))
    save(backup_dir / "backup.json", dict(**meta, **before))
    print("BACKUP_VERIFIED", meta, flush=True)
    admin(profile, f"CREATE DATABASE {recovery['database']} OWNER omi_loader TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';")
    admin(recovery, f"REVOKE ALL ON DATABASE {recovery['database']} FROM PUBLIC;")
    with target.open("rb") as stream:
        result = subprocess.run([*docker, "pg_restore", "--exit-on-error", "--no-owner", "--no-privileges",
                                 "--role=omi_loader", "-d", recovery["database"]], stdin=stream,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=14400)
        if result.returncode:
            raise RuntimeError("PostgreSQL restore failed: " + str(result.returncode))
    with psycopg.connect(host="127.0.0.1", port=port, dbname=recovery["database"], user="omi_loader",
                         password=password, options="-c default_transaction_read_only=on") as restored:
        if measure(restored) != before or restored.execute("""SELECT EXISTS(SELECT FROM pg_constraint
                WHERE connamespace='omi'::regnamespace AND NOT convalidated)""").fetchone()[0]:
            raise ValueError("Restore validation failed")
        if restored.execute("""SELECT database_oid=(SELECT oid FROM pg_database WHERE datname=current_database())
                FROM omi_release.main_publication""").fetchone()[0]:
            raise ValueError("Restored DB must require explicit re-publication")
    meta.update(restored=True, tables=len(before["counts"]), total_seconds=round(time.monotonic()-started, 3))
    save(backup_dir / "restore.json", meta)
    print(json.dumps(meta))



def main():
    import omi_postgres_import as im
    action, directory, container, system, *options = sys.argv[1:]
    root = Path(directory).resolve(strict=True)
    record = json.loads((root / "stage.json").read_text(encoding="utf-8-sig"))
    if (record["container"] != container or str(record["system"]) != system
            or record["database"] != "omi_stage_" + record["id"] or not __debug__):
        raise ValueError("Invalid checked register")
    secret = os.environ.pop("OMI_STAGE_PASSWORD")
    with im.connect(record["id"], local_port(container), secret) as pg:
        if str(pg.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0]) != system:
            raise ValueError("Unrecognized cluster")
        if action == "Rehearse":
            rehearse(root, provision(root, record, pg), secret)
        elif action == "PublishReadOnly":
            publish(root, record, secret, applied=options[0], rollback=options[1])
        elif action == "EnableWrites":
            enable_writes(root, record)
        elif action == "RestoreTest":
            restore_test(root, record, pg, secret, Path(options[0]))
        else:
            raise ValueError("Invalid action")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        sites = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__)
                 if Path(frame.filename).resolve() == Path(__file__).resolve()]
        raise SystemExit(f"Release failed: {type(exc).__name__}, sqlstate={getattr(exc,'sqlstate',None)}, "
                         f"lines={sites}") from None
