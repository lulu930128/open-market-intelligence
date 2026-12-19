"""Exercise a full generation, broken capture, revised partition and rollback on fixture files."""

import csv
import json
from pathlib import Path
import subprocess
import sys

import duckdb


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BAR = "market_intraday_bar"
DAY = "market_daily_price"


def capture(path, price, *, refresh=False):
    path.mkdir()
    day = "2020-02-03"
    metadata = dict(
        status="captured",
        as_of="2020-02-06T09:00:00+00:00" if refresh else "2020-02-05T09:00:00+00:00",
        publication="fixture",
        database_oid="42",
        visibility="1:44:",
        snapshot=path.name,
        tables={},
    )
    if refresh:
        metadata["refresh_scope"] = {"region": "TW", "day": day}
    tables = {
        DAY: (
            {
                "id": "INTEGER",
                "stock_id": "VARCHAR",
                "trade_date": "DATE",
                "finalization": "VARCHAR",
            },
            [(1, "TEST", day, "provisional")],
        ),
        DAY + "_revision": (
            {"id": "INTEGER", "raw_result_id": "INTEGER", "trade_date": "DATE"},
            [(1, 2, day), (1, 3, day)],
        ),
        DAY + "_lineage": ({"id": "INTEGER", "daily_price_id": "INTEGER"}, [(3, 1)]),
        DAY + "_reconciliation": ({"id": "INTEGER", "daily_price_id": "INTEGER"}, []),
        "us_daily_price": (
            {"id": "INTEGER", "symbol": "VARCHAR", "trade_date": "DATE"},
            [] if refresh else [(9, "US", day)],
        ),
        BAR: (
            {
                "id": "INTEGER",
                "stock_id": "VARCHAR",
                "provider": "VARCHAR",
                "market": "VARCHAR",
                "canonical_market": "VARCHAR",
                "venue": "VARCHAR",
                "interval": "VARCHAR",
                "instrument_type": "VARCHAR",
                "source": "VARCHAR",
                "bar_time": "TIMESTAMPTZ",
                "close": "DOUBLE",
            },
            [
                (
                    1,
                    "TEST",
                    "tw",
                    "TWSE",
                    None,
                    None,
                    "1m",
                    None,
                    "src",
                    day + " 01:00:00+00",
                    price,
                )
            ]
            + (
                []
                if refresh
                else [
                    (
                        2,
                        "TEST",
                        "tw",
                        "TWSE",
                        None,
                        None,
                        "1m",
                        None,
                        "src",
                        day + " 01:01:00+00",
                        1.0,
                    ),
                    (
                        8,
                        "US",
                        "alpaca",
                        "F",
                        None,
                        None,
                        "1m",
                        None,
                        "alpaca.sip.stock_bars.1m",
                        day + " 15:00:00+00",
                        4.0,
                    ),
                    (
                        9,
                        "X",
                        "other",
                        "F",
                        None,
                        None,
                        "1m",
                        None,
                        "unknown",
                        day + " 15:00:00+00",
                        4.0,
                    ),
                ]
            ),
        ),
        BAR + "_lineage": (
            {"id": "INTEGER", "bar_id": "INTEGER", "finalization": "VARCHAR"},
            [(20, 1, "final")],
        ),
        "us_intraday_observation_state": (
            {"bar_id": "INTEGER", "observed_content_hash": "VARCHAR"},
            [] if refresh else [(8, "v1")],
        ),
    }
    for i, (name, (cols, records)) in enumerate(tables.items()):
        schema = cols | {"_source_xmin": "VARCHAR"}
        f = path / (name + ".csv")
        with f.open("w", newline="", encoding="utf-8") as out:
            writer = csv.writer(out)
            writer.writerow(schema)
            for row in records:
                writer.writerow(
                    [r if r is not None else "\\N" for r in row]
                    + ["8" if refresh and name == BAR else "7"]
                )
        metadata["tables"][name] = dict(
            rows=len(records), bytes=f.stat().st_size, columns=schema
        )
    (path / "capture.json").write_text(json.dumps(metadata))
    (path / "table-oids.json").write_text(
        json.dumps({n: str(i) for i, n in enumerate(tables)})
    )
    members = [
        {
            "symbol": "US",
            "exchange": "F",
            "asset_type": "stock",
            "listing_source": "nasdaq_trader",
        }
    ]
    (path / "venue-F.json").write_text(
        json.dumps(
            dict(
                snapshot=path.name,
                publication="fixture",
                rows=members if refresh else {"value": members, "Count": 1},
            )
        )
    )
    return metadata


def publish(root, *args, success=True):
    r = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPTS / "publish-market-history.py"),
            "--history-root",
            str(root),
            *map(str, args),
        ],
        capture_output=True,
    )
    assert (r.returncode == 0) == success, r.stderr.decode(errors="replace")


def test_publish_resume_revision_delete_and_rollback(tmp_path):
    root = tmp_path / "history"
    (root / "TW").mkdir(parents=True)
    (root / "US").mkdir()
    base = tmp_path / "base"
    capture(base, 1.25)
    publish(root, "--capture", base)
    pointer = root / "market-history.json"
    original = json.loads(pointer.read_bytes())
    m1 = json.loads((root / original["manifest"]).read_bytes())
    token = "TW/market_intraday_bar/2020-02-03"
    other = "US/market_intraday_bar/2020-02-03"
    assert m1["partitions"][token]["rows"] == 2
    assert m1["partitions"][other]["rows"] == 1
    assert any(
        s["region"] == "UNCLASSIFIED" and s["n"] == 1
        for s in m1["intraday_source_groups"]
    )
    new = tmp_path / "fix"
    meta = capture(new, 2.75, refresh=True)
    receipt = new / "capture.json"
    meta["tables"][DAY]["rows"] += 1
    receipt.write_text(json.dumps(meta))
    publish(root, "--capture", new, success=False)
    assert json.loads(pointer.read_bytes()) == original
    meta["tables"][DAY]["rows"] -= 1
    receipt.write_text(json.dumps(meta))
    publish(root, "--capture", new)
    later = json.loads(pointer.read_bytes())
    m2 = json.loads((root / later["manifest"]).read_bytes())
    assert m2["partitions"][other] == m1["partitions"][other]
    assert m2["partitions"][token]["rows"] == 1
    with duckdb.connect() as con:
        for m, expected in [(m1, [(1, 1.25), (2, 1.0)]), (m2, [(1, 2.75)])]:
            f = root / m["partitions"][token]["path"]
            assert (
                con.execute(
                    "SELECT id,close FROM read_parquet(?) ORDER BY id", [str(f)]
                ).fetchall()
                == expected
            )
    publish(root, "--capture", new)
    assert json.loads(pointer.read_bytes()) == later
    publish(
        root,
        "--rollback-to",
        root / original["manifest"],
        "--expected-current-sha",
        "incorrect",
        success=False,
    )
    publish(
        root,
        "--rollback-to",
        root / original["manifest"],
        "--expected-current-sha",
        later["sha256"],
    )
    assert json.loads(pointer.read_bytes()) == original
