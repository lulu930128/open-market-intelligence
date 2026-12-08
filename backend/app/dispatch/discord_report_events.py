"""Dedicated stderr events; the launcher alone owns runtime log files."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
from threading import RLock
from uuid import uuid4


_lock = RLock()
_context = ContextVar("discord_report_event_context", default={})
_LOGGER_NAME = "app.discord_market_report.events"
_HANDLER_NAME = "discord_market_report_stderr"


def event_logger() -> logging.Logger:
    logger = logging.getLogger(_LOGGER_NAME)
    with _lock:
        if not any(handler.name == _HANDLER_NAME for handler in logger.handlers):
            handler = logging.StreamHandler()
            handler.name = _HANDLER_NAME
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s"))
            logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


@contextmanager
def report_event_context(phase: str):
    token = _context.set({"run_id": uuid4().hex, "phase": phase})
    try:
        yield
    finally:
        _context.reset(token)


def safe_exception_fields(error: Exception) -> dict:
    """Never stringify, retain, or traverse an exception or its chain."""
    def number(name):
        value = getattr(error, name, None)
        return value if type(value) is int else None

    return {"exception_type": type(error).__name__,
            "errno": number("errno"), "winerror": number("winerror")}


def report_event(stage: str, **fields) -> None:
    # Closed field inventory excludes caller text, URLs, payloads and bodies.
    allowed = {"delivery_id", "run_id", "phase", "job_id", "scheduled_time", "timezone",
               "status", "sent_chunks", "selected", "attempted", "repaired", "unresolved",
               "exception_type", "errno", "winerror", "status_code", "outcome"}
    values = {**_context.get(), **fields}
    parts = [f"stage={stage}"]
    for key, value in values.items():
        if key not in allowed:
            continue
        if value is None or type(value) is int:
            parts.append(f"{key}={value}")
        elif isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_:/-]{1,80}", value):
            parts.append(f"{key}={value}")
    event_logger().info(" ".join(parts))


def previous_delivery(phase, cutoff, *, directory=None):
    """Read only a verified, already delivered report for this Taipei date and slot."""
    import hashlib
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.config import PROJECT_ROOT

    tz = ZoneInfo("Asia/Taipei")
    day = cutoff.astimezone(tz).date().isoformat()
    root = directory or PROJECT_ROOT / "data" / "discord-market-reports"
    candidates = []
    for path in root.glob("*/receipt.json"):
        try:
            receipt = json.loads(path.read_bytes())
            if (receipt.get("status") != "sent" or receipt.get("phase") != phase
                    or receipt.get("report_date") != day or receipt.get("delivery_id") != path.parent.name):
                continue
            end = datetime.fromisoformat(receipt["ended_at"])
            if end <= cutoff:
                candidates.append((end, path, receipt))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            report_event("baseline_receipt_unreadable", delivery_id=path.parent.name)
    latest = None
    for end, path, receipt in sorted(candidates, reverse=True):
        if latest and end < latest[0]:
            break  # A delivery cannot have evidence later than its own completion.
        try:
            attempt = json.loads(path.with_name("attempt.json").read_bytes())
            if not all(attempt[k] == receipt[k] for k in (
                    "delivery_id", "phase", "report_date", "snapshot_sha256", "content_sha256")):
                raise ValueError("delivery identity")
            raw = path.with_name("snapshot.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != receipt["snapshot_sha256"]:
                raise ValueError("snapshot digest")
            snapshot = json.loads(raw)
            model = snapshot["evidence"]
            if (model["evidence_axes"]["evidence_time_mode"] != "live"
                    or model["phase"] != phase or model["report_date"] != day):
                continue
            research = model["phase_selection"]["research_summary"]
            at = datetime.fromisoformat(research["checked_at"])
            # model.as_of is a market reference (often yesterday's date before
            # open). Older snapshots carry the report clock only in research.
            checked = datetime.fromisoformat(snapshot["checked_at"]) if "checked_at" in snapshot else at
            if (checked.tzinfo is None or checked.astimezone(tz).date().isoformat() != day
                    or checked >= cutoff or checked > datetime.fromisoformat(attempt["started_at"])
                    or at.tzinfo is None or at.astimezone(tz).date().isoformat() != day or not at < cutoff
                    or not at <= datetime.fromisoformat(attempt["started_at"]) <= end
                    or research.get("journal_read") != "ok"
                    or hashlib.sha256(snapshot["content"].encode()).hexdigest() != receipt["content_sha256"]):
                raise ValueError("delivery evidence")
            # Old snapshots can contain private fields. Only return journal / fixed scenarios.
            groups = research["groups"] + research["fixed"]
            for group in groups:
                for scenario in group["scenarios"]:
                    if not all(scenario.get(k) for k in ("creation_id", "revision_id", "state")):
                        raise ValueError("missing research identity")
            if latest is None or at > latest[0]:
                latest = (at, dict(delivery_id=receipt["delivery_id"], checked_at=research["checked_at"],
                                   sent_at=receipt["ended_at"], snapshot_sha256=receipt["snapshot_sha256"]),
                          groups)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            report_event("baseline_snapshot_unverified", delivery_id=path.parent.name)
    return latest[1:] if latest else (None, [])


def prior_delivery_receipt(identity, phase, report_date, expected_hash, *, directory=None):
    """A retry without the frozen selection can only read the original outcome."""
    import json
    from uuid import UUID
    from app.config import PROJECT_ROOT

    identity = str(UUID(identity))
    root = (directory or PROJECT_ROOT / "data" / "discord-market-reports") / identity
    if not root.exists():
        return None
    path = root / "receipt.json"
    if not path.exists():
        raise RuntimeError("UNKNOWN_DELIVERY_CHECK_ORIGINAL_RECEIPT")
    receipt = json.loads(path.read_bytes())
    if (receipt.get("delivery_id") != identity or receipt.get("phase") != phase
            or (report_date and receipt.get("report_date") != report_date)
            or (expected_hash and receipt.get("content_sha256") != expected_hash)):
        raise ValueError("Delivery identity conflict")
    return receipt


def record_delivery(rich, *, delivery_id, expected_content_sha256, send, directory=None):
    """Pin evidence before transport. A missing terminal receipt is never permission to resend."""
    import hashlib
    import json
    from datetime import datetime, timezone
    from uuid import UUID
    from app.config import PROJECT_ROOT

    def encoded(obj):
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str).encode()

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    content_hash = digest(rich.content.encode())
    if expected_content_sha256 is not None and expected_content_sha256 != content_hash:
        raise ValueError("Dispatch preview changed")
    identity = str(UUID(delivery_id)) if delivery_id else str(uuid4())
    root = (directory or PROJECT_ROOT / "data" / "discord-market-reports") / identity
    snapshot = encoded(dict(evidence=rich.model.evidence(), content=rich.content, embeds=rich.embeds,
                            attachments={a.filename: digest(a.data) for a in rich.attachments}))
    header = dict(delivery_id=identity, content_sha256=content_hash, snapshot_sha256=digest(snapshot),
                  phase=rich.model.phase, report_date=rich.model.report_date)
    receipt = root / "receipt.json"
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        if not receipt.exists():
            raise RuntimeError("UNKNOWN_DELIVERY_CHECK_ORIGINAL_RECEIPT") from None
        prior = json.loads(receipt.read_bytes())
        if prior.get("snapshot_sha256") != header["snapshot_sha256"]:
            raise ValueError("Delivery identity conflict")
        return prior
    (root / "snapshot.json").write_bytes(snapshot)
    if rich.attachments:
        folder = root / "attachments"
        folder.mkdir()
        for item in rich.attachments:
            (folder / item.filename).write_bytes(item.data)
    (root / "attempt.json").write_bytes(encoded(dict(**header, started_at=datetime.now(timezone.utc))))
    report_event("delivery_attempt", delivery_id=identity)
    try:
        result = send()
    except Exception as error:
        receipt.write_bytes(encoded(dict(**header, status=getattr(error, "outcome", "unknown"),
            http_status=getattr(error, "status_code", None), error=type(error).__name__,
            ended_at=datetime.now(timezone.utc))))
        raise
    result.update(header, ended_at=datetime.now(timezone.utc).isoformat())
    receipt.write_bytes(encoded(result))
    return result
