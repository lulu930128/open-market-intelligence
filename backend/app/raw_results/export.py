"""Publish immutable, replayable RawFetchResult bodies. Never compact the source."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import shutil
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from sqlalchemy import text
from app.db.market_history_files import atomic_json, file_hash, publication_lock


from app.config import settings
from app.db.session import SessionLocal

WIDTH = 4096


def snapshot(db, publication):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    row = db.execute(
        text("""
        SELECT publication_id::text, database_oid::text,
          (SELECT oid::text FROM pg_database WHERE datname=current_database()),
          'omi.raw_fetch_result'::regclass::oid::text,
          pg_snapshot_xmax(pg_current_snapshot())::text, transaction_timestamp()
        FROM omi_release.main_publication
    """)
    ).one()
    if row[0] != publication or row[1] != row[2]:
        raise ValueError("Source publication mismatch")
    return dict(
        publication=publication,
        source_oid=row[1],
        table_oid=row[3],
        xmax=row[4],
        as_of=row[5].isoformat(),
    )


def verify(path, expected):
    with ZipFile(path) as z:
        if z.namelist() != list(expected):
            raise ValueError("Member inventory mismatch")
        for name, digest in expected.items():
            if sha256(z.read(name)).hexdigest() != digest:
                raise ValueError("Body digest mismatch")


def export(folder, publication, cutoff, low, high, *, ids=None):
    part = folder / f"{low}.json"
    if part.exists():
        receipt = json.loads(part.read_bytes())
        if (
            receipt["publication"],
            receipt["cutoff"],
            receipt["lo"],
            receipt["hi"],
        ) != (publication, cutoff.isoformat(), low, high):
            raise ValueError("Batch identity changed")
        if receipt["rows"] and file_hash(folder / receipt["file"]) != receipt["sha256"]:
            raise ValueError("Previously verified file changed")
        return receipt
    if shutil.disk_usage(folder).free < 10 * 1024**3:
        raise RuntimeError("Insufficient headroom")
    tmp = folder / (uuid4().hex + ".partial")
    expected = {}
    total = 0
    pred = "id BETWEEN :lo AND :hi AND raw_text IS NOT NULL AND fetched_at < :cutoff"
    params = dict(lo=low, hi=high, cutoff=cutoff)
    if ids is not None:
        pred += " AND id=ANY(:ids)"
        params["ids"] = ids
    with SessionLocal() as db:
        meta = snapshot(db, publication)
        count = db.execute(
            text("SELECT count(*) FROM omi.raw_fetch_result WHERE " + pred), params
        ).scalar_one()
        with ZipFile(tmp, "x", compression=ZIP_DEFLATED, compresslevel=1) as z:
            query = text(
                "SELECT id,xmin::text,convert_to(raw_text,'UTF8') FROM omi.raw_fetch_result WHERE "
                + pred
                + " ORDER BY id"
            ).execution_options(yield_per=24)
            for pk, xmin, body in db.execute(query, params):
                digest = sha256(body).hexdigest()
                name = f"{pk}/{xmin}/{digest}"
                expected[name] = digest
                total += len(body)
                z.writestr(name, body)
    if len(expected) != count:
        raise ValueError("Captured row count changed")
    meta.update(
        lo=low,
        hi=high,
        cutoff=cutoff.isoformat(),
        rows=count,
        original_bytes=total,
        bytes=0,
    )
    if count:
        with tmp.open("rb+") as f:
            os.fsync(f.fileno())
        verify(tmp, expected)
        digest = file_hash(tmp)
        target = folder / (digest + ".zip")
        if not target.exists():
            os.link(tmp, target)
        if file_hash(target) != digest:
            raise ValueError("Published bytes changed")
        meta.update(
            file=target.name,
            sha256=digest,
            bytes=target.stat().st_size,
            mtime_ns=target.stat().st_mtime_ns,
        )
    tmp.unlink()
    atomic_json(part, meta)
    return meta


def _versions(folder, low, publication, identity):
    receipt = folder / f"{low}.json"
    if receipt.resolve(strict=True) != receipt:
        raise ValueError("Redirected receipt")
    part = json.loads(receipt.read_bytes())
    if (
        part["publication"] != publication
        or part["lo"] != low
        or any(part[k] != identity[k] for k in ("source_oid", "table_oid"))
        or not 0 <= int(identity["xmax"]) - int(part["xmax"]) < 2**31
    ):
        raise ValueError("Raw inventory changed")
    if not part["rows"]:
        return {}
    path = folder / part["file"]
    if (
        path.parent != folder
        or path.resolve(strict=True) != path
        or path.name != part["sha256"] + ".zip"
        or (path.stat().st_size, path.stat().st_mtime_ns)
        != (part["bytes"], part["mtime_ns"])
    ):
        raise ValueError("Unverified body file")
    with ZipFile(path) as z:
        return {int(k): v for k, v, _ in (n.split("/") for n in z.namelist())}


def incremental(cutoff):
    """Check ID/version pairs, including old revisions. Transfer changed bodies only."""
    root = settings.cold_category_path("raw").resolve(strict=True) / "responses"
    publication = str(settings.postgres_publication_id)
    if (
        root.resolve(strict=True) != root
        or cutoff > datetime.now(timezone.utc)
        or not settings.raw_response_cold_enabled
        or not settings.postgres_publication_id
    ):
        raise ValueError("Unbound raw storage")
    with publication_lock(root):
        current = json.loads((root / "current.json").read_bytes())
        if (
            current["publication"] != publication
            or current["status"] != "verified"
            or current["width"] != WIDTH
        ):
            raise ValueError("Wrong raw baseline")
        path = root / "changes.json"
        state = (
            json.loads(path.read_bytes())
            if path.is_file()
            else dict(
                publication=publication,
                buckets={},
                baseline=current["cutoff"],
                cutoff=current["cutoff"],
            )
        )
        if (
            state["publication"] != publication
            or state["baseline"] != current["cutoff"]
        ):
            raise ValueError("Baseline changed")
        if datetime.fromisoformat(state["cutoff"]) >= cutoff:
            return "caught_up"
        base = (
            root
            / publication
            / datetime.fromisoformat(current["cutoff"]).date().isoformat()
        )
        folder = root / publication / "changes" / uuid4().hex
        if folder.resolve() != folder:
            raise ValueError("Unexpected change folder")
        folder.mkdir(parents=True)
        with SessionLocal() as db:
            identity = snapshot(db, publication)
            maximum = db.execute(
                text(
                    "select max(id) from omi.raw_fetch_result where fetched_at < :cutoff"
                ),
                dict(cutoff=cutoff),
            ).scalar_one()
        changed = 0
        for low in range(1, maximum + 1, WIDTH):
            versions = (
                _versions(base, low, publication, identity)
                if low <= current["maximum"]
                else {}
            )
            for layer in state["buckets"].get(str(low), []):
                previous = folder.parent / layer["batch"]
                if (
                    previous.parent != folder.parent
                    or previous.resolve(strict=True) != previous
                ):
                    raise ValueError("Unexpected layer")
                versions.update(_versions(previous, low, publication, identity))
            high = min(low + WIDTH - 1, maximum)
            with SessionLocal() as db:
                snapshot(db, publication)
                rows = db.execute(
                    text("""select id,xmin::text from omi.raw_fetch_result
                    where id between :low and :high and raw_text is not null and fetched_at<:cutoff"""),
                    dict(low=low, high=high, cutoff=cutoff),
                )
                ids = [i for i, v in rows if versions.get(i) != v]
            if ids:
                result = export(folder, publication, cutoff, low, high, ids=ids)
                if result["rows"]:
                    state["buckets"].setdefault(str(low), []).append(
                        dict(
                            batch=folder.name,
                            cutoff=cutoff.isoformat(),
                            maximum=maximum,
                        )
                    )
                    changed += result["rows"]
        state.update(cutoff=cutoff.isoformat(), changed=changed)
        atomic_json(path, state)
        return changed
