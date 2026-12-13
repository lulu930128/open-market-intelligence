"""Offline capacity report coverage with a closed, synthetic database."""

from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import zlib


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "report-sqlite-storage.py"


def _run(database, *args):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), str(database), *args],
                          capture_output=True, text=True, check=False)


def test_report_splits_same_key_metadata_and_round_trips_exact_raw_bytes(tmp_path):
    database = tmp_path / "copy with space.db"
    content = "行情\x00原文" * 100
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE raw_fetch_result (id INTEGER PRIMARY KEY, raw_text TEXT);
            CREATE INDEX raw_by_text ON raw_fetch_result(raw_text);
            CREATE UNIQUE INDEX raw_unique_text ON raw_fetch_result(raw_text);
            CREATE INDEX raw_desc ON raw_fetch_result(raw_text DESC);
            CREATE INDEX raw_nocase ON raw_fetch_result(raw_text COLLATE NOCASE);
            CREATE INDEX raw_partial ON raw_fetch_result(raw_text) WHERE id > 10;
            CREATE INDEX raw_expression ON raw_fetch_result(length(raw_text));
            CREATE TABLE consumer (raw_id INTEGER REFERENCES raw_fetch_result(id));
        """)
        db.executemany("INSERT INTO raw_fetch_result VALUES (?,?)",
                       [(1, content), (2, None), (3, "large" * 1_000), (4, b"binary")])
    db.close()
    original = database.read_bytes()

    result = _run(database, "--sample-rows", "4", "--max-payload-bytes", "2048")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["page_size"] * report["page_count"] == report["main_file_bytes"] == len(original)
    assert report["scope"] == "closed_sqlite_copy"
    sample = report["raw_sample"]
    data = content.encode("utf-8")
    assert sample == {
        "id_window_rows": 4, "next_before_raw_id": 1, "null_rows": 1, "non_text_rows": 1,
        "oversize_rows": 1, "text_bytes_in_window": len(data) + 5000, "codec": "zlib",
        "round_trip_verified_rows": 1, "round_trip_input_bytes": len(data),
        "round_trip_compressed_bytes": len(zlib.compress(data)),
    }
    assert report["raw_declared_foreign_keys"] == [{"table": "consumer", "column": "raw_id", "target": "id"}]
    (matching,) = report["same_key_groups"]
    assert [(entry["name"], entry["unique"]) for entry in matching["indexes"]] == [
        ("raw_by_text", False), ("raw_unique_text", True)]
    assert report["skipped_partial_or_expression"] == 2
    paged = _run(database, "--sample-rows", "1", "--before-raw-id", "3")
    assert paged.returncode == 0, paged.stderr
    assert json.loads(paged.stdout)["raw_sample"]["next_before_raw_id"] == 2
    metadata = _run(database, "--sample-rows", "0")
    assert metadata.returncode == 0, metadata.stderr
    assert json.loads(metadata.stdout)["raw_sample"] is None
    assert database.read_bytes() == original
    assert list(tmp_path.iterdir()) == [database]


def test_report_rejects_sidecars_invalid_limits_and_missing_database(tmp_path):
    database = tmp_path / "fixture.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE fixture (id INTEGER)")
    db.close()
    for path, args in ((database, ("--sample-rows", "65")), (tmp_path / "missing.db", ())):
        assert _run(path, *args).returncode == 1
    Path(str(database) + "-wal").touch()
    result = _run(database)
    assert result.returncode == 1
    assert "without journal sidecars" in result.stderr
