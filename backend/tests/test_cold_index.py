"""Archive read and recovery safety. No connection to the published DB."""

from datetime import datetime, timezone
from pathlib import Path
from hashlib import sha256
import runpy
from zipfile import ZipFile

import duckdb
import pytest

from app.db import cold_catalog, cold_index
from app.db.cold_read import matching
from app.db.market_history_files import file_hash, atomic_json
from app.config import settings
from app.raw_results.archive import _read


def make_file(db, folder, sql):
    data = folder / "temp.parquet"
    db.execute("COPY (" + sql + ") TO ? (FORMAT PARQUET)", [str(data)])
    path = data.rename(folder / (file_hash(data) + ".parquet"))
    return cold_index.register(folder, path)


def test_verified_pages_without_postgres(tmp_path, monkeypatch):
    name = "jp_daily_price"
    with duckdb.connect() as db:
        file = make_file(
            db,
            tmp_path,
            "select 3 as id,'5' as _source_xmin,'X' as symbol,'secret' as raw_payload_json",
        )
        index = make_file(
            db, tmp_path, "select 3::bigint as pk, 5::bigint as ver,0 as slot"
        )
    meta = dict(
        columns={"id": "integer", "symbol": "text", "raw_payload_json": "text"},
        files=[file],
        index=index,
        rows=1,
        table_oid="2",
        source_oid="1",
        xmax="7",
        before="2025-01-02",
        as_of="2025-01-02T01:00:00+00:00",
    )
    monkeypatch.setattr(cold_catalog, "enabled", lambda: True)
    monkeypatch.setattr(cold_index, "catalog", lambda name: (tmp_path, meta))
    page = cold_catalog.page(name)
    assert page["items"] == [{"id": 3, "symbol": "X"}]
    assert not cold_catalog.page(name, after="3", generation=page["generation"])[
        "items"
    ]
    with pytest.raises(FileExistsError):
        cold_catalog.page(name, generation="0" * 64)
    with pytest.raises(LookupError):
        cold_catalog.page("../unknown")
    assert matching(None, name, [(3, "5", 2, "1", "8")], ["symbol"]) == {
        3: {"symbol": "X"}
    }
    for key in [
        (3, "6", 2, "1", "8"),
        (3, "5", 3, "1", "8"),
        (3, "5", 2, "1", "6"),
        (3, "5", 2, "4", "8"),
    ]:
        assert not matching(None, name, [key], ["symbol"])
    (tmp_path / file["path"]).write_bytes(b"broken")
    assert not matching(None, name, [(3, "5", 2, "1", "8")], ["symbol"])
    with pytest.raises(ValueError):
        cold_catalog.page(name)


def test_raw_late_revision_and_older_shard(tmp_path):
    pub = "pub"
    cutoff = "2026-12-15T00:00:00+00:00"
    nextday = "2026-12-16T00:00:00+00:00"
    current = dict(
        contract="omi.raw-bodies.v1",
        status="verified",
        publication=pub,
        width=4096,
        maximum=2,
        cutoff=cutoff,
    )
    atomic_json(tmp_path / "current.json", current)

    def shard(path, day, items):
        path.mkdir(parents=True)
        z = path / "body.zip"
        with ZipFile(z, "w") as f:
            for pk, v, b in items:
                f.writestr(f"{pk}/{v}/{sha256(b).hexdigest()}", b)
        digest = file_hash(z)
        z = z.rename(path / (digest + ".zip"))
        atomic_json(
            path / "1.json",
            dict(
                publication=pub,
                cutoff=day,
                lo=1,
                hi=2,
                rows=len(items),
                source_oid="1",
                table_oid="2",
                xmax="5",
                sha256=digest,
                file=z.name,
                bytes=z.stat().st_size,
                mtime_ns=z.stat().st_mtime_ns,
            ),
        )

    shard(tmp_path / pub / "2026-12-15", cutoff, [(1, "4", b"old"), (2, "3", b"two")])
    shard(tmp_path / pub / "changes" / "new", nextday, [(1, "6", b"new")])
    atomic_json(
        tmp_path / "changes.json",
        dict(
            publication=pub,
            buckets={"1": [dict(cutoff=nextday, maximum=2, batch="new")]},
        ),
    )
    for pk, v, b in [(1, "6", b"new"), (2, "3", b"two")]:
        row = dict(
            id=pk,
            _version=v,
            _digest=sha256(b).hexdigest(),
            _size=3,
            _database="1",
            _table="2",
            _now="8",
            fetched_at=datetime(2026, 12, 13, tzinfo=timezone.utc),
        )
        assert _read(tmp_path, pub, row) == b.decode()


def test_daily_scheduler_registered_with_bounds(monkeypatch):
    from app.jobs.history_archive import add_history_archive_job
    from apscheduler.schedulers.background import BackgroundScheduler

    monkeypatch.setattr(settings, "market_history_cold_enabled", True)
    monkeypatch.setattr(settings, "postgres_publication_id", "fixture")
    scheduler = BackgroundScheduler()
    add_history_archive_job(scheduler)
    job = scheduler.get_job("cold_dataset_archive")
    assert (
        job.max_instances == 1
        and job.coalesce
        and str(job.trigger.timezone) == "Asia/Taipei"
    )


def test_image_refuses_changed_source_and_overwrite(tmp_path):
    ops = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "scripts/cold-recovery.py")
    )
    src = tmp_path / "input"
    dest = tmp_path / "dest"
    src.write_bytes(b"abc")
    expected = ops["transfer"](src, dest)
    src.write_bytes(b"bad")
    with pytest.raises(ValueError):
        ops["transfer"](src, dest, expected)
    assert dest.read_bytes() == b"abc"
