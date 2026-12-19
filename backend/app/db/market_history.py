"""Read version-matched history values for a bounded query owned by a market repository."""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from functools import cached_property, lru_cache
from hashlib import sha256
import json
import logging
import stat
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import literal_column
from sqlalchemy.orm import Bundle

from app.config import settings


_reader_preparation = "not_requested"


def prepare_owned_history_reader():
    """Bind native parameter types in memory before the Windows control pipe reader starts."""
    global _reader_preparation
    if (
        not settings.market_history_cold_enabled
        or _reader_preparation != "not_requested"
    ):
        return
    try:
        import duckdb

        with duckdb.connect(":memory:", config={"threads": 1}) as conn:
            row = conn.execute(
                "SELECT ?::VARCHAR, unnest(?::BIGINT[])", ["history", [1]]
            ).fetchone()
        if row != ("history", 1):
            raise ValueError("Unexpected history parameter binding result")
    except Exception as exc:
        # Degrade this interpreter once. Never retry native initialization in an HTTP worker.
        _reader_preparation = "unavailable"
        logging.getLogger(__name__).warning(
            "History reader initialization failed (%s)", type(exc).__name__
        )
    else:
        _reader_preparation = "ready"


def history_reader_preparation():
    return _reader_preparation


@lru_cache(maxsize=4)
def _manifest(file: Path, digest: str):
    content = file.read_bytes()
    if sha256(content).hexdigest() != digest:
        raise ValueError("History manifest digest mismatch")
    return json.loads(content)


def _catalog(root: Path):
    pointer = json.loads((root / "market-history.json").read_bytes())
    if pointer["contract"] != "omi.market-history.v1" or pointer["publication"] != str(
        settings.postgres_publication_id
    ):
        raise ValueError("History belongs to another publication")
    path = (root / pointer["manifest"]).resolve(strict=True)
    if path.parent != (root / "manifests").resolve(strict=True):
        raise ValueError("Invalid history manifest location")
    data = _manifest(path, pointer["sha256"])
    if data["publication"] != pointer["publication"] or data["status"] != "verified":
        raise ValueError("Unverified history manifest")
    return data


def _date(value, zone):
    return value.astimezone(zone).date() if isinstance(value, datetime) else value


class _HistoryRead:
    """One historical scope pins an immutable manifest and lazily owns one DuckDB connection."""

    def __init__(self, region, stack):
        self.region = region
        self.stack = stack

    @cached_property
    def root(self):
        return settings.cold_category_path("history").resolve(strict=True)

    @cached_property
    def catalog(self):
        return _catalog(self.root)

    @cached_property
    def connection(self):
        import duckdb

        conn = self.stack.enter_context(duckdb.connect(config={"threads": 1}))
        conn.execute("SET TimeZone='UTC'")
        return conn


def _plain_path(path, *, directory):
    # Walk only the fixed layout below the resolved root. Refuse links, including
    # Windows junctions, without repeatedly resolving the entire ancestor chain.
    info = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not check(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Invalid history path")
    return info


def _partition_file(folder, region, name, period, part):
    filename = part["sha256"] + ".parquet"
    if (
        len(part["sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in part["sha256"])
        or part["path"] != f"{region}/{name}/period={period}/{filename}"
    ):
        raise ValueError("Invalid partition path")
    directory = folder / f"period={period}"
    _plain_path(directory, directory=True)
    file = directory / filename
    info = _plain_path(file, directory=False)
    if (info.st_size, info.st_mtime_ns) != (part["bytes"], part["mtime_ns"]):
        raise ValueError("Partition identity changed")
    return str(file)


def _typed_records(reader, name, grouped, fields, sort_key=None):
    if not grouped:
        return
    catalog, region = reader.catalog, reader.region
    if "snapshot_files" in catalog:
        ids = set().union(*grouped.values())
        files = dict.fromkeys(catalog["snapshot_files"], ids)
    else:
        files = _history_files(reader.root, catalog, region, name, grouped)
    if files:
        yield from _scan(reader, files, catalog["datasets"][name]["columns"], fields, sort_key)


def _history_files(root, catalog, region, name, grouped):
    folder = root / region / name
    _plain_path(folder.parent, directory=True)
    _plain_path(folder, directory=True)
    files = {}
    for period, keys in grouped.items():
        part = catalog["partitions"].get(f"{region}/{name}/{period}")
        if part:
            files[_partition_file(folder, region, name, period, part)] = keys
    return files


def _scan(reader, files, columns, fields, sort_key):
    expressions = []
    for field in fields:
        quoted = '"' + field.replace('"', '""') + '"'
        expressions.append(
            f"timezone('UTC', {quoted})" if columns[field] == "TIMESTAMPTZ" else quoted
        )
    # One parameterized scan across the selected partitions. Keep both the exact
    # membership and its partition, even if an ID moved between generations.
    ids = set().union(*files.values())
    sql = (
        "SELECT filename,id,"
        + ",".join(expressions)
        + " FROM read_parquet(?,hive_partitioning=false,filename=true)"
        + " WHERE id BETWEEN ? AND ? AND id IN (SELECT unnest(?::BIGINT[]))"
    )
    params = [list(files), min(ids), max(ids), list(ids)]
    if sort_key:
        # Physical sort order from publish-market-history. PG supplied the value.
        field, value = sort_key
        sql += f' AND "{field}" = ?'
        params.append(value)
    for file, pk, *row in reader.connection.execute(sql, params).fetchall():
        if pk in files[file]:
            yield tuple(
                value.replace(tzinfo=timezone.utc)
                if value is not None and columns[field] == "TIMESTAMPTZ"
                else value
                for field, value in zip(fields, row)
            )


def _values(reader, model, grouped, sort_key, projection):
    name = model.__tablename__
    columns = reader.catalog["datasets"][name]["columns"]
    if isinstance(projection, Bundle):
        # Match the repository's scalar projection, retaining version identity
        # even for lineage bundles which do not expose the physical primary key.
        columns = dict.fromkeys(["id", "_source_xmin", *projection.columns.keys()])
    result = {}
    for row in _typed_records(reader, name, grouped, columns, sort_key):
        values = dict(zip(columns, row))
        result[(values["id"], values.pop("_source_xmin"))] = SimpleNamespace(**values)
    return result


@contextmanager
def historical_request(db, region, end):
    """Only an explicitly dated historical consumer may consult HDD."""
    if not settings.market_history_cold_enabled:
        yield
        return
    zone = ZoneInfo("Asia/Taipei" if region == "TW" else "America/New_York")
    previous = db.info.get("market_history_request")
    with ExitStack() as stack:
        if end is not None and _date(end, zone) < datetime.now(zone).date():
            db.info["market_history_request"] = _HistoryRead(region, stack)
        else:
            db.info.pop("market_history_request", None)
        try:
            yield
        finally:
            if previous is None:
                db.info.pop("market_history_request", None)
            else:
                db.info["market_history_request"] = previous


def history_rows(query, *, region, start, end, anchor, slots):
    """Retain SQL predicates, membership, ordering, raw receipts and revision visibility.

    slots maps projection offsets to unaliased canonical tables. A changed or hot
    row is loaded by the original bounded query. Its *new* tuple versions decide
    which immutable values may be reused even under READ COMMITTED.
    """
    info = query.session.info
    info.pop("market_history_last_read", None)

    def observed(hdd, hot_rows, reason):
        item = dict(archive_rows=hdd, hot_rows=hot_rows, reason=reason)
        info["market_history_last_read"] = item
        if "market_history_observations" in info:
            info["market_history_observations"].append(item)

    def hot(reason):
        values = query.all()
        observed(0, len(values), reason)
        return values

    if (
        not settings.market_history_cold_enabled
        or start is None
        or not settings.postgres_publication_id
    ):
        if "market_history_observations" not in info:
            return query.all()
        return hot("disabled_or_unbound")
    reader = info.get("market_history_request")
    if reader is None or reader.region != region:
        return hot("hot_request")
    if _reader_preparation == "unavailable":
        return hot("reader_initialization_failed")
    zone = ZoneInfo("Asia/Taipei" if region == "TW" else "America/New_York")
    if (
        end is None
        or _date(end, zone) >= datetime.now(zone).date()
        or query.session.get_bind().dialect.name != "postgresql"
    ):
        return hot("hot_window_or_development_database")
    import duckdb

    try:
        catalog = reader.catalog
        if _date(start, zone) >= date.fromisoformat(
            catalog["datasets"][slots[0][1].__tablename__]["local_exclusive_cutoff"][
                region
            ]
        ):
            return hot("hot_window")
    except (OSError, ValueError, TypeError, KeyError):
        return hot("manifest_unavailable")
    fields = [d["expr"] for d in query.column_descriptions]
    slots = dict(slots)
    versions = [literal_column(m.__tablename__ + ".xmin::text") for m in slots.values()]
    # Include tableoid and the source transaction epoch to exclude foreign/recreated
    # tables and wrapped transaction IDs from row-version comparisons.
    identity_cols = []
    for m, version in zip(slots.values(), versions):
        identity_cols.extend(
            (m.id, version, literal_column(m.__tablename__ + ".tableoid::oid"))
        )
    tail = [(i, col) for i, col in enumerate(fields) if i not in slots]
    primary = slots[0]
    key = {"market_intraday_bar": "stock_id", "us_daily_price": "symbol"}.get(
        primary.__tablename__
    )
    if "snapshot_files" in catalog:
        key = "stock_id"
    sort_column = getattr(primary, key, None) if key else None
    id_rows = query.with_entities(
        anchor,
        *identity_cols,
        literal_column("pg_snapshot_xmax(pg_current_snapshot())::text"),
        literal_column(
            "(SELECT oid::text FROM pg_database WHERE datname=current_database())"
        ),
        *(col for _, col in tail),
        *([sort_column] if sort_column is not None else []),
    ).all()
    if not id_rows:
        observed(0, 0, "empty")
        return []
    epoch_pos = 1 + 3 * len(slots)
    source_xmax = catalog.get("snapshot_xmax")
    if (
        id_rows[0][epoch_pos + 1] != catalog["source_oid"]
        or not source_xmax
        or not 0 <= int(id_rows[0][epoch_pos]) - int(source_xmax) < 2**31
    ):
        return hot("source_identity_or_epoch")
    sort_key = None
    if (
        sort_column is not None
        and id_rows[0][-1] is not None
        and all(row[-1] == id_rows[0][-1] for row in id_rows)
    ):
        sort_key = (key, id_rows[0][-1])
    cached = {}
    try:
        for j, (i, model) in enumerate(slots.items()):
            grouped = defaultdict(set)
            oid = catalog["datasets"][model.__tablename__]["table_oid"]
            for row in id_rows:
                pk, _, tableoid = row[1 + 3 * j : 4 + 3 * j]
                if pk is None or str(tableoid) != oid:
                    continue
                day = _date(row[0], zone)
                period = (
                    day if "intraday" in model.__tablename__ else day.replace(day=1)
                )
                grouped[period.isoformat()].add(pk)
            cached[i] = _values(
                reader, model, grouped, sort_key if i == 0 else None, fields[i]
            )
    except (OSError, ValueError, TypeError, KeyError, duckdb.Error):
        return hot("partition_unavailable")

    def pick(i, j, row, base):
        pk, ver, tableoid = row[base + 3 * j : base + 3 * j + 3]
        if (
            pk is None
            or str(tableoid) != catalog["datasets"][slots[i].__tablename__]["table_oid"]
        ):
            return None
        return cached[i].get((pk, ver))

    result = []
    for row in id_rows:
        values = [None] * len(fields)
        for j, i in enumerate(slots):
            values[i] = pick(i, j, row, 1)
            if row[1 + 3 * j] is not None and values[i] is None:
                break
        else:
            for j, (i, _) in enumerate(tail):
                values[i] = row[epoch_pos + 2 + j]
            result.append(tuple(values))
            continue
        break
    if len(result) == len(id_rows):
        observed(len(result), 0, "verified_archive")
        return result
    # Read one fresh coherent page if any member was revised, added or hot.
    result = []
    hits = 0
    for row in query.add_columns(*identity_cols).all():
        values = list(row[: len(fields)])
        fully_archived = True
        for j, i in enumerate(slots):
            archived = pick(i, j, row, len(fields))
            if archived is not None:
                values[i] = archived
            elif values[i] is not None:
                fully_archived = False
        hits += int(fully_archived)
        result.append(tuple(values))
    observed(hits, len(result) - hits, "hot_or_revision_mismatch")
    return result


TW_SNAPSHOTS = {"institutional_trade_daily", "margin_trading_daily", "monthly_revenue"}


def _tw_snapshot(root, model):
    name = model.__tablename__
    publication = str(settings.postgres_publication_id)
    if name not in TW_SNAPSHOTS:
        raise ValueError("Unregistered history table")
    base = root / "datasets" / "TW"
    pointer = base / "current.json"
    if pointer.resolve(strict=True) != pointer:
        raise ValueError("Redirected snapshot pointer")
    item = json.loads(pointer.read_bytes())[name]
    day = date.fromisoformat(item["before"]).isoformat()
    folder = base / name / publication / day
    receipt = folder / "verified.json"
    if receipt.resolve(strict=True) != receipt or not receipt.is_relative_to(root):
        raise ValueError("Redirected snapshot")
    meta = _manifest(receipt, item["sha256"])
    if (meta["contract"] != "omi.cold-snapshot.v1" or meta["status"] != "verified"
            or meta["publication"] != publication or meta["table"] != name
            or meta["before"] != day or meta["timezone"] != "Asia/Taipei"
            or set(meta["columns"]) != set(model.__table__.columns.keys())
            or meta["rows"] != meta["distinct_keys"] or meta["different_rows"]):
        raise ValueError("Snapshot binding changed")
    files = []
    for part in meta.get("parts", [meta]):
        digest = part["sha256"]
        if (len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                or part["file"] != digest + ".parquet"):
            raise ValueError("Invalid file identity")
        file = folder / part["file"]
        info = _plain_path(file, directory=False)
        if (info.st_size, info.st_mtime_ns) != (part["bytes"], part["mtime_ns"]):
            raise ValueError("Snapshot file changed")
        files.append(str(file))
    columns = {k: "TIMESTAMPTZ" if v == "timestamp with time zone" else v
               for k, v in meta["columns"].items()}
    columns["_source_xmin"] = "VARCHAR"
    dataset = dict(columns=columns, table_oid=meta["table_oid"], local_exclusive_cutoff={"TW": day})
    return dict(snapshot_files=files, datasets={name: dataset},
                source_oid=meta["source_oid"], snapshot_xmax=meta["xmax"])


def historical_page(query, model, anchor, start, end):
    """Dated public TW history only. Keep repository predicates, limit and order."""
    db = query.session
    # The registered API session also sees revisions published after the initial
    # three-table TW snapshot. Preserve the initial reader for existing callers.
    if db.info.get("archive_read"):
        return query.all()
    if (not start or not end or not settings.postgres_publication_id
            or db.get_bind().dialect.name != "postgresql"):
        return query.all()
    with historical_request(db, "TW", end):
        reader = db.info.get("market_history_request")
        if not settings.market_history_cold_enabled or reader is None:
            return query.all()
        try:
            root = settings.cold_category_path("fundamentals").resolve(strict=True)
            reader.catalog = _tw_snapshot(root, model)
        except (OSError, ValueError, TypeError, KeyError):
            return query.all()
        rows = history_rows(query.with_entities(model, model.id), region="TW",
                            start=start, end=end, anchor=anchor, slots=[(0, model)])
        return [row[0] for row in rows]


def history_daily_revisions(query, current_model, revision_model, end):
    """Keep the original PIT ranking, effective raw ID and receipt replay decisions."""
    rows = query.all()
    info = query.session.info
    info.pop("market_history_last_read", None)
    hits = 0
    reason = "hot_request"
    result = rows
    reader = info.get("market_history_request")
    if (
        rows
        and settings.market_history_cold_enabled
        and settings.postgres_publication_id
        and reader is not None
        and reader.region == "TW"
        and end < datetime.now(ZoneInfo("Asia/Taipei")).date()
        and query.session.get_bind().dialect.name == "postgresql"
    ):
        if _reader_preparation == "unavailable":
            item = dict(
                archive_rows=0,
                hot_rows=len(rows),
                reason="reader_initialization_failed",
            )
            info["market_history_last_read"] = item
            if "market_history_observations" in info:
                info["market_history_observations"].append(item)
            return rows
        import duckdb

        try:
            cols = tuple(c.name for c in current_model.__table__.columns)
            groups = defaultdict(set)
            for price, *_ in rows:
                groups[price.trade_date.replace(day=1).isoformat()].add(price.id)
            archived = set()
            # The PIT union can project a synthetic effective raw ID. Only a full
            # field match may substitute a physical version for a selected row.
            for model in (current_model, revision_model):
                archived.update(
                    _typed_records(reader, model.__table__.name, groups, cols)
                )
            by_value = {
                value: SimpleNamespace(**dict(zip(cols, value))) for value in archived
            }
            result = []
            for price, *tail in rows:
                exact = by_value.get(tuple(getattr(price, c) for c in cols))
                hits += int(exact is not None)
                result.append((exact if exact is not None else price, *tail))
            reason = (
                "verified_pit_values"
                if hits == len(rows)
                else "pit_value_or_version_mismatch"
            )
        except (OSError, KeyError, ValueError, TypeError, duckdb.Error):
            hits, result, reason = 0, rows, "partition_unavailable"
    if settings.market_history_cold_enabled or "market_history_observations" in info:
        item = dict(archive_rows=hits, hot_rows=len(rows) - hits, reason=reason)
        info["market_history_last_read"] = item
        if "market_history_observations" in info:
            info["market_history_observations"].append(item)
    return result
