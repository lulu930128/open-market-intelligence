"""Read-only compatibility checks on a completed import. Never grant runtime access."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


def _clock_evidence(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _clock_evidence(item)
    elif isinstance(value, list):
        for item in value:
            yield from _clock_evidence(item)
    elif isinstance(value, str) and len(value) >= 19 and value[:4].isdigit():
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return
        if moment.tzinfo is not None:
            yield moment.astimezone(timezone.utc)


def cutover_audit(pg, root, identity, snapshot):
    """Measure real source precision and witness ambiguous TW clock values. No business writes."""
    if pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]:
        raise ValueError("Stage origin mismatch")
    counts = Counter()
    unresolved = sha256()
    unresolved_rows = []
    field_counts = Counter()
    zones = {"UTC": timezone.utc, "Asia/Taipei": ZoneInfo("Asia/Taipei")}
    for row in pg.execute("""SELECT id,captured_at,payload_json,trade_date,capture_status,
            scheduled_at,capture_slot,created_at,updated_at,quote_time
            FROM stage.taiwan_quote_contract_snapshot ORDER BY id"""):
        pk, stored, payload, trade_day, capture_status, scheduled, slot, created, updated, quote = row
        content = json.loads(payload) if payload else {}
        evidence = set(_clock_evidence(content))
        wall = datetime.fromisoformat(stored)
        scheduled_wall = datetime.fromisoformat(scheduled)
        field_counts["scheduled_slot_matches"] += scheduled_wall == datetime.fromisoformat(f"{trade_day}T{slot}")
        field_counts["capture_created_updated_equal"] += stored == created == updated
        if quote is not None:
            field_counts["quote_present"] += 1
            own_quote = set(_clock_evidence(content.get("quote_time")))
            quote_wall = datetime.fromisoformat(quote)
            field_counts["quote_taipei_matches_payload_quote"] += quote_wall.replace(tzinfo=zones["Asia/Taipei"]) in own_quote
        candidates = [zone for zone, tz in zones.items() if wall.replace(tzinfo=tz) in evidence]
        classification = candidates[0] if len(candidates) == 1 else "unresolved"
        counts[classification] += 1
        if classification == "unresolved":
            unresolved.update(f"{pk}\n".encode())
            unresolved_rows.append(dict(id=pk, trade_date=trade_day, capture_status=capture_status,
                                        witness="ambiguous" if candidates else "missing"))
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        declared = dict(source.execute("""SELECT name,type FROM pragma_table_xinfo('taiwan_etf_inav_snapshot')"""))
    if declared["premium_discount_pct"].replace(" ", "").upper() != "NUMERIC(14,6)":
        raise ValueError("Recheck rollback column type")
    pairs = pg.execute("""SELECT DISTINCT market_price,estimated_nav FROM stage.taiwan_etf_inav_snapshot
                          WHERE market_price IS NOT NULL AND estimated_nav>0""").fetchall()
    exact_pg = exact_sqlite = 0
    with pg.transaction(), closing(sqlite3.connect(":memory:")) as restore:
        pg.execute("""CREATE TEMP TABLE omi_check_premium ON COMMIT DROP AS
            SELECT premium_discount_pct FROM omi.taiwan_etf_inav_snapshot WITH NO DATA""")
        restore.execute("CREATE TABLE sample(value NUMERIC(14,6))")
        for price, nav in pairs:
            premium = ((price - nav) / nav) * Decimal("100")
            value = pg.execute("""INSERT INTO pg_temp.omi_check_premium VALUES (%s)
                                  RETURNING premium_discount_pct""", (premium,)).fetchone()[0]
            exact_pg += value == premium
            stored = restore.execute("INSERT INTO sample VALUES (?) RETURNING value", (str(value),)).fetchone()[0]
            exact_sqlite += Decimal(str(stored)) == value
    server = pg.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0]
    receipt = dict(contract="omi.pg.cutover-audit.v1", system_identifier=str(server), snapshot=identity[1],
                   capture_clocks=dict(counts), quote_contract_fields=dict(field_counts),
                   unresolved_key_sha256=unresolved.hexdigest(),
                   unresolved_rows=unresolved_rows, price_pairs=len(pairs),
                   exact_postgres=exact_pg, exact_legacy_sqlite=exact_sqlite, runtime_authorized=False)
    output = root / f"cutover-audit-{uuid4().hex}.json"
    with output.open("x", encoding="utf-8") as out:
        json.dump(receipt, out, indent=2)
    print(json.dumps(dict(receipt=output.name, **{k:v for k,v in receipt.items() if k != "unresolved_rows"})))


def status(pg, tables, identity):
    """Metadata only. Does not open the SQLite database or re-hash the snapshot."""
    with pg.transaction():
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]:
            raise ValueError("Stage origin mismatch")
        complete = dict(pg.execute("SELECT relation,rows FROM stage._verified").fetchall())
        if not set(complete) <= set(tables):
            raise ValueError("Unknown completed table")
        ranges, rows = pg.execute("SELECT count(*),coalesce(sum(rows),0) FROM stage._range").fetchone()
        typed = None
        if pg.execute("SELECT to_regclass('stage._typed_complete') IS NOT NULL").fetchone()[0]:
            n, n_rows = pg.execute("SELECT count(*),coalesce(sum(rows),0) FROM stage._typed_complete").fetchone()
            n_parts, verified = pg.execute("""SELECT count(*),coalesce(sum(r.rows),0)
                FROM stage._typed_range t JOIN stage._range r USING(relation,part,digest)""").fetchone()
            typed = dict(completed_tables=n, completed_table_rows=int(n_rows),
                         verified_ranges=n_parts, verified_range_rows=int(verified))
        publication_count = None
        final_snapshot = None
        if pg.execute("SELECT to_regclass('stage._applied_delta') IS NOT NULL").fetchone()[0]:
            row = pg.execute("SELECT final FROM stage._applied_delta WHERE singleton").fetchone()
            if row:
                final_snapshot = row[0]
        if pg.execute("SELECT to_regclass('omi_release.main_publication') IS NOT NULL").fetchone()[0]:
            publication_count = pg.execute("SELECT count(*) FROM omi_release.main_publication").fetchone()[0]
        return dict(contract="omi.pg.stage-status.v1", snapshot=identity[1],
                    catalog=pg.execute("SELECT version_num FROM omi.omi_pg_revision").fetchone()[0],
                    expected_tables=len(tables), verified_tables=len(complete),
                    verified_rows=sum(complete.values()), committed_ranges=ranges,
                    committed_rows=int(rows), typed_snapshot=typed, applied_final_snapshot=final_snapshot,
                    publication_count=publication_count,
                    runtime_authorized=False, scope="receipts_only")


def predicates(table, quote, *, nullable=None):
    """Count values that would fail or silently change on a typed INSERT."""
    dialect = postgresql.dialect()
    for column in table.columns:
        name = column.name
        ref = quote(name)
        kind = column.type.dialect_impl(dialect)
        allows_null = column.nullable if nullable is None else nullable[name]
        if not allows_null and not column.primary_key:
            yield name + ".missing", f"{ref} IS NULL"
        if isinstance(kind, sa.String) and kind.length:
            yield name + ".too_long", f"length({ref}) > {int(kind.length)}"
        elif isinstance(kind, sa.Integer) and not isinstance(kind, sa.BigInteger):
            n = 15 if isinstance(kind, sa.SmallInteger) else 31
            yield name + ".overflow", f"{ref} NOT BETWEEN {-2**n} AND {2**n - 1}"
        elif isinstance(kind, sa.Numeric) and not isinstance(kind, sa.Float):
            if kind.scale is not None:
                yield name + ".rounding", f"round({ref},{int(kind.scale)}) <> {ref}"
                if kind.precision:
                    yield name + ".overflow", f"abs({ref}) >= 1e{int(kind.precision-kind.scale)}"
        elif isinstance(kind, (sa.DateTime, sa.Date, sa.Time)):
            if isinstance(kind, sa.DateTime):
                # Standalone conversion to timestamptz is unsafe for local market clocks.
                target, pattern = "timestamp", "[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?"
                if kind.timezone:
                    # Explicit UTC offsets carry more information than SQLite's
                    # common naive form. Only a zoned destination may accept them.
                    target = "timestamptz"
                    pattern += "(Z|[+-][0-9]{2}:[0-9]{2})?"
            elif isinstance(kind, sa.Time):
                target, pattern = "time", "[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?"
            else:
                target, pattern = "date", "[0-9]{4}-[0-9]{2}-[0-9]{2}"
            yield name + ".invalid_timestamp_or_offset", (
                f"NOT pg_input_is_valid({ref},'{target}') OR {ref} !~ '^{pattern}$'"
            )


def inspect_table(pg, table, quote, *, nullable=None):
    rules = dict(predicates(table, quote, nullable=nullable))
    aggregates = ["count(*)"] + [f"count(*) FILTER (WHERE {rule})" for rule in rules.values()]
    values = pg.execute(f"SELECT {','.join(aggregates)} FROM stage.{quote(table.name)}").fetchone()
    return values[0], {k: v for k, v in zip(rules, values[1:], strict=True) if v}


def foreign_key_issues(pg, tables, quote, check):
    # Use the actual target catalog, including historical migration constraints.
    keys = pg.execute("""
        SELECT c.conname, child.relname, parent.relname, c.confmatchtype,
               array_agg(a.attname ORDER BY k.ord), array_agg(b.attname ORDER BY k.ord)
        FROM pg_constraint c
        JOIN pg_class child ON child.oid=c.conrelid
        JOIN pg_class parent ON parent.oid=c.confrelid
        CROSS JOIN LATERAL unnest(c.conkey, c.confkey) WITH ORDINALITY k(aid,bid,ord)
        JOIN pg_attribute a ON a.attrelid=child.oid AND a.attnum=k.aid
        JOIN pg_attribute b ON b.attrelid=parent.oid AND b.attnum=k.bid
        WHERE c.connamespace='omi'::regnamespace AND c.contype='f'
        GROUP BY c.oid,c.conname,child.relname,parent.relname,c.confmatchtype
        ORDER BY child.relname,c.conname
    """).fetchall()
    if not keys:
        raise ValueError("No foreign key contract installed")
    failures = {}
    for name, child, parent, match, local, remote in keys:
        check()
        if child not in tables or parent not in tables or match != "s" or not local:
            raise ValueError("Unrecognized foreign key contract")
        join = " AND ".join(f"p.{quote(b)}=c.{quote(a)}" for a, b in zip(local, remote, strict=True))
        present = " AND ".join(f"c.{quote(a)} IS NOT NULL" for a in local)
        missing = pg.execute(
            f"SELECT count(*) FROM stage.{quote(child)} c WHERE {present} "
            f"AND NOT EXISTS (SELECT 1 FROM stage.{quote(parent)} p WHERE {join})"
        ).fetchone()[0]
        if missing:
            failures[f"{child}.{name}"] = missing
    return len(keys), failures


def audit(pg, tables, identity, quote, check):
    """Do not print row contents. This checks types, not temporal business meaning."""
    with pg.transaction():
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]:
            raise ValueError("Unexpected import identity")
        metadata = pg.execute("SELECT relation,rows,digest FROM stage._verified").fetchall()
        if set(tables) != {row[0] for row in metadata}:
            raise ValueError("Stage verification incomplete")
        blocked = 0
        total = 0
        for name, expected, digest in sorted(metadata):
            check()
            parts = pg.execute("SELECT part,rows,digest FROM stage._range WHERE relation=%s ORDER BY part",
                               (name,)).fetchall()
            proof = sha256()
            for part, count, fingerprint in parts:
                proof.update(f"{part}:{count}:{fingerprint}\n".encode())
            if proof.hexdigest() != digest or sum(p[1] for p in parts) != expected:
                raise ValueError(f"Receipt mismatch for {name}")
            nullable = dict(pg.execute("""
                SELECT attname, NOT attnotnull FROM pg_attribute
                WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped
            """, ("omi." + quote(name),)).fetchall())
            count, issues = inspect_table(pg, tables[name], quote, nullable=nullable)
            if count != expected:
                raise ValueError(f"Count mismatch for {name}")
            total += count
            blocked += bool(issues)
            print(json.dumps(dict(table=name, rows=count, issues=issues)), flush=True)
        nkeys, missing = foreign_key_issues(pg, tables, quote, check)
        print(json.dumps(dict(tables=len(metadata), rows=total, incompatible_tables=blocked,
                              foreign_keys=nkeys, missing_references=missing,
                              snapshot=identity[1], runtime_authorized=False)), flush=True)
        if blocked or missing:
            raise ValueError("Typed conversion blocked")
