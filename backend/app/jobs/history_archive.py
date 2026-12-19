"""Opt-in rolling archive. Only the existing scheduler or the explicit maintenance CLI runs this."""

from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.config import PROJECT_ROOT, settings
from app.db.market_history import _catalog, history_reader_preparation
from app.db.market_history_files import atomic_json, file_hash, publication_lock

ZONES = {"TW": "Asia/Taipei", "US": "America/New_York"}
CONTRACT = "omi.history-roll.v1"
log = logging.getLogger(__name__)


def _active(root):
    pointer = json.loads((root / "market-history.json").read_bytes())
    manifest = (root / pointer["manifest"]).resolve(strict=True)
    if (
        manifest.parent != root / "manifests"
        or file_hash(manifest) != pointer["sha256"]
    ):
        raise ValueError("History generation is not verified")
    catalog = _catalog(root)
    if catalog["run_id"] != manifest.stem or catalog["as_of"] != pointer["as_of"]:
        raise ValueError("History changed during inspection")
    return pointer["sha256"], catalog


def initialize(root, expected_digest):
    control = root / "rolling"
    control.mkdir(mode=0o700, exist_ok=True)
    if control.resolve(strict=True) != control:
        raise ValueError("Redirected rolling directory")
    with publication_lock(control):
        state = control / "state.json"
        digest, catalog = _active(root)
        if digest != expected_digest or state.exists():
            raise ValueError("Already initialized or different baseline")
        through = {}
        for market in ZONES:
            prefix = market + "/market_intraday_bar/"
            through[market] = max(
                t[len(prefix) :] for t in catalog["partitions"] if t.startswith(prefix)
            )
        result = dict(
            contract=CONTRACT,
            publication=catalog["publication"],
            generation=digest,
            through=through,
            recheck=[],
            pending=None,
            enabled=True,
        )
        atomic_json(state, result)
        return result


def next_scope(state, now):
    """Prefer missing calendar dates. Revisit each rolled day once after another local midnight."""
    today = {k: now.astimezone(ZoneInfo(v)).date() for k, v in ZONES.items()}
    due = []
    for market in ZONES:
        day = date.fromisoformat(state["through"][market]) + timedelta(days=1)
        if day < today[market]:
            due.append((day, market))
    if due:
        day, market = min(due)
        return dict(region=market, day=str(day), kind="roll")
    for item in state["recheck"]:
        market = item["region"]
        if date.fromisoformat(item["day"]) + timedelta(days=1) < today[market]:
            return dict(item, kind="revision")
    return None


def _advance(state, digest, catalog):
    item = state["pending"]
    scope = dict(region=item["region"], day=item["day"])
    if (
        catalog["run_id"] != item["run_id"]
        or catalog.get("refresh_scope") != scope
        or catalog["publication"] != state["publication"]
    ):
        raise ValueError("Unexpected generation. Inspect before resuming")
    if item["kind"] == "roll":
        state["through"][item["region"]] = item["day"]
        state["recheck"].append(scope)
    else:
        state["recheck"].remove(scope)
    state.update(
        pending=None, generation=digest, last=dict(item, as_of=catalog["as_of"])
    )
    return state


def _capture_snapshot(run, publication, market, day):
    from app.db.market_history_capture import TABLES, capture
    from app.jobs.postgres_readers import admitted_release, reader_pool

    # COPY streams one block per row. Isolate it from the scheduler's GIL
    # contention, keeping the publication lock and all pointer writes here.
    release = admitted_release()
    args = (PROJECT_ROOT, run, publication, market, day)
    try:
        if release is None:
            capture(*args)
        else:
            with reader_pool(release, 1) as pool:
                pool.submit(capture, *args).result()
    except Exception as exc:
        # The temporary progress file disappears on exit. Never log SQL,
        # connection details or arbitrary values from that file.
        try:
            current = json.loads((run / "capture-progress.json").read_bytes())["current"]
            table = current if current in TABLES else "unknown"
        except (OSError, ValueError, KeyError, TypeError):
            table = "unknown"
        log.error("History capture failed table=%s error=%s", table, type(exc).__name__)
        raise


def run_once(root, now):
    from app.db.market_history_publish import publish

    control = root / "rolling"
    path = control / "state.json"
    if not path.is_file():
        return "not_configured"
    if control.resolve(strict=True) != control or path.resolve(strict=True) != path:
        raise ValueError("Redirected rolling control")
    with publication_lock(control):
        state = json.loads(path.read_bytes())
        if state["enabled"] is not True:
            return "paused"
        if state["contract"] != CONTRACT or state["publication"] != str(
            settings.postgres_publication_id
        ):
            raise ValueError("Rolling publication changed")
        digest, catalog = _active(root)
        if state["generation"] != digest:
            if not state["pending"]:
                raise ValueError(
                    "Manual change requires explicit rolling reconciliation"
                )
            atomic_json(path, _advance(state, digest, catalog))
            return "recovered"
        scope = state["pending"] or next_scope(state, now)
        if not scope:
            return "caught_up"
        if (
            min(shutil.disk_usage(root).free, shutil.disk_usage(PROJECT_ROOT).free)
            < 16 * 1024**3
        ):
            raise RuntimeError("Insufficient rolling headroom")
        market = scope["region"]
        day = date.fromisoformat(scope["day"])
        if day >= now.astimezone(ZoneInfo(ZONES[market])).date():
            raise ValueError("History date is still hot")
        run_id = f"roll-{market}-{day}-{uuid4().hex}"
        state["pending"] = dict(scope, run_id=run_id)
        atomic_json(path, state)
        scratch = PROJECT_ROOT / "tmp"
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=scratch, prefix="rolling-") as parent:
            run = Path(parent) / run_id
            _capture_snapshot(run, state["publication"], market, day)
            publish(root, run, expected_parent=digest)
            new_digest, current = _active(root)
            atomic_json(path, _advance(state, new_digest, current))
        return "published"


def tick():
    if not settings.market_history_cold_enabled or not settings.postgres_publication_id:
        return
    try:
        if history_reader_preparation() != "ready":
            raise RuntimeError("History reader was not prepared")
        root = settings.cold_category_path("history").resolve(strict=True)
        now = datetime.now(timezone.utc)
        result = run_once(root, now)
        if result in ("not_configured", "paused"):
            return
        log.info("Rolling history status=%s", result)
        # The report ledger and all retry decisions stay on SSD.
        from app.dispatch.report_archive import archive_reports

        source = PROJECT_ROOT / "data" / "discord-market-reports"
        day = now.astimezone(ZoneInfo(ZONES["TW"])).date()
        marker = root / "rolling" / "reports.json"
        if source.is_dir() and (
            not marker.exists() or json.loads(marker.read_bytes())["before"] != str(day)
        ):
            counts = archive_reports(
                source, settings.cold_category_path("reports"), day
            )
            atomic_json(marker, dict(before=str(day), **counts))
    except Exception as exc:
        log.error(
            "Rolling history failed (%s), retry on next scheduled tick",
            type(exc).__name__,
        )
        raise RuntimeError("HISTORY_ARCHIVE_MAINTENANCE_FAILED") from None


def add_history_archive_job(scheduler):
    if settings.market_history_cold_enabled and settings.postgres_publication_id:
        from app.jobs.cold_roll import tick as roll_tables

        scheduler.add_job(
            roll_tables,
            trigger="cron",
            hour=14,
            minute=7,
            timezone="Asia/Taipei",
            id="cold_dataset_archive",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
            replace_existing=True,
        )
        scheduler.add_job(
            tick,
            trigger="cron",
            minute=37,
            id="market_history_archive",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=600,
            replace_existing=True,
        )
