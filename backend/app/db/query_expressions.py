"""SQLAlchemy expressions for shared SQLite/PostgreSQL query semantics."""
from decimal import Decimal

from sqlalchemy import BigInteger, Float, String, case, cast, func, literal_column
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


class json_integer(FunctionElement):
    type = BigInteger()
    inherit_cache = True


def parsed_json_document(db, raw):
    """A malformed diagnostic document supplies no typed fields. Never stamp it valid."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB
        return case((func.pg_input_is_valid(raw, "jsonb"), cast(raw, JSONB)))
    return case((func.json_valid(raw) == 1, raw))


def json_count_field(db, document, field):
    """Nullable, nonnegative integer for counters, excluding JSON bools and strings."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import Numeric, and_
        value = document[field]
        return case((and_(func.jsonb_typeof(value) == "number", value.astext.regexp_match(r"^[0-9]+$")),
                     cast(value.astext, Numeric)))
    key = "$." + field
    value = func.json_extract(document, key)
    return case(((func.json_type(document, key) == "integer") & (value >= 0)
                 & (func.typeof(value) == "integer"), value))


def json_boolean(document, path):
    """JSON booleans only. Missing, null and the string 'false' stay unknown."""
    return case({"true": True, "false": False}, value=func.json_type(document, path))


def json_number(document, path):
    """Sort numeric JSON fields by value, without coercing text or null to zero."""
    return case((func.json_type(document, path).in_(("integer", "real")),
                 cast(func.json_extract(document, path), Float)))


def row_revision_columns(db, model, *portable_fields):
    """Short-lived equality check across two snapshots, never an ordered watermark.

    PostgreSQL's tuple version changes on UPDATE even for the same timestamp.
    Compare the complete key set as well, to detect inserts and deletes.
    SQLite fixtures use the logical fields directly.
    """
    if db.get_bind().dialect.name == "postgresql":
        return model.id, literal_column(f"{model.__tablename__}.xmin::text")
    return model.id, *portable_fields


def count_value(value: int | Decimal) -> int:
    """PG sum(bigint) is numeric. Keep exact, nonnegative counts JSON-safe."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, Decimal) and value.is_finite() and value >= 0 and value == value.to_integral_value():
        return int(value)
    raise ValueError("INVALID_AGGREGATE_COUNT")


class time_text(FunctionElement):
    type = String()
    inherit_cache = True


class utf8_length(FunctionElement):
    type = BigInteger()
    inherit_cache = True


class nonnegative(FunctionElement):
    type = BigInteger()
    inherit_cache = True


@compiles(json_integer, "sqlite")
def _sqlite_integer(element, compiler, **kwargs):
    return "json_extract(" + compiler.process(element.clauses, **kwargs) + ")"


@compiles(json_integer, "postgresql")
def _postgres_integer(element, compiler, **kwargs):
    return "omi_json_integer(" + compiler.process(element.clauses, **kwargs) + ")"


@compiles(time_text, "sqlite")
def _sqlite_time(element, compiler, **kwargs):
    return "time(" + compiler.process(element.clauses, **kwargs) + ")"


@compiles(time_text, "postgresql")
def _postgres_time(element, compiler, **kwargs):
    return "to_char(" + compiler.process(element.clauses, **kwargs) + ", 'HH24:MI:SS')"


@compiles(utf8_length, "sqlite")
def _sqlite_bytes(element, compiler, **kwargs):
    return "length(CAST(" + compiler.process(element.clauses, **kwargs) + " AS BLOB))"


@compiles(utf8_length, "postgresql")
def _postgres_bytes(element, compiler, **kwargs):
    return "octet_length(" + compiler.process(element.clauses, **kwargs) + ")"


@compiles(nonnegative, "sqlite")
def _sqlite_nonnegative(element, compiler, **kwargs):
    return "max(0, " + compiler.process(element.clauses, **kwargs) + ")"


@compiles(nonnegative, "postgresql")
def _postgres_nonnegative(element, compiler, **kwargs):
    return "greatest(0, " + compiler.process(element.clauses, **kwargs) + ")"
