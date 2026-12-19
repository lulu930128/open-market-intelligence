"""Explicit maintenance operations for the existing 13F verifier."""
from pathlib import Path
from time import perf_counter

from app.config import settings
from app.us_market.ownership_13f_storage import holdings_read_path, archive_root, cold_target, is_cold_native, raw_release_path, staged_holdings_path
from app.us_market.sec_ownership.archive import file_sha256, verified_copy
from app.us_market.sec_ownership.form13f_warehouse import query_13f_parquet


def verify_cold_partition(partition, release, stage: bool) -> dict:
    period = partition.period_key
    target = staged_holdings_path(partition)
    if release.source_sha256 != partition.source_sha256 or release.period_key != period:
        raise ValueError(f"Partition identity mismatch: {period}")
    native = is_cold_native(partition)
    raw = cold_target("raw", "US", "SEC", "archives", "form-13f", period, "form13f.zip")
    if native:
        raw = raw_release_path(raw.parents[1], period, release.source_sha256)
    source = target if native else Path(partition.holdings_path)
    archive = raw if native else archive_root(legacy=True) / period / "form13f.zip"
    if native:
        if file_sha256(target) != partition.holdings_sha256 or file_sha256(raw) != release.source_sha256:
            raise ValueError(f"Cold partition digest mismatch: {period}")
        parquet_action = raw_action = "native_verified"
    else:
        parquet_action = verified_copy(source, target, partition.holdings_sha256, stage)
        raw_action = verified_copy(archive, raw, release.source_sha256, stage)
    sql = "SELECT count(*) AS rows, count(cusip) AS valid_cusips, min(accession_number) AS first_accession FROM holdings"
    start = perf_counter()
    original = query_13f_parquet([source], sql)
    mid = perf_counter()
    selected = holdings_read_path(partition) if settings.us_sec_13f_cold_enabled and not stage else target
    if selected != target:
        raise ValueError(f"Read resolver selected another partition: {period}")
    copied = query_13f_parquet([selected], sql)
    end = perf_counter()
    if copied != original or copied[0]["rows"] != partition.row_count:
        raise ValueError(f"DuckDB query mismatch: {period}")
    return dict(period=period, release_id=release.id, source=str(source), target=str(target),
                read_mode="consumer" if settings.us_sec_13f_cold_enabled and not stage else "maintenance",
                bytes=target.stat().st_size, sha256=partition.holdings_sha256,
                raw=str(raw), raw_bytes=raw.stat().st_size, raw_sha256=release.source_sha256,
                parquet_action=parquet_action, raw_action=raw_action, query=copied[0],
                source_query_ms=round((mid-start)*1000, 2), target_query_ms=round((end-mid)*1000, 2))
