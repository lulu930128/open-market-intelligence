"""Manual display costs are portfolio receipts, never broker positions or execution inputs."""
import json
import re
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.db.models import PortfolioReceipt
from app.portfolio.receipts import RevisionConflict, iso, write_once


class PositionCostInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Literal["TW", "US"]
    position_id: str = Field(pattern=r"^pos-[a-f0-9]{64}$")
    cost_activity_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    symbol: str = Field(pattern=r"^[A-Z0-9][A-Z0-9.\-]{0,24}$")
    quantity: int = Field(strict=True, gt=0)
    average_cost: str | None
    expected_revision: int = Field(strict=True, ge=0)
    request_id: UUID

    @field_validator("average_cost")
    @classmethod
    def check_price(cls, value):
        if value is not None and (not re.fullmatch(r"(?:0|[1-9]\d{0,7})(?:\.\d{1,6})?", value, re.ASCII)
                                  or Decimal(value) <= 0):
            raise ValueError("請輸入正數均價，最多六位小數")
        return value


def _latest(db, market, account, position_id, before=None):
    model = PortfolioReceipt
    query = select(model).where(
        model.market == market.lower(), model.account_ref == account, model.kind == "position_cost",
        model.operation_id.startswith("cost:" + position_id + ":"), model.result_json != "",
    )
    if before is not None:
        query = query.where(model.revision < before)
    return db.scalar(query.order_by(model.revision.desc()).limit(1))


def display_cost(db, market, position):
    """Cost precedence below verified broker evidence. An older lot must never reappear."""
    qty = position["last_verified_quantity"]
    activity = position.get("cost_activity_id")
    if not isinstance(activity, str) or not re.fullmatch("[0-9a-f]{64}", activity):
        return None, None, None, 0
    fill = position.get("display_fill_cost")
    eligible = {"VERIFIED_ENTRY_FILLS", "VERIFIED_ORDER_AVERAGE"} if market == "US" else {"VERIFIED_ENTRY_FILLS"}
    if (isinstance(fill, dict) and fill.get("quantity") == qty and fill.get("basis") in eligible
            and fill.get("currency") == ("USD" if market == "US" else "TWD") and fill.get("as_of")):
        price = fill.get("average_cost")
        if isinstance(price, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,28})?", price) and Decimal(price) > 0:
            return Decimal(price), "fills", fill.get("as_of"), 0
    last = _latest(db, market, position["account_ref"], position["position_id"])
    if last is None:
        return None, None, None, 0
    saved = json.loads(last.evidence_json)
    if (saved["cost_activity_id"] == activity and saved["quantity"] == qty
            and saved["symbol"] == position["symbol"] and saved["average_cost"] is not None):
        return Decimal(saved["average_cost"]), "manual", iso(last.recorded_at), last.revision
    return None, None, None, last.revision


def save_position_cost(db, request, catalog, valuation):
    account = catalog.get("account_ref")
    rows = [p for p in catalog["positions"] if p.get("position_id") == request.position_id]
    if (not account or account == "unbound" or catalog.get("market") != request.market
            or catalog.get("contract") != "omi.trade-plans.v1" or len(rows) != 1):
        raise RevisionConflict(0, "無法核對持倉帳戶，請重新整理")
    position = rows[0]
    if (position.get("account_ref") != account or position.get("position_type") != "cash"
            or position.get("symbol") != request.symbol
            or position.get("last_verified_quantity") != request.quantity
            or position.get("broker_reported_quantity") not in (None, request.quantity)
            or position.get("cost_activity_id") != request.cost_activity_id):
        raise RevisionConflict(0)

    def apply(receipt):
        last = _latest(db, request.market, account, request.position_id, before=receipt.revision)
        revision = last.revision if last else 0
        if request.expected_revision != revision:
            raise RevisionConflict(revision)
        mark = valuation(db, request.market, position)
        if not mark or mark["cost_source"] in ("broker", "fills"):
            raise RevisionConflict(revision, "已有自動成本，無法手動覆寫")
        return {"saved": True, "revision": receipt.revision}

    return write_once(db, operation_id=f"cost:{request.position_id}:{request.request_id}",
                      kind="position_cost", market=request.market.lower(), account_ref=account,
                      payload=request.model_dump(mode="json"), apply=apply)
