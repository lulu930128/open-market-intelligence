"""TW execution transport. Consent and effects belong to the Native Journal."""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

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
    targets: list[Target] = Field(default_factory=list)
    research_id: str | None = None


class Revision(ExitConsent):
    plan: TradeSpec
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
    filled_shares: int
    state: str
    submit_stage: str
    cancel_stage: str | None
    broker_order_id: str | None
    reconcile_required: bool
    fills: list[dict]


class TradePlan(ReadModel):
    created_spec: TradeSpec
    plan: TradeSpec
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
    unmanaged_quantity: int | None
    open_order_reserved_quantity: int | None
    executable_quantity: int | None
    state: str
    protection_enabled: bool
    reconciliation_status: str
    unmanaged_state: str | None
    unmanaged_protection_enabled: bool


class Catalog(ReadModel):
    contract: Literal["omi.trade-plans.v1"]
    account_ref: str | None
    plans: list[TradePlan]
    positions: list[Position]


@router.get("")
def catalog() -> Catalog:
    return invoke(None, "trade_status")


@router.get("/{plan_id}")
def detail(plan_id: Identity) -> TradePlan:
    return invoke(None, "trade_status", plan_id)


@router.post("", status_code=201)
def create(value: TradeSpec) -> TradePlan:
    return invoke(None, "trade_change", value.plan_id, "create", value.model_dump(mode="json"))


@router.post("/{plan_id}/revise-draft")
def revise_draft(plan_id: Identity, value: Revision) -> TradePlan:
    return invoke(None, "trade_change", plan_id, "revise-draft", value.model_dump(mode="json"))


@router.post("/{plan_id}/revise")
def revise(plan_id: Identity, value: Revision) -> TradePlan:
    return invoke(None, "trade_change", plan_id, "revise", value.model_dump(mode="json"))


@router.post("/{plan_id}/{action}")
def change(
    plan_id: Identity,
    action: Literal["arm", "resume", "pause", "cancel", "delete", "enable-protection", "disable-protection"],
    value: ExitConsent,
) -> TradePlan:
    return invoke(None, "trade_change", plan_id, action, value.model_dump(mode="json"))
