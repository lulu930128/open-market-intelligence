"""Serialize portfolio changes and retain their inputs and exact outcomes in one transaction."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.models import PortfolioReceipt
from app.db.postgres_coordination import reserve_portfolio


class PortfolioError(ValueError):
    pass


class RevisionConflict(PortfolioError):
    def __init__(self, revision: int, reason: str = "持倉已更新，請重新讀取後再修改"):
        super().__init__(reason)
        self.revision = revision


def utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    return utc(value).isoformat() if value is not None else None


def encode(value: Any) -> str:
    def serialize(item):
        if isinstance(item, datetime):
            return iso(item)
        if isinstance(item, Decimal):
            return str(item)
        return item.isoformat()

    return json.dumps(value, default=serialize, ensure_ascii=False, sort_keys=True, allow_nan=False)


def scope_revision(db: Session, market=None, account_ref=None, *, before=None) -> int:
    query = select(func.max(PortfolioReceipt.revision))
    if market:
        query = query.where(PortfolioReceipt.market == market)
    if account_ref:
        query = query.where(PortfolioReceipt.account_ref == account_ref)
    if before is not None:
        query = query.where(PortfolioReceipt.revision < before)
    return db.scalar(query) or 0


def write_once(
    db: Session, *, operation_id: str, kind: str, market: str, account_ref: str,
    payload: dict, apply: Callable[[PortfolioReceipt], dict],
) -> dict:
    evidence = encode(payload)
    try:
        connection = db.connection()
        if connection.dialect.name == "postgresql":
            reserve_portfolio(connection)
            insert = postgres_insert
        elif connection.dialect.name == "sqlite":
            insert = sqlite_insert
        else:
            raise PortfolioError("Unsupported portfolio database")
        db.execute(insert(PortfolioReceipt).values(
            operation_id=operation_id, kind=kind, market=market, account_ref=account_ref,
            evidence_json=evidence, result_json="",
        ).on_conflict_do_nothing(index_elements=["operation_id"]))
        receipt = db.scalars(select(PortfolioReceipt).where(
            PortfolioReceipt.operation_id == operation_id
        ).execution_options(populate_existing=True)).one()
        if (receipt.kind, receipt.market, receipt.account_ref, receipt.evidence_json) != (
            kind, market, account_ref, evidence
        ):
            raise RevisionConflict(receipt.revision, "相同操作識別已用於其他內容")
        if not receipt.result_json:
            receipt.result_json = encode(apply(receipt))
        result = json.loads(receipt.result_json)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
