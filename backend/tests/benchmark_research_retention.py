"""Read six complete legacy proposals, run 0112 only on a disposable WAL database."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.db.models import utc_now
from app.jobs.research_retention import run_cycle
from app.research import trade_journal as journal
from app.research.candidate_store import candidates
from test_research_retention import install_reference_owners
from test_research_trade_journal import MIGRATION_PATH, migration


def benchmark(source):
    with TemporaryDirectory() as directory, closing(sqlite3.connect(source.resolve(strict=True).as_uri()+"?mode=ro", uri=True)) as reader:
        reader.execute("PRAGMA query_only=ON")
        reader.execute("PRAGMA foreign_keys=ON")
        assert reader.execute("PRAGMA foreign_keys").fetchone() == (1,)
        path = Path(directory) / "isolated.sqlite"
        engine = create_engine("sqlite:///" + path.as_posix(), poolclass=NullPool)
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        install_reference_owners(engine)
        baseline = {}
        sizes = []
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration().upgrade()
            migration(MIGRATION_PATH.with_name("20261030_0095_conditional_candidates.py")).upgrade()
            receipts = []
            conn.exec_driver_sql("""CREATE INDEX ix_research_proposal_market_symbol_head ON research_trade_proposal_version
                (json_extract(payload_json,'$.market'),json_extract(payload_json,'$.symbol'),creation_id,revision,recorded_at)""")
            for (rid,) in reader.execute("""SELECT p.revision_id FROM research_proposal_list_revision p
                    JOIN research_proposal_active_retirement r USING(revision_id)
                    WHERE p.market='TW' AND p.origin='OMI_SCREEN' AND p.revision=1 LIMIT 6""").fetchall():
                fields = "revision_id,creation_id,revision,supersedes,recorded_at,effective_at,payload_json,payload_hash"
                table = "research_trade_proposal_version"
                row = reader.execute(f"SELECT {fields} FROM {table} WHERE revision_id=?", (rid,)).fetchone()
                conn.exec_driver_sql(f"INSERT INTO {table} ({fields}) VALUES ({','.join('?' for _ in row)})", row)
                receipts.append(reader.execute("SELECT * FROM research_proposal_active_retirement WHERE revision_id=?", (rid,)).fetchone())
                with Session(bind=conn) as db:
                    version = journal._decode(conn.exec_driver_sql(f"SELECT {fields} FROM {table} WHERE revision_id=?", (rid,)).one())
                    baseline[version.creation_id] = (rid,version.evidence_hash)
                    sizes.append(conn.exec_driver_sql(
                        "SELECT octet_length(payload_json) FROM research_trade_proposal_version WHERE revision_id=?", (rid,)).scalar_one())
            migration(MIGRATION_PATH.with_name("20261121_0107_research_list_projection.py")).upgrade()
            conn.exec_driver_sql("INSERT INTO research_proposal_active_retirement VALUES (?,?,?,?)", receipts)
            assert len(baseline) == 6
            for identity in list(baseline)[3:]:
                conn.execute(candidates.insert().values(id=identity, revision=1, candidate_id=identity, digest="fixture",
                    recorded_at=utc_now().isoformat(), payload=json.dumps({"raw":{"research_proposal":{"creation_id":identity}}})))
            migration(MIGRATION_PATH.with_name("20261211_0112_tw_screen_retention.py")).upgrade()
            conn.exec_driver_sql("CREATE TABLE bench_writer(tick INTEGER)")
        stop = Event()
        waits, busy = [], []
        def foreground():
            with closing(sqlite3.connect(path, timeout=.25)) as other:
                while not stop.is_set():
                    start = monotonic()
                    try:
                        other.execute("INSERT INTO bench_writer VALUES (1)")
                        other.commit()
                        waits.append(monotonic()-start)
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc):
                            raise
                        busy.append(monotonic()-start)
                    stop.wait(.02)
        worker = Thread(target=foreground)
        worker.start()
        started, slices = monotonic(), []
        try:
            for _ in range(30):
                result = run_cycle(sessionmaker(engine), time_budget_seconds=1)
                assert not result["errors"], result
                slices.append(result)
                if result["backlog"]["phase"] == "settled":
                    break
            final = slices[-1]
            assert final["backlog"]["phase"] == "settled" and final["backlog"]["purged"] == final["backlog"]["encoded"] == 3, final
            with Session(engine) as db:
                for identity, (rid,digest) in list(baseline.items())[3:]:
                    version, = journal.list_versions(db, creation_id=identity, as_of=utc_now())
                    assert (version.revision_id,version.evidence_hash) == (rid,digest)
            timings = {name:round(sum(s["timings_seconds"].get(name,0) for s in slices),4)
                       for name in sorted({name for s in slices for name in s["timings_seconds"]})}
            return {"original_bytes": sizes, "backlog": final["backlog"], "seconds": round(monotonic()-started,3),
                    "timings_seconds":timings,
                    "writer_commits": len(waits), "writer_busy": len(busy), "max_writer_wait_ms": round(max(waits,default=0)*1000,2),
                    "max_cleanup_tx_ms": round(1000*max(s["max_transaction_seconds"] for s in slices),2),
                    "initial": slices[0]["initial"], "final": final["final"]}
        finally:
            stop.set()
            worker.join()
            engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    print(json.dumps(benchmark(parser.parse_args().database), indent=2))
