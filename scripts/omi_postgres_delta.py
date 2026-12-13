"""Compare a registered backup with SQLite, including removals and edits below the high water mark."""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import struct
from graphlib import TopologicalSorter
from time import monotonic
from uuid import uuid4

from omi_postgres_import import guard, ident, next_identity, pg_type, validate_catalog


def windows(db, table):
    keys = list(table.primary_key)
    if len(keys) != 1 or pg_type(keys[0]) != "bigint":
        yield None
        return
    key, name = ident(keys[0].name), ident(table.name)
    width = 2000 if table.name in {"raw_fetch_result", "ai_report"} else 100000
    previous = None
    while True:
        condition = "" if previous is None else f" WHERE {key}>?"
        args = () if previous is None else (previous,)
        candidates = [db.execute(f"SELECT min({key}) FROM {schema}.{name}" + condition, args).fetchone()[0]
                      for schema in ("main", "baseline")]
        first = min((n for n in candidates if n is not None), default=None)
        if first is None:
            return
        previous = min(first + width - 1, 2**63 - 1)
        yield first, previous


def _difference_queries(table, bounds, *, full_rows=False):
    name = ident(table.name)
    keys = [ident(c.name) for c in table.primary_key]
    columns = [ident(c.name) for c in table.columns if not c.primary_key]
    match = " AND ".join(f"a.{k} = b.{k} COLLATE BINARY" for k in keys)
    fields = [ident(col.name) for col in table.columns] if full_rows else keys
    projected = ",".join(f"a.{k}" for k in fields)
    scope = f"a.{keys[0]} BETWEEN ? AND ?" if bounds is not None else "1"
    args = bounds or ()
    different = " OR ".join(
        f"a.{c} IS NOT b.{c} COLLATE BINARY OR typeof(a.{c}) <> typeof(b.{c})" for c in columns
    ) or "0"
    yield f"""
        SELECT CASE WHEN b.{keys[0]} IS NULL THEN 'insert' ELSE 'update' END, {projected}
        FROM main.{name} a LEFT JOIN baseline.{name} b ON {match}
        WHERE {scope} AND (b.{keys[0]} IS NULL OR {different})
    """, args
    yield f"""
        SELECT 'delete', {projected} FROM baseline.{name} a
        WHERE {scope} AND NOT EXISTS (SELECT 1 FROM main.{name} b WHERE {match})
    """, args


def changed_keys(db, table, bounds):
    """Both inputs must be on the caller's read transaction for a final comparison."""
    for query, args in _difference_queries(table, bounds):
        yield from db.execute(query, args)


def _check_images(target, table):
    """Hash the exact ordered SQLite values, including their storage classes."""
    relation = ident(table.name)
    fields = ",".join(ident(c.name) for c in table.columns)
    keys = ",".join(ident(c.name) for c in table.primary_key)
    return _digest_images(table, target.execute(f"SELECT _change,{fields} FROM {relation} ORDER BY {keys}"))


def _digest_images(table, rows):
    digest = sha256()
    counts = Counter()
    for row in rows:
        if row[0] not in {"insert", "update", "delete"}:
            raise ValueError(f"Invalid delta operation: {table.name}")
        counts[row[0]] += 1
        for value in row:
            if value is None:
                tag, data = b"N", b""
            elif isinstance(value, int):
                tag, data = b"I", struct.pack(">q", value)
            elif isinstance(value, float):
                tag, data = b"R", struct.pack(">d", value)
            elif isinstance(value, str):
                tag, data = b"T", value.encode("utf-8")
            else:
                tag, data = b"B", value
            digest.update(tag + len(data).to_bytes(8, "big"))
            digest.update(data)
    return counts["insert"], counts["update"], counts["delete"], digest.hexdigest()


def verify_source_delta(source, delta, table, check):
    """Reconcile the saved change set with both sealed inputs, not just its own metadata."""
    order = ",".join(f"{ident(c.name)} COLLATE BINARY" for c in table.primary_key)
    def rows():
        for bounds in windows(source, table):
            check()
            first, second = _difference_queries(table, bounds, full_rows=True)
            query = f"SELECT * FROM ({first[0]} UNION ALL {second[0]}) ORDER BY {order}"
            yield from source.execute(query, first[1] + second[1])
    stored = delta.execute("SELECT inserts,updates,deletes,sha256 FROM _receipt WHERE relation=?",
                           (table.name,)).fetchone()
    if _digest_images(table, rows()) != stored or _check_images(delta, table) != stored:
        raise ValueError(f"Final source change set mismatch: {table.name}")


def _verify_delta_table(target, table, source):
    recorded = target.execute("SELECT inserts,updates,deletes,sha256,next_identity FROM _receipt WHERE relation=?",
                              (table.name,)).fetchone()
    sequence = next_identity(source, table) if table.autoincrement_column is not None else None
    if recorded != (*_check_images(target, table), sequence):
        raise ValueError(f"Delta receipt mismatch: {table.name}")


def capture_delta(root, tables, baseline, final, fingerprints, *, cancellation_root=None):
    """Collect exact row images from two verified, closed backups of the same source."""
    if baseline.samefile(final):
        raise ValueError("Two independently published backups required")
    identity = sha256(json.dumps(fingerprints).encode()).hexdigest()
    output = root / f"delta-{identity}.db"
    partial = output.with_suffix(".partial")
    for path in (output, partial):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError("Delta file alias")
    with closing(sqlite3.connect(final.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        source.execute("ATTACH DATABASE ? AS baseline", (baseline.as_uri() + "?mode=ro&immutable=1",))
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        if source.execute("""SELECT EXISTS(SELECT * FROM
              (SELECT type,name,tbl_name,sql FROM main.sqlite_schema EXCEPT
               SELECT type,name,tbl_name,sql FROM baseline.sqlite_schema))
              OR EXISTS(SELECT * FROM (SELECT type,name,tbl_name,sql FROM baseline.sqlite_schema EXCEPT
               SELECT type,name,tbl_name,sql FROM main.sqlite_schema))""").fetchone()[0]:
            raise ValueError("Backup schemas differ")
        if output.exists():
            with closing(sqlite3.connect(output.as_uri() + "?mode=ro", uri=True)) as published:
                if (published.execute("SELECT baseline,final FROM _origin").fetchall() != [tuple(fingerprints)]
                        or {r[0] for r in published.execute("SELECT relation FROM _receipt")} != set(tables)
                        or published.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
                    raise ValueError("Published delta verification failed")
                for table in tables.values():
                    guard(cancellation_root or root)
                    _verify_delta_table(published, table, source)
            print(json.dumps(dict(delta=output.name, tables=len(tables), reused=True, production=False)))
            return output
        with closing(sqlite3.connect(partial)) as target:
            target.execute("BEGIN IMMEDIATE")
            if not target.execute("SELECT 1 FROM sqlite_schema WHERE name='_origin'").fetchone():
                target.execute("CREATE TABLE _origin (baseline TEXT NOT NULL, final TEXT NOT NULL)")
                target.execute("INSERT INTO _origin VALUES (?,?)", fingerprints)
                target.execute("""CREATE TABLE _receipt (relation TEXT PRIMARY KEY, inserts INTEGER NOT NULL,
                    updates INTEGER NOT NULL, deletes INTEGER NOT NULL, sha256 TEXT NOT NULL, next_identity INTEGER)""")
            if target.execute("SELECT * FROM _origin").fetchall() != [tuple(fingerprints)]:
                raise ValueError("Partial delta origin mismatch")
            target.commit()
            for name, table in sorted(tables.items()):
                target.execute("BEGIN IMMEDIATE")
                if target.execute("SELECT 1 FROM _receipt WHERE relation=?", (name,)).fetchone():
                    _verify_delta_table(target, table, source)
                    target.rollback()
                    continue
                cols = [ident(col.name) for col in table.columns]
                keys = ",".join(ident(col.name) for col in table.primary_key)
                # No affinity on business columns: preserve SQLite storage classes including raw BLOBs.
                relation = ident(name)
                target.execute(f"CREATE TABLE {relation} (_change TEXT NOT NULL, {','.join(cols)}, PRIMARY KEY ({keys})) WITHOUT ROWID")
                insert = f"INSERT INTO {relation} VALUES ({','.join('?' for _ in range(len(cols)+1))})"
                for bounds in windows(source, table):
                    guard(cancellation_root or root)
                    for query, args in _difference_queries(table, bounds, full_rows=True):
                        target.executemany(insert, source.execute(query, args))
                sequence = next_identity(source, table) if table.autoincrement_column is not None else None
                target.execute("INSERT INTO _receipt VALUES (?,?,?,?,?,?)",
                               (name, *_check_images(target, table), sequence))
                target.commit()
            if ({r[0] for r in target.execute("SELECT relation FROM _receipt")} != set(tables)
                    or target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
                raise ValueError("Delta integrity check failed")
    partial.rename(output)
    print(json.dumps(dict(delta=output.name, tables=len(tables), source_frozen="unverified", production=False)))
    return output


def _final_views(pg, source, delta, tables, check):
    from omi_postgres_import import scan
    receipts = {}
    for name, table in tables.items():
        check()
        print(json.dumps(dict(phase="verify_delta", table=name)), flush=True)
        verify_source_delta(source, delta, table, check)
        seq = next_identity(source, table) if table.autoincrement_column is not None else None
        info = delta.execute("SELECT inserts,updates,deletes,next_identity FROM _receipt WHERE relation=?",
                             (name,)).fetchone()
        if info[-1] != seq:
            raise ValueError(f"Final sequence mismatch: {name}")
        receipts[name] = info
        relation = ident(name)
        data = ident("d_" + name)
        fields = ",".join(ident(c.name) for c in table.columns)
        keys = ",".join(ident(c.name) for c in table.primary_key)
        if not any(info[:3]):
            pg.execute(f"CREATE TEMP VIEW {relation} AS SELECT * FROM stage.{relation}")
            continue
        pg.execute(f"CREATE TEMP TABLE {data} ON COMMIT DROP AS "
                   f"SELECT NULL::text AS _change,{fields} FROM stage.{relation} WITH NO DATA")
        kinds = ["text", *(pg_type(c) for c in table.columns)]
        with pg.cursor().copy(f"COPY pg_temp.{data} (_change,{fields}) FROM STDIN") as stream:
            scan(delta.execute(f"SELECT _change,{fields} FROM {relation}"), kinds, stream.write_row, check)
        pg.execute(f"ALTER TABLE pg_temp.{data} ADD PRIMARY KEY ({keys})")
        pg.execute(f"ANALYZE pg_temp.{data}")
        match = " AND ".join(f"d.{ident(c.name)}=s.{ident(c.name)}" for c in table.primary_key)
        pg.execute(f"CREATE TEMP VIEW {relation} AS SELECT {fields} FROM stage.{relation} s "
                   f"WHERE NOT EXISTS(SELECT FROM pg_temp.{data} d WHERE {match}) "
                   f"UNION ALL SELECT {fields} FROM pg_temp.{data} WHERE _change<>'delete'")
    return receipts


def _write_final_rows(pg, tables, receipts, check):
    import sqlalchemy as sa
    from omi_postgres_publish import _bar_clock_join, _sequence, projection
    parents = {n: set() for n in tables}
    for child, parent in pg.execute("""SELECT a.relname,b.relname FROM pg_constraint c
            JOIN pg_class a ON a.oid=c.conrelid JOIN pg_class b ON b.oid=c.confrelid
            WHERE c.connamespace='omi'::regnamespace AND c.contype='f' AND a.oid<>b.oid"""):
        parents[child].add(parent)
    order = list(TopologicalSorter(parents).static_order())
    changes = [name for name in order if any(receipts[name][:3])]
    for name in changes:
        pg.execute(f"ALTER TABLE omi.{ident(name)} DISABLE TRIGGER USER")
    for name in reversed(changes):
        check()
        table = tables[name]
        tests = []
        for c in table.primary_key:
            field = ident(c.name)
            raw = "d." + field
            if isinstance(c.type, sa.DateTime):
                raise ValueError(f"Unclassified temporal primary key: {name}")
            if isinstance(c.type, sa.Date):
                raw += "::date"
            tests.append(f"t.{field}={raw}")
        deleted = pg.execute(f"DELETE FROM omi.{ident(name)} t USING pg_temp.{ident('d_'+name)} d "
                             f"WHERE d._change='delete' AND {' AND '.join(tests)}").rowcount
        if deleted != receipts[name][2]:
            raise ValueError(f"Final delete count mismatch: {name}")
    for name in changes:
        check()
        print(json.dumps(dict(phase="apply_delta", table=name)), flush=True)
        table = tables[name]
        dest = "omi." + ident(name)
        data = "pg_temp." + ident("d_" + name) + " s"
        if name == "market_intraday_bar_lineage":
            data += _bar_clock_join("pg_temp")
        fields = ",".join(ident(c.name) for c in table.columns)
        projected = f"SELECT {projection(table, unresolved=[], source_schema='pg_temp')} FROM {data} WHERE s._change="
        if receipts[name][1]:
            assignments = ",".join(f"{ident(c.name)}=p.{ident(c.name)}" for c in table.columns if not c.primary_key)
            match = " AND ".join(f"t.{ident(c.name)}=p.{ident(c.name)}" for c in table.primary_key)
            updated = pg.execute(f"UPDATE {dest} t SET {assignments} FROM ({projected}'update') p WHERE {match}").rowcount
            if updated != receipts[name][1]:
                raise ValueError(f"Final update count mismatch: {name}")
        if receipts[name][0]:
            inserted = pg.execute(f"INSERT INTO {dest} ({fields}) {projected}'insert'").rowcount
            if inserted != receipts[name][0]:
                raise ValueError(f"Final insert count mismatch: {name}")
        pg.execute(f"ALTER TABLE {dest} ENABLE TRIGGER USER")
    for name, table in tables.items():
        if table.autoincrement_column is not None:
            pg.execute(f"ALTER SEQUENCE {_sequence(pg, 'omi', table)} RESTART WITH {int(receipts[name][-1])}")


def apply_delta(pg, tables, identity, baseline, final, final_hash, delta_path, check):
    """Apply only final changes on the private target. Reconcile every row before commit."""
    from omi_postgres_import import LOCK, parts, source_connection
    from omi_postgres_publish import _has_mismatch, _projected_range, _sequence, projection, require_private_guards
    from postgres.catalog import head_revision
    with closing(source_connection(final)) as source, closing(source_connection(delta_path)) as delta, pg.transaction():
        source.execute("ATTACH DATABASE ? AS baseline", (baseline.as_uri() + "?mode=ro&immutable=1",))
        source.execute("BEGIN")
        if not pg.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK,)).fetchone()[0]:
            raise RuntimeError("Another migration owns this target")
        pg.execute("LOCK TABLE omi_release.main_publication IN SHARE MODE")
        if (pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]
                or pg.execute("SELECT version_num FROM omi.omi_pg_revision").fetchall() != [(head_revision(),)]
                or pg.execute("SELECT EXISTS(SELECT FROM omi_release.main_publication)").fetchone()[0]
                or {r[0] for r in pg.execute("SELECT relation FROM stage._typed_complete")} != set(tables)
                or delta.execute("SELECT baseline,final FROM _origin").fetchall() != [(identity[1], final_hash)]):
            raise ValueError("Complete private historical data and matching final delta required")
        pg.execute("LOCK TABLE " + ",".join("omi."+ident(n) for n in sorted(tables)) + " IN EXCLUSIVE MODE")
        pg.execute("""CREATE TABLE IF NOT EXISTS stage._applied_delta
            (singleton boolean PRIMARY KEY CHECK(singleton),baseline text NOT NULL,final text NOT NULL)""")
        installed = pg.execute("SELECT baseline,final FROM stage._applied_delta").fetchall()
        if installed and installed != [(identity[1], final_hash)]:
            raise ValueError("A different final backup is already installed")
        require_private_guards(pg)
        receipts = _final_views(pg, source, delta, tables, check)
        if "taiwan_quote_contract_snapshot" in tables:
            from omi_postgres_publish import capture_evidence
            capture_evidence(pg, "pg_temp", record=not installed)
        if not installed:
            _write_final_rows(pg, tables, receipts, check)
        total = 0
        for name, table in tables.items():
            check()
            count = source.execute(f"SELECT count(*) FROM main.{ident(name)}").fetchone()[0]
            if count != pg.execute(f"SELECT count(*) FROM omi.{ident(name)}").fetchone()[0]:
                raise ValueError(f"Final count mismatch: {name}")
            print(json.dumps(dict(phase="verify_final", table=name, rows=count)), flush=True)
            columns = projection(table, unresolved=[], source_schema="pg_temp")
            for part, _ in parts(source, table):
                check()
                projected = _projected_range(table, columns, part, source_schema="pg_temp")
                if _has_mismatch(pg, table, projected):
                    raise ValueError(f"Final content mismatch: {name}, part {part}")
            if table.autoincrement_column is not None:
                if pg.execute("SELECT last_value,is_called FROM "+_sequence(pg,"omi",table)).fetchone() != (receipts[name][-1],False):
                    raise ValueError(f"Final identity mismatch: {name}")
            total += count
        if not installed:
            pg.execute("INSERT INTO stage._applied_delta VALUES(true,%s,%s)", (identity[1], final_hash))
        # Temp views depend on the change tables. Remove views before ON COMMIT DROP.
        for name in tables:
            pg.execute(f"DROP VIEW pg_temp.{ident(name)}")
    return dict(tables=len(tables), rows=total, baseline=identity[1], final=final_hash,
                changes={kind:sum(v[i] for v in receipts.values()) for i,kind in enumerate(("insert","update","delete"))},
                reused=bool(installed), scope="private_final_backup", production=False)


def rehearse(root, tables, snapshot, receipt):
    source = Path(receipt["source"]).resolve(strict=True)
    if source.samefile(snapshot):
        raise ValueError("Distinct baseline and active source required")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS baseline", (snapshot.as_uri() + "?mode=ro&immutable=1",))
        db.execute("PRAGMA query_only=ON")
        validate_catalog(db, tables)
        if db.execute("""
            SELECT EXISTS(SELECT type,name,tbl_name,sql FROM main.sqlite_schema EXCEPT
                          SELECT type,name,tbl_name,sql FROM baseline.sqlite_schema)
                OR EXISTS(SELECT type,name,tbl_name,sql FROM baseline.sqlite_schema EXCEPT
                          SELECT type,name,tbl_name,sql FROM main.sqlite_schema)
        """).fetchone()[0]:
            raise ValueError("Source DDL changed since baseline")
        path = root / f"delta-rehearsal-{uuid4().hex}.jsonl"
        with path.open("x", encoding="utf-8") as out:
            def emit(**data):
                print(json.dumps(data), file=out, flush=True)
            emit(contract="omi.pg.delta-rehearsal.v1", snapshot=receipt["sha256"],
                 source_frozen=False, final_sync=False)
            # Release the WAL reader between ranges while SQLite is serving.
            # This mode can measure work but cannot certify a cutover.
            totals = Counter()
            for name, table in sorted(tables.items()):
                start = monotonic()
                counts = Counter()
                for bounds in windows(db, table):
                    if (root / "cancel").exists():
                        raise InterruptedError("Operator cancellation")
                    db.execute("BEGIN")
                    try:
                        counts.update(change[0] for change in changed_keys(db, table, bounds))
                    finally:
                        db.rollback()
                identity = next_identity(db, table) if table.autoincrement_column is not None else None
                emit(table=name, counts=dict(counts), next_identity=identity, seconds=round(monotonic()-start, 3))
                totals.update(counts)
            emit(complete=True, tables=len(tables), counts=dict(totals))
        print(json.dumps(dict(receipt=path.name, tables=len(tables), counts=dict(totals), final_sync=False)))
