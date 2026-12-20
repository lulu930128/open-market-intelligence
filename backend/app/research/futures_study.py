"""Single-target what-if study. No account access, live watcher or order handling."""
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.market.tw_futures import TAIWAN_FUTURES_PRODUCTS
from app.market.tw_futures_months import read_contract_months
from app.market.tw_stock_futures import read_contracts
from app.settings.futures_research import read_limits


Price = Annotated[Decimal, Field(gt=0, le=10**8, decimal_places=4, allow_inf_nan=False)]


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^(TMF|TXF|MXF|[0-9]{4,6})$")
    contract: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    month: str = Field(pattern=r"^20[0-9]{2}(0[1-9]|1[0-2])$")
    direction: Literal["long", "short"]
    entry: Price
    stop: Price
    tp: Price
    broker_margin: int | None = Field(default=None, strict=True, gt=0, le=10**12)
    held: int | None = Field(default=None, strict=True, ge=0, le=99999)
    quantity: int = Field(default=1, strict=True, ge=1, le=99999)


def instruments(db, symbol):
    if symbol in TAIWAN_FUTURES_PRODUCTS:
        curve = read_contract_months(db, symbol)
        return dict(status=curve["status"], as_of=curve["trade_date"], months=curve["rows"],
                    contracts=[dict(code=symbol, shares=TAIWAN_FUTURES_PRODUCTS[symbol].multiplier)],
                    limitations=["盤後月份僅供研究，請另核券商保證金。"])
    return dict(read_contracts(symbol), months=[])


def evaluate(db, s):
    limits = read_limits(db)
    data = instruments(db, s.symbol)
    row = next((r for r in data["contracts"] if r["code"] == s.contract), None)
    if not row or not row["shares"] or row["shares"] <= 0:
        raise ValueError("合約與標的不符或缺少契約單位")
    sign = 1 if s.direction == "long" else -1
    if sign*(s.entry-s.stop) <= 0 or sign*(s.tp-s.entry) <= 0:
        raise ValueError("多單需停損低於進場、TP 高於進場，空單則相反")
    index = s.symbol in TAIWAN_FUTURES_PRODUCTS
    pending, blocked = [], []
    if index:
        if not any(m["contract_month"] == s.month for m in data["months"]):
            raise ValueError("請選擇有日線資料的合約月份")
        tick = Decimal(str(TAIWAN_FUTURES_PRODUCTS[s.symbol].tick_size))
        if any(p % tick for p in (s.entry, s.stop, s.tp)):
            raise ValueError("價格不符合最小跳動單位")
    else:
        pending.append("股票期貨月份、最小跳動與調整契約待核對")
    if data["status"] not in {"current", "available"}:
        pending.append("合約資料尚未更新")
    units = row["shares"] * s.quantity
    loss = abs(s.entry-s.stop)*units
    profit = abs(s.tp-s.entry)*units
    estimate = None
    if not index and row.get("initial_pct"):
        estimate = int((s.entry * row["shares"] * Decimal(str(row["initial_pct"])) / 100)
                       .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    margin = s.broker_margin or estimate
    if not s.broker_margin:
        pending.append("每口券商原始保證金待確認")
    if limits.margin_twd is None:
        pending.append("未設定單筆保證金上限")
    elif margin and margin*s.quantity > limits.margin_twd:
        blocked.append("超過單筆保證金上限")
    if limits.loss_twd is None:
        pending.append("未設定單筆計畫虧損上限")
    elif loss > limits.loss_twd:
        blocked.append("超過單筆計畫虧損上限")
    if s.quantity > limits.max_contracts or (s.held is not None and s.quantity+s.held > limits.max_contracts):
        blocked.append("超過同時持有口數上限")
    if s.held is None:
        pending.append("未填現有總口數")
    return dict(study=s.model_dump(mode="json"), limits=limits.model_dump(), as_of=data["as_of"],
                exit_quantity=s.quantity, execution_ready=False, stop_loss=float(loss), target_profit=float(profit),
                reward_risk=round(float(profit/loss), 2), margin_twd=margin*s.quantity if margin else None,
                margin_source="manual" if s.broker_margin else "estimate" if estimate else "unknown",
                blocked=blocked, pending=pending,
                status="excluded" if blocked else "unverified" if pending else "within_input_limits")
