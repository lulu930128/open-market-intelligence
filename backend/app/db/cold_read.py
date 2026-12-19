"""Read bounded archived projections, keeping live selection in the repository."""

from datetime import timezone
from decimal import Decimal
import logging
from types import SimpleNamespace

from sqlalchemy import literal_column
from sqlalchemy.orm import Query, make_transient_to_detached
from app.config import settings

log = logging.getLogger(__name__)


def enabled():
    from app.db.market_history import history_reader_preparation

    return (
        settings.market_history_cold_enabled
        and settings.postgres_publication_id
        and history_reader_preparation() == "ready"
    )


def quote(field):
    return '"' + field.replace('"', '""') + '"'


def convert(value, kind):
    if value is None:
        return None
    if kind == "numeric":
        return Decimal(value)
    if kind == "timestamp with time zone":
        return value.replace(tzinfo=timezone.utc)
    return value


def fetch(conn, root, meta, keys, fields):
    from app.db.cold_index import checked

    if not keys:
        return {}
    key = "revision_id" if "revision_id" in meta["columns"] else "id"
    groups = {}
    for pk, ver, slot in keys:
        groups.setdefault(slot, {})[pk] = str(ver)
    result = {}
    for slot, versions in groups.items():
        if not 0 <= slot < len(meta["files"]):
            raise ValueError("Invalid file slot")
        path = checked(root, meta["files"][slot])
        expressions = [
            f"timezone('UTC',{quote(field)})"
            if meta["columns"][field] == "timestamp with time zone"
            else quote(field)
            for field in fields
        ]
        sql = f"""select {key},_source_xmin,{",".join(expressions)}
         from read_parquet(?,hive_partitioning=false) where {key} in (select unnest(?))"""
        for pk, ver, *values in conn.execute(sql, [path, list(versions)]).fetchall():
            if versions.get(pk) != ver or pk in result:
                raise ValueError("Unexpected version")
            result[pk] = {
                c: convert(v, meta["columns"][c]) for c, v in zip(fields, values)
            }
    if len(result) != len(keys):
        raise ValueError("Incomplete selection")
    return result


def matching(db, name, ids, fields):
    """Only versions from the caller's own PG statement can contribute values."""
    if not ids or len(ids) > 5000:
        return {}
    try:
        import duckdb
        from app.db.cold_index import catalog, checked

        root, meta = catalog(name)
        if not set(fields) <= meta["columns"].keys():
            return {}
        if any(
            str(oid) != meta["table_oid"]
            or database != meta["source_oid"]
            or not 0 <= int(epoch) - int(meta["xmax"]) < 2**31
            for _, _, oid, database, epoch in ids
        ):
            return {}
        versions = {pk: ver for pk, ver, *_ in ids}
        with duckdb.connect(config={"threads": 1}) as conn:
            conn.execute("set TimeZone='UTC'")
            index = checked(root, meta["index"])
            keys = conn.execute(
                """select pk,ver,slot from read_parquet(?,hive_partitioning=false)
                where pk in (select unnest(?))""",
                [index, list(versions)],
            ).fetchall()
            return fetch(
                conn,
                root,
                meta,
                [k for k in keys if versions[k[0]] == str(k[1])],
                fields,
            )
    except (
        OSError,
        KeyError,
        ValueError,
        TypeError,
        ArithmeticError,
        duckdb.Error,
    ) as exc:
        log.warning("Archived %s unavailable (%s)", name, type(exc).__name__)
        return {}


def identity(name, key):
    return (
        key,
        literal_column(name + ".xmin::text"),
        literal_column(name + ".tableoid::oid"),
        literal_column(
            "(select oid::text from pg_database where datname=current_database())"
        ),
        literal_column("pg_snapshot_xmax(pg_current_snapshot())::text"),
    )


def observe(db, name, n):
    counter = db.info.setdefault("cold_rows", {})
    counter[name] = counter.get(name, 0) + n


class HistoricalQuery(Query):
    """Only created for read-only history GETs. Handle plain single-model pages."""

    def all(self):
        if (
            not self.is_single_entity
            or len(self.column_descriptions) != 1
            or not enabled()
            or self.session.get_bind().dialect.name != "postgresql"
            or self.session.info.get("market_history_request") is not None
            or self.session.new
            or self.session.dirty
            or self.session.deleted
        ):
            return super().all()
        from app.db.cold_tables import SPEC

        model = self.column_descriptions[0]["expr"]
        name = getattr(model, "__tablename__", None)
        if name not in SPEC or not hasattr(model, "id") or not isinstance(model, type):
            return super().all()
        stmt = self.statement
        if (
            stmt.get_execution_options().get("populate_existing")
            or stmt._for_update_arg is not None
            or stmt._distinct
            or stmt._group_by_clauses
            or stmt._with_options
            or stmt._limit_clause is None
            or not isinstance(getattr(stmt._limit_clause, "value", None), int)
            or not 0 < stmt._limit_clause.value <= 5000
        ):
            return super().all()
        keys = Query.all(self.with_entities(*identity(name, model.id)))
        if not keys:
            return []
        mapper = model.__mapper__
        if any(
            self.session.identity_key(model, row[0]) in self.session.identity_map
            for row in keys
        ):
            return super().all()
        fields = [c.name for c in model.__table__.columns]
        values = matching(self.session, name, keys, fields)
        if not values or len(values) != len(keys):
            return super().all()
        results = []
        for pk, *_ in keys:
            obj = model(
                **{
                    mapper.get_property_by_column(c).key: values[pk][c.name]
                    for c in model.__table__.columns
                }
            )
            make_transient_to_detached(obj)
            results.append(self.session.merge(obj, load=False))
        observe(self.session, name, len(results))
        return results


def journal_page(db, query, table, fields):
    """Reuse frozen revisions while preserving the ledger's ordering and visibility."""
    if (
        not db.info.get("archive_read")
        or not enabled()
        or db.get_bind().dialect.name != "postgresql"
    ):
        return db.execute(query).all()
    name = table.name
    keys = db.execute(
        query.with_only_columns(
            *identity(name, table.c.revision_id), maintain_column_froms=True
        )
    ).all()
    values = matching(db, name, keys, fields)
    if not values:
        return db.execute(query).all()
    if len(values) != len(keys):
        # A hot head and archived predecessors must share the same committed page.
        rows = db.execute(query.add_columns(*identity(name, table.c.revision_id))).all()
        values = matching(db, name, [r[-5:] for r in rows], fields)
        observe(db, name, len(values))
        return [
            SimpleNamespace(**values[r[-5]])
            if r[-5] in values
            else SimpleNamespace(**dict(zip(fields, r)))
            for r in rows
        ]
    observe(db, name, len(values))
    return [SimpleNamespace(**values[k[0]]) for k in keys]
