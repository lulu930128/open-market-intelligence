"""One registered maintenance job, independent per-table checkpoints, no provider IO."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import logging
import shutil
from app.config import PROJECT_ROOT, settings
from app.db.market_history import history_reader_preparation
from app.db.market_history_files import atomic_json, publication_lock


def run(now, *, names=None, include_raw=True):
    from app.db.cold_index import advance
    from app.db.cold_tables import SPEC, ZONES
    from app.raw_results.export import incremental

    root = settings.cold_category_path("history").resolve(strict=True) / "rolling"
    if root.resolve(strict=True) != root:
        raise ValueError("Unbound control root")
    status = root / "cold-status.json"
    report = {}
    if (
        not settings.market_history_cold_enabled
        or not settings.postgres_publication_id
        or history_reader_preparation() != "ready"
    ):
        raise ValueError("Published history reader required")
    with publication_lock(root):
        if (
            min(shutil.disk_usage(root).free, shutil.disk_usage(PROJECT_ROOT).free)
            < 24 * 1024**3
        ):
            raise ValueError("Insufficient cold storage headroom")
        for name in names or SPEC:
            day = now.astimezone(ZoneInfo(ZONES.get(SPEC[name][1], "UTC"))).date()
            try:
                meta = advance(name, day)
                report[name] = {
                    k: meta[k] for k in ("status", "before", "as_of", "changed", "rows")
                }
            except Exception as exc:
                report[name] = dict(status="failed", error=type(exc).__name__)
                logging.getLogger(__name__).error(
                    "Archive maintenance %s failed: %s", name, type(exc).__name__
                )
            atomic_json(status, report)
        if include_raw and settings.raw_response_cold_enabled:
            cutoff = now.astimezone(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            try:
                result = incremental(cutoff)
                report["raw_fetch_result"] = dict(
                    status="verified", before=cutoff.isoformat(), changed=result
                )
            except Exception as exc:
                report["raw_fetch_result"] = dict(
                    status="failed", error=type(exc).__name__
                )
            atomic_json(status, report)
        if any(r["status"] != "verified" for r in report.values()):
            raise RuntimeError("COLD_ARCHIVE_MAINTENANCE_FAILED")
    return report


def tick():
    import json

    if not settings.market_history_cold_enabled or not settings.postgres_publication_id:
        return
    root = settings.cold_category_path("history").resolve(strict=True) / "rolling"
    state = root / "state.json"
    if not state.exists() or not (root / "cold-status.json").is_file():
        return
    config = json.loads(state.read_bytes())
    if config["enabled"] is not True or config["publication"] != str(
        settings.postgres_publication_id
    ):
        return
    run(datetime.now(timezone.utc))
