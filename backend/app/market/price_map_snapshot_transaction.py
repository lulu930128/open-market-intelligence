"""Explicit claim/publication boundary. The caller owns commit/rollback."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
import json
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, defer

from app.db.models import TaiwanPriceMapSnapshot, TaiwanTechnicalInputRevision
from app.market.stock_price_map_schemas import METHODOLOGY_VERSION, PRICE_MAP_VERSION
from app.market.technical_parameters import TechnicalAnalysisParameters
from app.market.price_map_snapshot_repository import (read_input_revisions, snapshot_matches,
    price_map_target_state_changed, read_price_map_publication_targets, superseded_regular_map_tokens)
from app.market.trading_calendar import TAIWAN_TZ


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@contextmanager
def recovered_publication_write(db, *, previous_busy):
    """The first write used the configured wait. Never charge it again for recovery."""
    if not previous_busy or db.get_bind().dialect.name != "sqlite":
        yield
        return
    connection = db.connection()
    previous = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    connection.exec_driver_sql("PRAGMA busy_timeout=0")
    try:
        yield
    finally:
        if not connection.invalidated:
            connection.exec_driver_sql(f"PRAGMA busy_timeout={int(previous)}")


def snapshot_claim_skip_reason(row: TaiwanPriceMapSnapshot | None, *, input_revision: int,
        parameter_revision: str, corporate_revision: str, basis_date: date, now: datetime,
        target_state_changed: bool = False) -> str | None:
    same = row is not None and snapshot_matches(row, input_revision=input_revision,
        parameter_revision=parameter_revision, corporate_revision=corporate_revision, basis_date=basis_date)
    if same and row.status in {"ready", "empty", "partial"} and not target_state_changed:
        return "current_published"
    if row is not None and row.status == "building" and _aware(row.claimed_at) + timedelta(minutes=5) > now:
        return "active_lease"
    if same and row.retry_after is not None and _aware(row.retry_after) > now:
        return "retry_not_due"
    return None


def claim_price_map_snapshot(db: Session, *, stock_id: str, timeframe: str, parameters: TechnicalAnalysisParameters,
        corporate_revision: str, basis_date: date, now: datetime, abandoned_token: str | None = None) -> str | None:
    if now.tzinfo is None:
        raise ValueError("Snapshot claim requires an aware timestamp")
    now = now.astimezone(timezone.utc)
    revision = read_input_revisions(db, [stock_id]).get(stock_id, 0)
    row = db.get(TaiwanPriceMapSnapshot, (stock_id, timeframe), options=[defer(TaiwanPriceMapSnapshot.payload_json)])
    same = row is not None and snapshot_matches(row, input_revision=revision, parameter_revision=parameters.revision, corporate_revision=corporate_revision, basis_date=basis_date)
    skip = snapshot_claim_skip_reason(row, input_revision=revision, parameter_revision=parameters.revision,
            corporate_revision=corporate_revision, basis_date=basis_date, now=now)
    if skip == "active_lease" and row.claim_token == abandoned_token:
        skip = None  # The issuing worker already confirmed its busy rollback and exited.
    if skip == "current_published" and price_map_target_state_changed(
            now.astimezone(TAIWAN_TZ).date(), row.published_at, now):
        dates = read_price_map_publication_targets(db, timeframe=timeframe, stock_ids=[stock_id])
        if row.claim_token not in dates or price_map_target_state_changed(dates[row.claim_token], row.published_at, now):
            skip = None
    if (skip == "current_published" and timeframe == "daily"
            and row.claim_token in superseded_regular_map_tokens(
                db, stock_ids=[stock_id], basis_date=basis_date, cutoff=now)):
        skip = None
    if skip:
        return None
    token = uuid4().hex
    values = dict(
        claim_token=token, input_revision=revision, parameter_revision=parameters.revision,
        corporate_revision=corporate_revision, methodology_version=METHODOLOGY_VERSION,
        status="building", basis_date=basis_date, claimed_at=now,
        published_at=None, retry_after=None, error_code=None, payload_json=None,
        attempts=(row.attempts + 1 if same else 1),
    )
    if row is None:
        db.add(TaiwanPriceMapSnapshot(stock_id=stock_id, timeframe=timeframe, **values))
        db.flush()  # Concurrent first claims are resolved by the composite primary key.
    else:
        changed = db.execute(update(TaiwanPriceMapSnapshot).where(
            TaiwanPriceMapSnapshot.stock_id == stock_id, TaiwanPriceMapSnapshot.timeframe == timeframe,
            TaiwanPriceMapSnapshot.claim_token == row.claim_token, TaiwanPriceMapSnapshot.status == row.status,
            TaiwanPriceMapSnapshot.input_revision == row.input_revision,
            TaiwanPriceMapSnapshot.corporate_revision == row.corporate_revision,
        ).values(**values), execution_options={"synchronize_session": False})
        if changed.rowcount != 1:
            return None
    return token


def _current_revision(stock_id):
    return func.coalesce(select(TaiwanTechnicalInputRevision.generation).where(
        TaiwanTechnicalInputRevision.stock_id == stock_id).scalar_subquery(), 0)


def _lock_postgres_revision(db, stock_id):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(TaiwanTechnicalInputRevision).where(
            TaiwanTechnicalInputRevision.stock_id == stock_id).with_for_update())


def refresh_snapshot_revision_hints(db, *, row, input_revision, corporate_revision):
    """Only a verified equivalent payload may retain its publication and token."""
    table = TaiwanPriceMapSnapshot
    _lock_postgres_revision(db, row.stock_id)
    changed = db.execute(update(table).where(table.stock_id == row.stock_id, table.timeframe == row.timeframe,
        table.status == row.status, table.claim_token == row.claim_token,
        table.input_revision == row.input_revision, table.corporate_revision == row.corporate_revision,
        _current_revision(row.stock_id) == input_revision,
    ).values(input_revision=input_revision, corporate_revision=corporate_revision),
        execution_options={"synchronize_session": False})
    return changed.rowcount == 1


def publish_price_map_snapshot(db: Session, *, stock_id: str, timeframe: str, token: str, payload: dict, parameters: TechnicalAnalysisParameters, corporate_revision: str, now: datetime, verified_input_revision: int | None = None) -> bool:
    if now.tzinfo is None:
        raise ValueError("Snapshot publication requires an aware timestamp")
    now = now.astimezone(timezone.utc)
    row = db.get(TaiwanPriceMapSnapshot, (stock_id, timeframe), populate_existing=True,
                 options=[defer(TaiwanPriceMapSnapshot.payload_json)])
    if row is None or row.claim_token != token or row.status != "building":
        return False
    if row.parameter_revision != parameters.revision or (
            verified_input_revision is None and row.corporate_revision != corporate_revision):
        return False
    reference_value = (payload.get("reference") or {}).get("trade_date")
    reference_date = date.fromisoformat(str(reference_value)[:10]) if reference_value is not None else None
    if (payload.get("stock_id") != stock_id
            or payload.get("structure_timeframe") != timeframe
            or payload.get("version") != PRICE_MAP_VERSION
            or (reference_date is not None and reference_date > row.basis_date)
            or (payload.get("parameter_contract") or {}).get("parameter_revision") != row.parameter_revision
            or (payload.get("methodology") or {}).get("version") != METHODOLOGY_VERSION):
        raise ValueError("SNAPSHOT_PAYLOAD_IDENTITY_MISMATCH")
    # Lock the revision on PostgreSQL so a concurrent trigger cannot change it between
    # the comparison and commit. SQLite serializes the conditional publication write.
    _lock_postgres_revision(db, stock_id)
    status = "ready" if payload.get("structure_input_usable", payload.get("decision_usable")) is True else "partial"
    if reference_date != row.basis_date:
        status = "partial"
    if status == "ready" and not any(zone.get("scanner_eligible") is True for zone in payload.get("zones", [])):
        status = "empty"
    admitted_revision = row.input_revision if verified_input_revision is None else verified_input_revision
    changed = db.execute(update(TaiwanPriceMapSnapshot).where(
        TaiwanPriceMapSnapshot.stock_id == stock_id, TaiwanPriceMapSnapshot.timeframe == timeframe,
        TaiwanPriceMapSnapshot.claim_token == token, TaiwanPriceMapSnapshot.status == "building",
        _current_revision(stock_id) == admitted_revision,
    ).values(status=status, input_revision=admitted_revision, corporate_revision=corporate_revision,
             payload_json=json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
             published_at=now, error_code=None), execution_options={"synchronize_session": False})
    return changed.rowcount == 1


def fail_price_map_snapshot(db: Session, *, stock_id: str, timeframe: str, token: str, now: datetime, error_code: str) -> None:
    if now.tzinfo is None:
        raise ValueError("Snapshot retry requires an aware timestamp")
    now = now.astimezone(timezone.utc)
    row = db.get(TaiwanPriceMapSnapshot, (stock_id, timeframe), populate_existing=True,
                 options=[defer(TaiwanPriceMapSnapshot.payload_json)])
    if row is None or row.claim_token != token:
        return
    db.execute(update(TaiwanPriceMapSnapshot).where(
        TaiwanPriceMapSnapshot.stock_id == stock_id, TaiwanPriceMapSnapshot.timeframe == timeframe,
        TaiwanPriceMapSnapshot.claim_token == token, TaiwanPriceMapSnapshot.status == "building",
    ).values(status="failed", error_code=error_code[:120], payload_json=None,
             retry_after=(now if error_code in {"SQLITE_PUBLICATION_BUSY", "INPUT_REVISION_SUPERSEDED"}
                          else now + timedelta(seconds=min(3600, 30 * 2 ** min(row.attempts, 7))))),
        execution_options={"synchronize_session": False})
