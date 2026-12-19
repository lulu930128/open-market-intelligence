"""Point-in-time archive browsing. Frozen source rows only, independent of live PG."""

from app.db.cold_read import enabled, fetch, quote
from app.config import settings

# Never expose arbitrary archive payloads, source URLs, owner messages or ledger contents.
PUBLIC = frozenset(
    """
id revision revision_id stock_id symbol index_id market trade_date period report_date
period_start period_end period_start_date period_end_date filed_date fiscal_year fiscal_period
fiscal_quarter quarter month year cik taxonomy tag unit metric_code source_unit source_value
normalized_value normalized_unit value_numeric form currency interval bar_time trade_volume
total_volume volume price open_price high_price low_price close_price adjusted_close open_value
high_value low_value close_value settlement_price open_interest bid_price ask_price price_change
change_pct provider exchange instrument_type product_code contract_month contract_code
status parse_status parsed_at derived_at recorded_at effective_at observed_at ended_at
sampled_at fetched_at created_at updated_at raw_result_id source_id filing_id source_fact_id
parse_run_id bar_id observation_id revenue monthly_revenue issued_shares short_volume
short_exempt_volume market_center balance total_institutional_net broker_id branch_id
buy_volume sell_volume net_volume base_asset quote_asset funding_rate long_short_ratio
spread spread_pct last_price bid_volume ask_volume mid_price bid_size ask_size
""".split()
)


def page(name, *, after=None, limit=50, generation=None):
    if not enabled():
        raise FileNotFoundError("Archive unavailable")
    import duckdb
    from app.db.cold_index import SPEC, checked, catalog

    if name not in SPEC or not 1 <= limit <= 200:
        raise LookupError("Unknown dataset")
    root, meta = catalog(name)
    if generation is not None and generation != meta["index"]["sha256"]:
        raise FileExistsError("Archive generation changed")
    fields = [c for c in meta["columns"] if c in PUBLIC]
    if name.startswith("research_"):
        fields = [
            c
            for c in fields
            if c in ("revision_id", "revision", "recorded_at", "effective_at")
        ]
    key = "revision_id" if "revision_id" in fields else "id"
    if key not in fields:
        raise ValueError("Missing key")
    params = [checked(root, meta["index"])]
    where = ""
    if after is not None:
        where = " where pk>?"
        params.append(after if key == "revision_id" else int(after))
    with duckdb.connect(config={"threads": 1}) as conn:
        conn.execute("set TimeZone='UTC'")
        keys = conn.execute(
            "select pk,ver,slot from read_parquet(?,hive_partitioning=false)"
            + where
            + " order by pk limit ?",
            [*params, limit + 1],
        ).fetchall()
        records = fetch(conn, root, meta, keys[:limit], fields)
    return dict(
        dataset=name,
        market=SPEC[name][1],
        source="verified_archive",
        snapshot_at=meta["as_of"],
        before=meta["before"],
        rows=meta["rows"],
        key=key,
        generation=meta["index"]["sha256"],
        next_after=str(keys[limit - 1][0]) if len(keys) > limit else None,
        items=[records[row[0]] for row in keys[:limit]],
    )


def observations(region, symbol, day, interval):
    """All matching observations. No winner selection, live overlay or canonical promotion."""
    if not enabled():
        raise FileNotFoundError("Archive unavailable")
    import duckdb
    from app.db.market_history import _catalog, _partition_file, _plain_path

    root = settings.cold_category_path("history").resolve(strict=True)
    meta = _catalog(root)
    daily = interval == "1d"
    name = (
        ("us_daily_price" if region == "US" else "market_daily_price")
        if daily
        else "market_intraday_bar"
    )
    period = str(day.replace(day=1) if daily else day)
    part = meta["partitions"].get(f"{region}/{name}/{period}")
    if not part:
        raise LookupError("No archived partition")
    folder = root / region / name
    _plain_path(folder.parent, directory=True)
    _plain_path(folder, directory=True)
    path = _partition_file(folder, region, name, period, part)
    key = "symbol" if name == "us_daily_price" else "stock_id"
    fields = meta["datasets"][name]["columns"]
    keep = PUBLIC | {
        "volume_status",
        "trade_volume_decimal",
        "volume_unit",
        "authority",
        "price_basis",
        "finalization",
        "official",
        "release_status",
        "reconciliation_status",
        "derivation_kind",
        "canonical_market",
        "venue",
        "source",
        "trade_value",
        "dividend_amount",
        "split_coefficient",
    }
    projection = [k for k in fields if k in keep]
    select = [
        f"timezone('UTC',{quote(k)})" if fields[k] == "TIMESTAMPTZ" else quote(k)
        for k in projection
    ]
    predicate = "trade_date=?" if daily else '"interval"=?'
    order = "id" if daily else "bar_time,id"
    with duckdb.connect(config={"threads": 1}) as conn:
        values = conn.execute(
            f"""SELECT {",".join(select)} FROM read_parquet(?,hive_partitioning=false)
            WHERE {key}=? AND {predicate} ORDER BY {order}""",
            [path, symbol, day if daily else interval],
        ).fetchall()
    from datetime import timezone

    rows = [
        {
            k: (
                v.replace(tzinfo=timezone.utc)
                if v is not None and fields[k] == "TIMESTAMPTZ"
                else v
            )
            for k, v in zip(projection, row)
        }
        for row in values
    ]
    return dict(
        dataset=name,
        region=region,
        source="verified_archive",
        generation=meta["run_id"],
        manifest_at=meta["as_of"],
        partition_sha256=part["sha256"],
        items=rows,
    )
