from datetime import date
from hashlib import sha256
import json
from types import SimpleNamespace

import duckdb
import pytest
from sqlalchemy import column

from app.db import market_history as history


DAY = date(2020, 2, 3)
DAY2 = date(2020, 2, 4)


class Model:
    __tablename__ = "market_intraday_bar"
    id = column("id")


class Page:
    def __init__(self, data):
        self.data = data

    def all(self):
        return self.data


class Query:
    def __init__(self, session):
        self.session = session
        self.source = {"id": 1, "price": 10}
        self.ids = [(DAY, 1, "7", 123, "50", "42")]
        self.full = [(SimpleNamespace(id=1, price=10), 1, "7", 123)]
        self.column_descriptions = [{"expr": Model.id}]

    def all(self):
        return [(r[0],) for r in self.full]

    def with_entities(self, *args):
        return Page(self.ids)

    def add_columns(self, *args):
        return Page(self.full)


@pytest.fixture
def warehouse(tmp_path, monkeypatch):
    root = tmp_path / "history"
    folder = root / "TW" / Model.__tablename__ / ("period=" + str(DAY))
    folder.mkdir(parents=True)
    f = folder / "temp.parquet"
    with duckdb.connect() as con:
        con.execute(
            "COPY (SELECT 1 id,10 price,'7' _source_xmin) TO ? (FORMAT PARQUET)",
            [str(f)],
        )
    digest = sha256(f.read_bytes()).hexdigest()
    file = f.rename(folder / (digest + ".parquet"))
    token = "/".join(("TW", Model.__tablename__, str(DAY)))
    part = dict(
        path=file.relative_to(root).as_posix(),
        sha256=digest,
        mtime_ns=file.stat().st_mtime_ns,
        bytes=file.stat().st_size,
    )
    manifest = {
        "status": "verified",
        "publication": "test",
        "source_oid": "42",
        "snapshot_xmax": "43",
        "datasets": {
            Model.__tablename__: {
                "table_oid": "123",
                "columns": {"id":"INTEGER","price":"DOUBLE","_source_xmin":"VARCHAR"},
                "local_exclusive_cutoff": {"TW": "2020-02-04"},
            }
        },
        "partitions": {token: part},
    }
    encoded = json.dumps(manifest).encode()
    (root / "manifests").mkdir()
    (root / "manifests/one.json").write_bytes(encoded)
    pointer = dict(
        contract="omi.market-history.v1",
        publication="test",
        manifest="manifests/one.json",
        sha256=sha256(encoded).hexdigest(),
    )
    (root / "market-history.json").write_text(json.dumps(pointer), "utf-8")
    monkeypatch.setattr(
        history,
        "settings",
        SimpleNamespace(
            market_history_cold_enabled=True,
            postgres_publication_id="test",
            cold_category_path=lambda category: root,
        ),
    )
    session = SimpleNamespace(
        info={},
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    return Query(session), file


def read(q, end=DAY):
    with history.historical_request(q.session, "TW", end):
        return [
            row[0].price
            for row in history.history_rows(
                q,
                region="TW",
                start=DAY,
                end=DAY,
                anchor=column("day"),
                slots=[(0, Model)],
            )
        ]


def test_revision_new_row_deleted_membership_and_hot_merge(warehouse):
    q, _ = warehouse
    assert read(q) == [10]
    assert q.session.info["market_history_last_read"]["archive_rows"] == 1
    q.ids += [(DAY2, 2, "9", 123, "50", "42")]
    q.full += [(SimpleNamespace(price=20), 2, "9", 123)]
    assert read(q, DAY2) == [10, 20]
    assert q.session.info["market_history_last_read"] == dict(
        archive_rows=1, hot_rows=1, reason="hot_or_revision_mismatch"
    )
    q.ids = [(DAY, 1, "15", 123, "50", "42")]
    q.full = [(SimpleNamespace(price=30), 1, "15", 123)]
    assert read(q) == [30]
    assert q.session.info["market_history_last_read"]["archive_rows"] == 0
    q.ids = []
    assert read(q) == []
    assert q.session.info["market_history_last_read"]["reason"] == "empty"


def test_failed_owned_preparation_uses_ssd_without_retry(warehouse, monkeypatch):
    query, _ = warehouse
    calls = []

    def fail_connection(*args, **kwargs):
        calls.append(True)
        raise OSError("native dependency unavailable")

    monkeypatch.setattr(history, "_reader_preparation", "not_requested")
    monkeypatch.setattr(duckdb, "connect", fail_connection)
    history.prepare_owned_history_reader()
    history.prepare_owned_history_reader()
    assert calls == [True]
    assert history.history_reader_preparation() == "unavailable"
    assert read(query) == [10]
    assert query.session.info["market_history_last_read"] == dict(
        archive_rows=0, hot_rows=1, reason="reader_initialization_failed"
    )
    assert calls == [True]


@pytest.mark.parametrize(
    "failure", ["missing_manifest", "missing_file", "incomplete_file"]
)
def test_fallback_resets_previous_hit(warehouse, failure):
    q, file = warehouse
    assert read(q) == [10]
    if failure == "missing_manifest":
        (file.parents[3] / "market-history.json").unlink()
    elif failure == "missing_file":
        file.unlink()
    else:
        file.write_bytes(b"partial")
    assert read(q) == [10]
    metrics = q.session.info["market_history_last_read"]
    assert metrics["archive_rows"] == 0 and metrics["hot_rows"] == 1
    assert metrics["reason"] in ("partition_unavailable", "manifest_unavailable")


def test_current_warmup_and_unscoped_trade_do_not_probe_hdd(warehouse, monkeypatch):
    q, _ = warehouse

    def forbidden(*args):
        pytest.fail("current or implicit traffic touched HDD")

    monkeypatch.setattr(history, "_catalog", forbidden)
    assert read(q, date.max) == [10]
    assert (
        history.history_rows(
            q, region="TW", start=DAY, end=DAY, anchor=column("day"), slots=[(0, Model)]
        )[0][0].price
        == 10
    )
    assert q.session.info["market_history_last_read"]["archive_rows"] == 0


def test_different_database_oid_and_wrapped_epoch_use_hot(warehouse):
    q, _ = warehouse
    for xmax, oid in [("50", "999"), (str(2**31 + 44), "42")]:
        q.ids = [(DAY, 1, "7", 123, xmax, oid)]
        assert read(q) == [10]
        assert (
            q.session.info["market_history_last_read"]["reason"]
            == "source_identity_or_epoch"
        )


def test_partition_batch_preserves_membership_order_nulls_and_scope(
    warehouse, monkeypatch
):
    q, file = warehouse
    root = file.parents[3]
    folder = file.parent.with_name(f"period={DAY2}")
    folder.mkdir()
    tmp = folder / "temp.parquet"
    with duckdb.connect() as conn:
        # ID 1 also appears here, but PG chose it from DAY, not DAY2.
        conn.execute(
            "COPY (SELECT * FROM (VALUES (1, 99, '7'), (2, NULL, '8')) "
            "t(id, price, _source_xmin)) TO ? (FORMAT PARQUET)",
            [str(tmp)],
        )
    digest = sha256(tmp.read_bytes()).hexdigest()
    other = tmp.rename(folder / (digest + ".parquet"))
    manifest_file = root / "manifests/one.json"
    manifest = json.loads(manifest_file.read_bytes())
    manifest["partitions"][f"TW/{Model.__tablename__}/{DAY2}"] = dict(
        path=other.relative_to(root).as_posix(),
        sha256=digest,
        mtime_ns=other.stat().st_mtime_ns,
        bytes=other.stat().st_size,
    )
    encoded = json.dumps(manifest).encode()
    manifest_file.write_bytes(encoded)
    pointer_file = root / "market-history.json"
    pointer = json.loads(pointer_file.read_bytes())
    pointer["sha256"] = sha256(encoded).hexdigest()
    pointer_file.write_text(json.dumps(pointer), "utf-8")
    q.ids.insert(0, (DAY2, 2, "8", 123, "50", "42"))
    q.full.insert(0, (SimpleNamespace(price=None), 2, "8", 123))
    scans = []
    connections = []
    connect = duckdb.connect

    class CountingConnection:
        def __enter__(self):
            self.conn = connect(config={"threads": 1})
            connections.append(self.conn)
            return self

        def execute(self, sql, *args):
            if "read_parquet" in sql:
                scans.append(args[0][0])
            return self.conn.execute(sql, *args)

        def __exit__(self, *args):
            self.conn.close()

    monkeypatch.setattr(duckdb, "connect", lambda **kw: CountingConnection())

    def page():
        return [
            row[0].price
            for row in history.history_rows(
                q,
                region="TW",
                start=DAY,
                end=DAY2,
                anchor=column("day"),
                slots=[(0, Model)],
            )
        ]

    with history.historical_request(q.session, "TW", DAY2):
        assert page() == [None, 10]
        assert q.session.info["market_history_last_read"]["archive_rows"] == 2
        assert len(scans) == 1 and set(scans[0]) == {str(file), str(other)}
        with history.historical_request(q.session, "TW", None):
            assert page() == [None, 10]
            assert q.session.info["market_history_last_read"]["reason"] == "hot_request"
        assert page() == [None, 10]
        assert len(connections) == 1 and len(scans) == 2
        other.unlink()
        assert page() == [None, 10]
        assert (
            q.session.info["market_history_last_read"]["reason"]
            == "partition_unavailable"
        )
    assert "market_history_request" not in q.session.info
    with pytest.raises(duckdb.ConnectionException):
        connections[0].execute("SELECT 1")


def test_reject_reparse_partition_and_noncanonical_location(warehouse, monkeypatch):
    q, file = warehouse
    original = history.Path.lstat

    def junction(path):
        if path == file.parent:
            return SimpleNamespace(
                st_mode=original(path).st_mode,
                st_file_attributes=history.stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(history.Path, "lstat", junction)
        assert read(q) == [10]
        assert (
            q.session.info["market_history_last_read"]["reason"]
            == "partition_unavailable"
        )
    with pytest.raises(ValueError, match="partition path"):
        history._partition_file(
            file.parents[1],
            "TW",
            Model.__tablename__,
            str(DAY),
            {"sha256": file.stem, "path": "../" + file.name},
        )
