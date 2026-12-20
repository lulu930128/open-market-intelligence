"""Regional execution transport. Consent and effects belong to the Native Journal."""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.portfolio.verified_close import verified_close_valuation

from .exit_plans import ExitConsent, StrictInput, invoke

router = APIRouter()
Price = Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?$")]
Identity = Annotated[str, Field(pattern=r"^[A-Za-z0-9_:.-]+$")]
Shares = Annotated[int, Field(strict=True, gt=0)]


class Target(StrictInput):
    limit_price: Price
    quantity: Shares


class TradeSpec(StrictInput):
    plan_id: Identity
    account_ref: Identity
    symbol: str = Field(pattern=r"^[0-9]{4,6}$")
    venue: Literal["TWSE", "TPEX"]
    position_type: Literal["cash", "short_selling"]
    lot: Literal["Common", "Odd"]
    quantity: Shares
    valid_from: date
    valid_until: date | None = None
    until_cancelled: bool = Field(default=False, strict=True)
    entry_limit: Price | None = None
    position_id: Identity | None = None
    stop_loss: Price | None = None
    after_tp1_stop: Price | None = Field(default=None, exclude_if=lambda v: v is None)
    targets: list[Target] = Field(default_factory=list)
    research_id: str | None = None


class UsTradeSpec(TradeSpec):
    market: Literal["US"]
    symbol: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._/-]+$")
    venue: Literal["US"]
    lot: Literal["Shares"]
    position_type: Literal["cash"]
    settlement_mode: Literal["MUT", "TWD"]


PlanSpec = TradeSpec | UsTradeSpec
Market = Literal["TW", "US"]


class Revision(ExitConsent):
    plan: PlanSpec
    reason: str = Field(min_length=1)


class ReadModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class Receipt(ReadModel):
    request_id: str
    action: str
    expected_revision: int
    expected_digest: str
    revision: int
    outcome: Literal["APPLIED"]


class TradeOrder(ReadModel):
    purpose: str
    execution_id: str
    trade_date: date
    action: Literal["Buy", "Sell"]
    condition: Literal["CASH", "SHORT_SELLING"]
    lot: str
    price: str
    quantity: int
    filled_shares: int | None
    state: str
    submit_stage: str
    cancel_stage: str | None
    broker_order_id: str | None
    reconcile_required: bool
    fills: list[dict]


class TradePlan(ReadModel):
    created_spec: PlanSpec
    plan: PlanSpec
    revision: int
    digest: str
    state: str
    entry_state: str
    entry_filled: int
    entry_reserved: int
    entry_remaining: int
    managed_quantity: int | None
    protection_enabled: bool
    managed_quantity_upper: int | None
    stop_monitoring_ready: bool
    tp_working_quantity: int
    tp_orders: list[TradeOrder]
    protection_ready: bool
    stop_triggered: bool
    has_outstanding_orders: bool
    archived: bool
    reasons: list[str]
    orders: list[TradeOrder]
    requests: list[Receipt]


class CloseValuation(BaseModel):
    currency: Literal["TWD", "USD"]
    close: str | None
    close_date: str | None
    market_value: str | None
    average_cost: str | None
    total_cost: str | None
    unrealized_pnl: str | None
    quantity_as_of: str | None
    cost_as_of: str | None
    cost_source: Literal["broker", "fills", "manual"] | None
    cost_revision: int
    cost_activity_id: str | None
    quantity_source: Literal["native", "portfolio"]
    portfolio_batch_status: Literal["partial", "complete"] | None = None


class Position(ReadModel):
    position_id: str
    account_ref: str | None
    symbol: str
    position_type: str
    broker_reported_quantity: int | None
    managed_quantity: int | None
    allocations: dict[str, int]
    allocation_upper: dict[str, int]
    pending_inventory: dict[str, int]
    disputed_quantity: int | None
    last_verified_quantity: int | None
    last_verified_at: str | None = None
    close_valuation: CloseValuation | None = None
    unmanaged_quantity: int | None
    open_order_reserved_quantity: int | None
    executable_quantity: int | None
    state: str
    protection_enabled: bool
    reconciliation_status: str
    unmanaged_state: str | None
    unmanaged_protection_enabled: bool


class Catalog(ReadModel):
    market: Market = "TW"
    contract: Literal["omi.trade-plans.v1"]
    account_ref: str | None
    plans: list[TradePlan]
    positions: list[Position]


@router.get("")
def catalog(db: Annotated[Session, Depends(get_db)], market: Market = "TW") -> Catalog:
    book = Catalog.model_validate(invoke(None, "trade_status", market=market))
    for position in book.positions:
        position.close_valuation = None
    for position in book.positions:
        if not book.account_ref or book.market != market or position.account_ref != book.account_ref:
            continue
        try:
            mark = verified_close_valuation(db, market, position.model_dump())
            if mark is not None:
                position.close_valuation = CloseValuation.model_validate(mark)
        except SQLAlchemyError:
            # The optional display mark must never suppress the Native position or plans.
            # Leave cleanup to get_db and do not query a failed session again.
            break
    return book


@router.get("/{plan_id}")
def detail(plan_id: Identity, market: Market = "TW") -> TradePlan:
    return invoke(None, "trade_status", plan_id, market=market)


@router.post("", status_code=201)
def create(value: PlanSpec, market: Market = "TW") -> TradePlan:
    if getattr(value, "market", "TW") != market:
        raise HTTPException(422, detail="TRADE_SCOPE_MISMATCH")
    return invoke(None, "trade_change", value.plan_id, "create", value.model_dump(mode="json"), market=market)


@router.post("/{plan_id}/revise-draft")
def revise_draft(plan_id: Identity, value: Revision, market: Market = "TW") -> TradePlan:
    if getattr(value.plan, "market", "TW") != market:
        raise HTTPException(422, detail="TRADE_SCOPE_MISMATCH")
    return invoke(None, "trade_change", plan_id, "revise-draft", value.model_dump(mode="json"), market=market)


@router.post("/{plan_id}/revise")
def revise(plan_id: Identity, value: Revision, market: Market = "TW") -> TradePlan:
    if getattr(value.plan, "market", "TW") != market:
        raise HTTPException(422, detail="TRADE_SCOPE_MISMATCH")
    return invoke(None, "trade_change", plan_id, "revise", value.model_dump(mode="json"), market=market)


@router.post("/{plan_id}/{action}")
def change(
    plan_id: Identity,
    action: Literal["arm", "resume", "pause", "cancel", "delete", "enable-protection", "disable-protection"],
    value: ExitConsent,
    market: Market = "TW",
) -> TradePlan:
    return invoke(None, "trade_change", plan_id, action, value.model_dump(mode="json"), market=market)
