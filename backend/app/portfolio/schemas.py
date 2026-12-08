from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


PortfolioMarket = Literal["tw", "us", "jp", "kr"]
PositionType = Literal["cash", "margin", "short_selling"]
Side = Literal["long", "short"]


class PositionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    symbol: str = Field(min_length=1, max_length=32)
    quantity: Decimal = Field(gt=0)
    quantity_unit: Literal["SHARES"] = "SHARES"
    cost_amount: Decimal | None = Field(default=None, gt=0)
    position_type: PositionType = "cash"
    side: Side = "long"

    @model_validator(mode="after")
    def validate_direction(self):
        if (self.position_type == "short_selling") != (self.side == "short"):
            raise ValueError("融券須為 short，現股與融資須為 long")
        return self


class PortfolioHoldingCreate(PositionInput):
    market: PortfolioMarket
    account_ref: str = Field(default="unbound", min_length=1, max_length=128)
    currency: str | None = Field(default=None, max_length=10)
    note: str | None = None
    tags: str | None = None
    strategy_horizon: str | None = Field(default=None, max_length=40)
    opened_at: date | None = None
    is_active: bool = True
    operation_id: str | None = Field(default=None, min_length=1, max_length=128)


class PortfolioHoldingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    expected_revision: int = Field(ge=0)
    operation_id: str | None = Field(default=None, min_length=1, max_length=128)
    quantity: Decimal | None = Field(default=None, ge=0)
    cost_amount: Decimal | None = Field(default=None, gt=0)
    position_type: PositionType | None = None
    side: Side | None = None
    currency: str | None = Field(default=None, min_length=1, max_length=10)
    note: str | None = None
    tags: str | None = None
    strategy_horizon: str | None = Field(default=None, max_length=40)
    opened_at: date | None = None
    is_active: bool | None = None


class LegacyClosure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(gt=0)
    expected_revision: int = Field(ge=0)


class PortfolioReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    market: Literal["tw"]
    account_ref: str = Field(min_length=1, max_length=128)
    scope: Literal["complete_account_market"]
    operation_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    positions: list[PositionInput]
    close_legacy: list[LegacyClosure] = Field(default_factory=list)


class PortfolioHoldingRead(BaseModel):
    id: int
    market: PortfolioMarket
    account_ref: str
    position_type: str
    side: Side
    quantity_unit: str
    revision: int
    reconciliation_status: str
    observed_at: datetime | None
    confirmed_at: datetime | None
    evidence: dict[str, Any]
    symbol: str
    symbol_name: str | None = None
    quantity: float
    cost_amount: float | None
    currency: str
    average_cost: float | None = None
    source: str
    source_updated_at: datetime | None = None
    note: str | None = None
    tags: str | None = None
    strategy_horizon: str | None = None
    opened_at: date | None = None
    is_active: bool
    position_context: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class PortfolioHoldingSummaryRead(BaseModel):
    market: PortfolioMarket
    revision: int
    latest_observation: dict[str, Any] | None
    unconfirmed_positions: list[int]
    holding_count: int
    total_cost_amount: float | None
    cost_basis_count: int
    missing_cost_basis_count: int
    currencies: list[str]
    holdings: list[PortfolioHoldingRead]


class KgiPortfolioSyncRequest(BaseModel):
    market: Literal["tw", "us"]


class KgiPortfolioSyncRead(BaseModel):
    market: Literal["tw", "us"]
    status: Literal["synced", "applied", "partial", "no_change", "unavailable", "conflict"]
    source: Literal["kgi_superpy", "kgi_native"]
    holding_count: int
    created_count: int = 0
    updated_count: int = 0
    removed_count: int = 0
    closed_count: int = 0
    unresolved_count: int = 0
    missing_cost_basis_count: int = 0
    unresolved_observations: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_updated_at: datetime | None = None
    snapshot_id: str | None = None
    account_ref: str | None = None
    revision: int | None = None
    complete: bool = False
