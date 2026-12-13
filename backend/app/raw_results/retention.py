"""Rank-based Raw retention with bounded payload reads."""

from codecs import getincrementaldecoder
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import RawFetchResult


_FETCH_ROWS = 256


def _is_older_than(value: datetime, cutoff: datetime) -> bool:
    if value.tzinfo is None:
        return value < cutoff.replace(tzinfo=None)
    return value < cutoff


def _collect_candidates(connection, *, keep_latest, cutoff, limit):
    raw = RawFetchResult.__table__.c
    query = (select(raw.id, raw.source_id, raw.fetched_at)
             .where(raw.raw_text.is_not(None))
             .order_by(raw.source_id, raw.fetched_at.desc(), raw.id.desc())
             .execution_options(yield_per=_FETCH_ROWS))
    candidates = []
    source = None
    seen = 0
    with connection.execute(query) as rows:
        for raw_id, source_id, fetched_at in rows:
            if source_id != source:
                source, seen = source_id, 0
            seen += 1
            if seen > keep_latest and (cutoff is None or _is_older_than(fetched_at, cutoff)):
                candidates.append(raw_id)
                if len(candidates) >= limit:
                    break
    return candidates


def _measure_chars(connection, ids):
    if not ids:
        return 0
    raw = RawFetchResult.__table__.c
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        driver = connection.connection.driver_connection
        decoder = getincrementaldecoder(connection.exec_driver_sql("PRAGMA encoding").scalar_one())
    total = 0
    # Only measure selected IDs, in fixed-size projections. SQLite length(TEXT)
    # stops at NUL, so count decoded characters in bounded chunks instead.
    for start in range(0, len(ids), _FETCH_ROWS):
        batch = ids[start:start + _FETCH_ROWS]
        field = func.typeof(raw.raw_text) if sqlite else func.length(raw.raw_text)
        query = select(raw.id, field).where(raw.id.in_(batch), raw.raw_text.is_not(None))
        metadata = {raw_id: value for raw_id, value in connection.execute(query)}
        if metadata.keys() != set(batch):
            raise RuntimeError("Raw retention candidate changed during measurement")
        for raw_id, kind_or_length in metadata.items():
            if not sqlite:
                total += kind_or_length
                continue
            with driver.blobopen(RawFetchResult.__tablename__, "raw_text", raw_id, readonly=True) as payload:
                if kind_or_length == "blob":
                    total += len(payload)
                else:
                    decode = decoder().decode
                    while data := payload.read(65_536):
                        total += len(decode(data))
                    total += len(decode(b"", final=True))
    return total


def compact_raw_fetch_results(
    db: Session,
    keep_latest_per_source: int = 200,
    max_age_days: int | None = None,
    dry_run: bool = True,
    limit: int = 1000,
) -> dict:
    """Clear raw text by the existing rank/age policy on an explicit apply.

    Rank and age alone do not qualify a receipt for lineage- or replay-safe removal.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max_age_days)
        if max_age_days is not None
        else None
    )
    borrowed = db.in_transaction()
    read_savepoint = False
    try:
        connection = db.connection()
        if connection.dialect.name == "sqlite":
            driver = connection.connection.driver_connection
            if not driver.in_transaction:
                if dry_run and borrowed:
                    # Pin a snapshot and release it without touching caller
                    # state or flushing pending ORM work.
                    connection.exec_driver_sql("SAVEPOINT raw_retention_preview")
                    read_savepoint = True
                else:
                    # A concurrent commit makes the WAL snapshot ineligible
                    # for writer upgrade. Leave the prior selection unmodified.
                    connection.exec_driver_sql("BEGIN")
        elif connection.dialect.name == "postgresql" and not dry_run and not borrowed:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        candidates = _collect_candidates(connection, keep_latest=keep_latest_per_source, cutoff=cutoff, limit=limit)
        released_chars = _measure_chars(connection, candidates)
        if not dry_run:
            for start in range(0, len(candidates), _FETCH_ROWS):
                batch = candidates[start:start + _FETCH_ROWS]
                statement = (update(RawFetchResult)
                             .where(RawFetchResult.id.in_(batch), RawFetchResult.raw_text.is_not(None))
                             .values(raw_text=None)
                             .returning(RawFetchResult.id))
                if set(db.scalars(statement)) != set(batch):
                    raise RuntimeError("Raw retention candidate changed before update")
            db.commit()
    except Exception:
        if not dry_run:
            db.rollback()
        raise
    finally:
        if read_savepoint:
            connection.exec_driver_sql("RELEASE SAVEPOINT raw_retention_preview")
        if dry_run and not borrowed:
            db.rollback()

    return {
        "dry_run": dry_run,
        "keep_latest_per_source": keep_latest_per_source,
        "max_age_days": max_age_days,
        "limit": limit,
        "candidate_count": len(candidates),
        "compacted_count": 0 if dry_run else len(candidates),
        "released_chars": released_chars,
        "candidate_ids": candidates[:100],
    }
