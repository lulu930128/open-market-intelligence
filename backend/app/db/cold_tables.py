"""Single archive registry and typed Parquet validation."""

from __future__ import annotations

import os

import duckdb
from app.db.market_history_files import atomic_json, file_hash


# Only named tables and owner dates are eligible. UTC is used for cross-market logs.
SPEC = {}


def include(category, market, anchor, *tables):
    for name in tables:
        SPEC[name] = (category, market, anchor)


include(
    "fundamentals",
    "TW",
    "trade_date",
    "institutional_trade_daily",
    "broker_branch_trade_daily",
    "margin_trading_daily",
    "market_chip_daily",
    "taiwan_issued_shares_daily",
)
include(
    "fundamentals", "TW", "report_date", "financial_metric_quarterly", "monthly_revenue"
)
include(
    "fundamentals",
    "TW",
    "period_end",
    "tw_financial_filing",
    "tw_financial_statement_fact",
)
include("fundamentals", "TW", "parsed_at", "tw_financial_parse_run")
include("fundamentals", "TW", "derived_at", "tw_financial_normalized_fact")
include("fundamentals", "US", "filed_date", "us_sec_company_fact")
include("fundamentals", "US", "trade_date", "us_short_volume_daily")
include(
    "history",
    "TW",
    "trade_date",
    "market_index_daily_stat",
    "taiwan_futures_daily_bar",
    "taiwan_option_chain_daily",
    "taiwan_derivatives_large_trader_daily",
    "taiwan_futures_term_structure_daily",
    "taiwan_current_breadth_snapshot",
    "taiwan_futures_quote_snapshot",
)
include("history", "JP", "trade_date", "jp_daily_price", "jp_bar_evidence")
include(
    "history", "JP-KR", "bar_time", "market_intraday_bar", "market_intraday_bar_lineage"
)
include(
    "history",
    "KR",
    "trade_date",
    "kr_daily_price",
    "kr_index_daily_price",
    "kr_bar_evidence",
)
include(
    "history",
    "crypto",
    "sampled_at",
    "crypto_liquidity_history",
    "crypto_ticker_history",
    "crypto_spread_history",
    "crypto_derivatives_metric_history",
    "crypto_long_short_ratio_history",
)
include("history", "crypto", "bar_time", "crypto_ohlcv_bar")
include("history", "resources", "bar_time", "resource_ohlcv_bar")
include("raw", "operations", "observed_at", "provider_event")
include("raw", "operations", "ended_at", "job_run")
include(
    "research",
    "proposals",
    "recorded_at",
    "research_trade_proposal_version",
    "research_proposal_list_revision",
)

ZONES = {
    "JP-KR": "Asia/Tokyo",
    "TW": "Asia/Taipei",
    "US": "America/New_York",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
}
TYPES = {
    "integer": "INTEGER",
    "bigint": "BIGINT",
    "character varying": "VARCHAR",
    "text": "VARCHAR",
    "date": "DATE",
    "timestamp with time zone": "TIMESTAMPTZ",
    "double precision": "DOUBLE",
    "boolean": "BOOLEAN",
    "numeric": "VARCHAR",
}  # Preserve decimal text without rounding or guessing a scale.


def literal(s):
    return "'" + str(s).replace("'", "''") + "'"


def predicate(name, day):
    _, market, anchor = SPEC[name]
    zone = ZONES.get(market, "UTC")
    if market == "JP-KR":
        alias = "t" if name == "market_intraday_bar" else "b"
        where = (
            f"{alias}.market IN ('JP','KR') AND {alias}.bar_time < "
            f"TIMESTAMPTZ '{day} 00:00:00 Asia/Tokyo'"
        )
        if name == "market_intraday_bar_lineage":
            return f"EXISTS (SELECT 1 FROM omi.market_intraday_bar b WHERE b.id=t.bar_id AND {where})"
        return where
    if market == "proposals":
        # No inference of expiry from age. Include only non-head versions or a
        # recorded retirement. An archive does not authorize physical expiry.
        return f"""t.recorded_at::timestamptz < TIMESTAMPTZ '{day} 00:00:00 UTC' AND
        (EXISTS (SELECT 1 FROM omi.research_trade_proposal_version n WHERE n.supersedes=t.revision_id)
        OR EXISTS (SELECT 1 FROM omi.research_proposal_active_retirement a
          WHERE a.revision_id=t.revision_id AND a.retired_at::timestamptz < TIMESTAMPTZ '{day} 00:00:00 UTC'))"""
    if anchor.endswith(("_date", "_end")):
        return f"t.{anchor} < DATE '{day}'"
    cutoff = f"t.{anchor} < TIMESTAMPTZ '{day} 00:00:00 {zone}'"
    return cutoff + (
        " AND t.status IN ('success','error')" if name == "job_run" else ""
    )


def publish_block(csv, meta, folder):
    cols = {k: TYPES[v] for k, v in meta["columns"].items()} | {
        "_source_xmin": "VARCHAR"
    }
    key = "revision_id" if "revision_id" in cols else "id"
    schema = (
        "{" + ",".join(literal(k) + ":" + literal(v) for k, v in cols.items()) + "}"
    )
    output = folder / (csv.parent.name + ".partial")
    # Stream in capture order. A full sort/join can expand multi-GB JSON
    # snapshots far beyond available memory. Preserve order on both scans.
    with duckdb.connect(
        config={
            "threads": 1,
            "memory_limit": "4GB",
            "temp_directory": str(csv.parent / "spill"),
        }
    ) as conn:
        conn.execute("SET TimeZone='UTC'")
        conn.execute("SET preserve_insertion_order=true")
        conn.execute(f"""CREATE VIEW captured AS SELECT * FROM read_csv({literal(csv)},columns={schema},
            header=true, auto_detect=false, delim=',',quote='"',escape='"',nullstr='\\N',
            allow_quoted_nulls=false,parallel=false,strict_mode=true,max_line_size=16777216)""")
        expected = meta["rows"]
        conn.execute(f"""COPY captured TO {literal(output)}
            (FORMAT PARQUET,COMPRESSION ZSTD,ROW_GROUP_SIZE 2048)""")
        conn.execute(
            f"CREATE VIEW stored AS SELECT * FROM read_parquet({literal(output)},hive_partitioning=false)"
        )
        n, unique = conn.execute(
            f"SELECT count(*),count(distinct {key}) FROM stored"
        ).fetchone()
        if (n, unique) != (expected, expected):
            raise ValueError("Row or key count")
        different = conn.execute("""SELECT count(*) FROM captured a POSITIONAL JOIN stored b
                                    WHERE a IS DISTINCT FROM b""").fetchone()[0]
        if different:
            raise ValueError("Partition differs from typed capture")
    with output.open("rb+") as f:
        os.fsync(f.fileno())
    digest = file_hash(output)
    final = folder / (digest + ".parquet")
    if not final.exists():
        os.link(output, final)
    if file_hash(final) != digest:
        raise ValueError("Archive readback failed")
    output.unlink()
    meta.update(
        status="verified",
        file=final.name,
        sha256=digest,
        bytes=final.stat().st_size,
        mtime_ns=final.stat().st_mtime_ns,
        distinct_keys=expected,
        different_rows=different,
    )
    return {
        k: meta[k]
        for k in (
            "file",
            "bytes",
            "mtime_ns",
            "rows",
            "sha256",
            "different_rows",
            "distinct_keys",
        )
    }


def publish(csv, meta, folder):
    parts = []
    for block in meta.pop("blocks"):
        parts.append(
            publish_block(csv.parent / block["source"], dict(meta, **block), folder)
        )
    paths = [str(folder / part["file"]) for part in parts]
    key = "revision_id" if "revision_id" in meta["columns"] else "id"
    with duckdb.connect(
        config={
            "threads": 1,
            "memory_limit": "2GB",
            "temp_directory": str(csv.parent / "counts"),
        }
    ) as db:
        n, k = db.execute(
            f"SELECT count(*),count(distinct {key}) FROM read_parquet(?,hive_partitioning=false)",
            [paths],
        ).fetchone()
    if n != meta["rows"] or k != n:
        raise ValueError("Cross-partition identity mismatch")
    meta.update(
        status="verified",
        distinct_keys=k,
        different_rows=0,
        bytes=sum(x["bytes"] for x in parts),
    )
    if len(parts) == 1:
        meta.update(parts[0])
    else:
        meta.update(parts=parts)
    atomic_json(folder / "verified.json", meta)
    return meta


def valid_files(folder, meta):
    for item in meta.get("parts", [meta]):
        digest = item["sha256"]
        if (
            len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
            or item["file"] != digest + ".parquet"
            or file_hash(folder / item["file"]) != digest
        ):
            return False
    return True
