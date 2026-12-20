"""No production roots or databases in these archive checks."""

from datetime import datetime, date, timezone
from hashlib import sha256
import json
from pathlib import Path
import runpy
from uuid import uuid4
from zipfile import ZipFile
import pytest

from app.jobs import history_archive as roll
from app.dispatch.report_archive import archive_reports
from app.raw_results.archive import _read
from app.db.market_history_files import atomic_json, file_hash
from app.db.market_history_staging import history_staging
from app.db.market_history_publish import publish
from app.db.market_history_capture import range_filter
from app.db.market_history import _tw_snapshot
from app.db.models import MonthlyRevenue
from app.config import settings


def test_history_http_opt_in_is_per_request_and_never_a_public_flag(monkeypatch):
    from fastapi import Depends, FastAPI
    from app.db import session
    from app.db.cold_read import HistoricalQuery
    from test_research_trade_journal_http import OfflineClient, PREFIX

    app = FastAPI()

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    def mode(db=Depends(session.get_db)):
        return [db.info.get("archive_read", False), isinstance(db.query(MonthlyRevenue), HistoricalQuery)]

    client = OfflineClient(app)
    monkeypatch.setattr(settings, "market_history_cold_enabled", True)
    for path, params in (
        (PREFIX, {}), ("/api/market/history", {}), ("/api/us-market/bars", {"to_date": "2026-12-18"}),
        ("/api/jobs", {"status": "success"}), ("/api/system/provider-events", {}),
    ):
        assert client.get(path, **params).body == [True, True]
        assert client.request("POST", path, params=params).body == [False, False]
    assert client.get("/api/market/bars", archive_read="true").body == [False, False]
    assert client.get("/api/jobs", status="running").body == [False, False]
    monkeypatch.setattr(settings, "market_history_cold_enabled", False)
    assert client.get(PREFIX).body == [False, False]


@pytest.mark.parametrize("owned", [True, False])
def test_snapshot_reader_join_and_fail_closed(tmp_path, monkeypatch, caplog, owned):
    from concurrent.futures import Future
    from contextlib import contextmanager
    from app.db import market_history_capture as source
    from app.jobs import postgres_readers

    release = object() if owned else None
    monkeypatch.setattr(postgres_readers, "admitted_release", lambda: release)
    calls = []

    @contextmanager
    def pool(actual, width):
        assert actual is release and width == 1

        class Reader:
            def submit(self, func, *args):
                calls.append((func, args))
                future = Future()
                future.set_exception(TimeoutError("private-connection"))
                return future

        try:
            yield Reader()
        finally:
            calls.append("joined")

    monkeypatch.setattr(postgres_readers, "reader_pool", pool)

    def capture(*args):
        calls.append(("direct", args))

    monkeypatch.setattr(source, "capture", capture)
    args = tmp_path, "publication", "US", date(2026, 12, 15)
    if owned:
        atomic_json(tmp_path / "capture-progress.json", {"current": "market_intraday_bar"})
        with pytest.raises(TimeoutError):
            roll._capture_snapshot(*args)
        assert calls == [(capture, (roll.PROJECT_ROOT, *args)), "joined"]
        assert "table=market_intraday_bar" in caplog.text
        assert "private-connection" not in caplog.text
    else:
        roll._capture_snapshot(*args)
        assert calls == [("direct", (roll.PROJECT_ROOT, *args))]


def test_history_staging_is_private_and_separate_from_test_retention(tmp_path):
    with pytest.raises(ValueError, match="prefix"):
        history_staging(tmp_path, prefix="../out-")
    assert not (tmp_path / "data").exists()
    with history_staging(tmp_path, prefix="cold-index-") as first, history_staging(tmp_path, prefix="rolling-") as second:
        paths = Path(first), Path(second)
        assert paths[0] != paths[1]
        assert all(path.parent == tmp_path / "data" / "market-history-staging" for path in paths)
        (paths[0] / "synthetic.csv").write_text("a,b", encoding="utf-8")
        assert not (tmp_path / "tmp").exists()
    assert not any(path.exists() for path in paths)


def test_revision_queue_rejects_unexpected_parent(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts" / "roll-market-history.py"
    queue = runpy.run_path(str(script))["queue_revision"]
    folder = tmp_path / "rolling"
    folder.mkdir()
    state = folder / "state.json"
    atomic_json(
        state,
        dict(
            contract=roll.CONTRACT,
            enabled=True,
            through={"US": "2026-12-15"},
            generation="current",
            publication="p",
            pending=None,
            recheck=[],
        ),
    )
    catalog = {"partitions": {"US/market_intraday_bar/2026-12-15": {}}}
    monkeypatch.setitem(queue.__globals__, "_active", lambda root: ("current", catalog))
    args = tmp_path, "p", "US", date(2026, 12, 15)
    with pytest.raises(ValueError):
        queue(*args, "other")
    queue(*args, "current", deferred=True)
    assert json.loads(state.read_bytes())["pending"] is None
    queue(*args, "current")
    data = json.loads(state.read_bytes())
    assert data["pending"]["kind"] == "revision" and len(data["recheck"]) == 1
    with pytest.raises(ValueError):
        queue(*args, "current")


def test_sharded_archive_preserves_null_and_multiline(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    module = runpy.run_path(str(scripts / "archive-cold-datasets.py"))
    folder = tmp_path / "output"
    folder.mkdir()
    header = "id,content,_source_xmin\n"
    blocks = []
    for n, row in enumerate(['1,"two\nlines",5\n', "2,\\N,7\n"]):
        path = tmp_path / f"part{n}.csv"
        path.write_bytes((header + row).encode())
        blocks.append(dict(source=path.name, rows=1))
    meta = dict(rows=2, columns=dict(id="integer", content="text"), blocks=blocks)
    result = module["publish"](tmp_path / "source.csv", meta, folder)
    assert result["distinct_keys"] == 2 and module["valid_files"](folder, result)
    (folder / result["parts"][0]["file"]).write_bytes(b"changed")
    assert not module["valid_files"](folder, result)


def test_rolling_dates_and_late_revision():
    state = dict(
        through=dict(TW="2026-12-16", US="2026-12-15"), recheck=[], publication="p"
    )
    assert (
        roll.next_scope(state, datetime.fromisoformat("2026-12-17T00:30:00+08:00"))
        is None
    )
    now = datetime.fromisoformat("2026-12-17T13:00:01+08:00")
    scope = dict(region="US", day="2026-12-16")
    assert roll.next_scope(state, now) == dict(scope, kind="roll")
    state["pending"] = dict(scope, kind="roll", run_id="r")
    manifest = dict(run_id="r", refresh_scope=scope, publication="p", as_of="stamp")
    with pytest.raises(ValueError):
        roll._advance(state, "wrong", dict(manifest, run_id="other"))
    roll._advance(state, "new", manifest)
    assert state["generation"] == "new" and roll.next_scope(state, now) is None
    state["through"] = dict(TW="2026-12-17", US="2026-12-17")
    assert roll.next_scope(state, now.replace(day=18)) == dict(scope, kind="revision")
    assert "-04:00" in range_filter("market_intraday_bar", "US", date(2026, 3, 8))
    assert "-05:00" in range_filter("market_intraday_bar", "US", date(2026, 3, 8))


def test_publish_rejects_parent_switch(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    atomic_json(
        run / "capture.json", dict(status="captured", refresh_scope={"region": "TW"})
    )
    pointer = tmp_path / "market-history.json"
    atomic_json(pointer, {"sha256": "other"})
    with pytest.raises(ValueError, match="Concurrent"):
        publish(tmp_path, run, expected_parent="previous")
    assert json.loads(pointer.read_bytes()) == {"sha256": "other"}


def test_scheduler_opt_in(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    monkeypatch.setattr(settings, "market_history_cold_enabled", False)
    roll.add_history_archive_job(scheduler)
    assert not scheduler.get_jobs()
    monkeypatch.setattr(settings, "postgres_publication_id", "p")
    monkeypatch.setattr(settings, "market_history_cold_enabled", True)
    roll.add_history_archive_job(scheduler)
    assert scheduler.get_job("market_history_archive").max_instances == 1


def test_archived_raw_identity(tmp_path):
    publication = "fixture"
    cutoff = "2026-01-02T00:00:00+00:00"
    body = "測試".encode()
    digest = sha256(body).hexdigest()
    row = dict(
        id=3,
        fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        _table="2",
        _database="1",
        _version="5",
        _digest=digest,
        _size=len(body),
        _now="9",
    )
    folder = tmp_path / publication / "2026-01-02"
    folder.mkdir(parents=True)
    archive = folder / "test.zip"
    with ZipFile(archive, "w") as f:
        f.writestr(f"3/5/{digest}", body)
    filehash = file_hash(archive)
    archive = archive.rename(folder / (filehash + ".zip"))
    atomic_json(
        tmp_path / "current.json",
        dict(
            contract="omi.raw-bodies.v1",
            status="verified",
            publication=publication,
            width=4096,
            maximum=3,
            cutoff=cutoff,
        ),
    )
    atomic_json(
        folder / "1.json",
        dict(
            publication=publication,
            cutoff=cutoff,
            table_oid="2",
            source_oid="1",
            xmax="8",
            lo=1,
            hi=3,
            rows=1,
            sha256=filehash,
            file=archive.name,
            bytes=archive.stat().st_size,
            mtime_ns=archive.stat().st_mtime_ns,
        ),
    )
    assert _read(tmp_path, publication, row) == body.decode()
    for change in [
        dict(_table="9"),
        dict(_database="7"),
        dict(_now="7"),
        dict(_size=0),
        dict(id=4),
        dict(fetched_at=datetime.fromisoformat(cutoff)),
    ]:
        assert _read(tmp_path, publication, dict(row, **change)) is None
    with pytest.raises(KeyError):
        _read(tmp_path, publication, dict(row, _version="6"))
    archive.write_bytes(b"broken")
    assert _read(tmp_path, publication, row) is None


def test_snapshot_must_be_pinned(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "postgres_publication_id", "fixture")
    folder = tmp_path / "datasets" / "TW" / "monthly_revenue" / "fixture" / "2026-01-01"
    folder.mkdir(parents=True)
    atomic_json(folder / "verified.json", {})
    atomic_json(
        folder.parents[2] / "current.json",
        {"monthly_revenue": {"before": folder.name, "sha256": "incorrect"}},
    )
    with pytest.raises(ValueError, match="digest"):
        _tw_snapshot(tmp_path, MonthlyRevenue)


def test_reports_only_sealed_deliveries(tmp_path):
    source = tmp_path / "source"
    reports = tmp_path / "reports"
    reports.mkdir()
    delivery = source / str(uuid4())
    delivery.mkdir(parents=True)
    atomic_json(delivery / "snapshot.json", dict(content="ok", attachments={}))
    fields = dict(
        delivery_id=delivery.name,
        phase="close",
        report_date="2026-01-01",
        snapshot_sha256=file_hash(delivery / "snapshot.json"),
        content_sha256=sha256(b"ok").hexdigest(),
    )
    atomic_json(delivery / "attempt.json", fields)
    atomic_json(delivery / "receipt.json", dict(fields, status="sent"))
    day = date(2026, 1, 2)
    assert archive_reports(source, reports, date(2026, 1, 1))["skipped"] == 1
    assert archive_reports(source, reports, day)["copied"] == 1
    assert archive_reports(source, reports, day)["reused"] == 1
    (delivery / "snapshot.json").write_text("{}")
    with pytest.raises(ValueError):
        archive_reports(source, reports, day)
