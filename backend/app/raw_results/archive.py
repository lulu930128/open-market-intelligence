"""Optional version-bound body reader for explicit raw-result detail requests only."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from zipfile import BadZipFile, ZipFile
import zlib

from sqlalchemy import literal_column, select

from app.config import settings
from app.db.models import RawFetchResult


def _read(root, publication, row):
    current = json.loads((root / "current.json").read_bytes())
    delta = root / "changes.json"
    if delta.exists():
        changes = json.loads(delta.read_bytes())
        if changes["publication"] != publication:
            return None
        low = 1 + ((row["id"] - 1) // 4096) * 4096
        for layer in reversed(changes["buckets"].get(str(low), [])):
            folder = root / publication / "changes" / layer["batch"]
            if (
                folder.parent != root / publication / "changes"
                or folder.resolve(strict=True) != folder
            ):
                return None
            try:
                value = _read_batch(
                    root,
                    publication,
                    row,
                    dict(current, cutoff=layer["cutoff"], maximum=layer["maximum"]),
                    folder,
                )
            except KeyError:
                continue
            if value is not None:
                return value
    return _read_batch(root, publication, row, current)


def _read_batch(root, publication, row, current, folder=None):
    if (
        current["contract"] != "omi.raw-bodies.v1"
        or current["status"] != "verified"
        or current["publication"] != publication
        or current["width"] != 4096
        or not 1 <= row["id"] <= current["maximum"]
    ):
        return None
    cutoff = datetime.fromisoformat(current["cutoff"])
    if row["fetched_at"] >= cutoff:
        return None
    folder = folder or root / publication / cutoff.date().isoformat()
    lo = 1 + ((row["id"] - 1) // current["width"]) * current["width"]
    receipt = folder / f"{lo}.json"
    if receipt.resolve(strict=True) != receipt:
        return None
    part = json.loads(receipt.read_bytes())
    if (
        part["publication"] != publication
        or part["cutoff"] != current["cutoff"]
        or part["table_oid"] != row["_table"]
        or part["source_oid"] != row["_database"]
        or not 0 <= int(row["_now"]) - int(part["xmax"]) < 2**31
        or part["lo"] != lo
        or part["hi"] < row["id"]
        or not part["rows"]
        or len(part["sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in part["sha256"])
        or part["file"] != part["sha256"] + ".zip"
    ):
        return None
    path = folder / part["file"]
    if path.resolve(strict=True) != path:
        return None
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns) != (part["bytes"], part["mtime_ns"]):
        return None
    # Membership, version and exact digest are all from one PG statement. Even a
    # stale or damaged receipt cannot make a different payload visible.
    name = f"{row['id']}/{row['_version']}/{row['_digest']}"
    with ZipFile(path) as archive:
        entry = archive.getinfo(name)
        if entry.file_size != row["_size"]:
            return None
        body = archive.read(entry)
    if sha256(body).hexdigest() != row["_digest"]:
        return None
    return body.decode("utf-8")


def archived_detail(db, raw_result_id):
    db.info.pop("raw_response_archive", None)
    if (
        not settings.raw_response_cold_enabled
        or not settings.postgres_publication_id
        or db.get_bind().dialect.name != "postgresql"
    ):
        return None
    columns = [c for c in RawFetchResult.__table__.columns if c.name != "raw_text"]
    statement = select(
        *columns,
        literal_column("xmin::text").label("_version"),
        literal_column("tableoid::oid::text").label("_table"),
        literal_column(
            "(SELECT oid::text FROM pg_database WHERE datname=current_database())"
        ).label("_database"),
        literal_column("pg_snapshot_xmax(pg_current_snapshot())::text").label("_now"),
        literal_column("octet_length(raw_text)").label("_size"),
        literal_column("encode(sha256(convert_to(raw_text,'UTF8')),'hex')").label(
            "_digest"
        ),
    ).where(RawFetchResult.id == raw_result_id, RawFetchResult.raw_text.is_not(None))
    row = db.execute(statement).mappings().one_or_none()
    if (
        not row
        or not row["fetched_at"]
        or row["fetched_at"].astimezone(timezone.utc).date()
        >= datetime.now(timezone.utc).date()
    ):
        return None
    try:
        root = settings.cold_category_path("raw").resolve(strict=True) / "responses"
        if root.resolve(strict=True) != root:
            return None
        body = _read(root, str(settings.postgres_publication_id), row)
    except (
        BadZipFile,
        OSError,
        KeyError,
        ValueError,
        TypeError,
        EOFError,
        RuntimeError,
        zlib.error,
    ):
        return None
    if body is None:
        return None
    db.info["raw_response_archive"] = "verified"
    return SimpleNamespace(raw_text=body, **{c.name: row[c.name] for c in columns})
