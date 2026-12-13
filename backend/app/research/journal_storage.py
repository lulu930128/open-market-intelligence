"""Physical representation of a TW screen revision; Journal owns the logical hash."""
import base64
from contextlib import contextmanager
import json
import zlib

FORMAT = "research.proposal.zlib.v1"
MIN_BYTES = 4096


def transaction_bytes():
    from app.config import settings
    return settings.tw_screen_transaction_mib * 1024 * 1024


def pack(payload, market, symbol, *, level=1):
    raw = payload.encode("utf-8")
    if len(raw) < MIN_BYTES:
        return payload
    encoded = json.dumps({"_storage": FORMAT, "market": market, "symbol": symbol,
        "size": len(raw), "data": base64.b64encode(zlib.compress(raw, level)).decode("ascii")},
        separators=(",", ":"), ensure_ascii=False)
    return encoded if len(encoded.encode("utf-8")) < len(raw) else payload


def unpack(envelope):
    expected = envelope["size"]
    compressed = base64.b64decode(envelope["data"], validate=True)
    decoder = zlib.decompressobj()
    raw = decoder.decompress(compressed, expected + 1)
    if len(raw) != expected or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid compressed Journal payload")
    value = json.loads(raw)
    if (value.get("market", "TW"), value["symbol"]) != (envelope["market"], envelope["symbol"]):
        raise ValueError("Compressed Journal index identity mismatch")
    return value


@contextmanager
def permit(db, operation, identity):
    """One revision, one physical mutation. A normal connection cannot mint a permit."""
    conn = db.connection()
    if conn.dialect.name == "postgresql":
        from sqlalchemy import delete, insert
        from .retention_schema import permit as permits
        conn.execute(insert(permits).values(operation=operation, revision_id=identity))
        yield
        conn.execute(delete(permits).where(permits.c.operation == operation, permits.c.revision_id == identity))
        return
    driver = conn.connection.driver_connection
    driver.create_function("omi_journal_authorize", 2, lambda op, rid: int((op, rid) == (operation, identity)))
    try:
        conn.exec_driver_sql("INSERT INTO research_journal_permit VALUES (?, ?)", (operation, identity))
        try:
            yield
        finally:
            conn.exec_driver_sql("DELETE FROM research_journal_permit WHERE operation=? AND revision_id=?",
                                 (operation, identity))
    finally:
        driver.create_function("omi_journal_authorize", 2, None)
