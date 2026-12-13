from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import math
from uuid import uuid4
from typing import Any

from app.portfolio.receipts import PortfolioError, RevisionConflict, encode, iso, scope_revision, utc, write_once
from sqlalchemy import func, select, true
from sqlalchemy.orm import Session, aliased

from app.db.models import JPStockMaster, KRStockMaster, PortfolioHolding, PortfolioReceipt, StockMaster, USStockMaster
from app.jp_market.sources import normalize_jp_symbol
from app.kr_market.sources import normalize_kr_symbol
from app.portfolio.schemas import PortfolioHoldingCreate, PortfolioHoldingUpdate, PortfolioReplacement
from app.us_market.sources import normalize_us_symbol


SUPPORTED_MARKETS = {"tw", "us", "jp", "kr"}
DEFAULT_CURRENCIES = {
    "tw": "TWD",
    "us": "USD",
    "jp": "JPY",
    "kr": "KRW",
}
SCOPE_TO_MARKET = {
    "stock": "tw",
    "tw_stock": "tw",
    "us_stock": "us",
    "jp_stock": "jp",
    "kr_stock": "kr",
}


class PortfolioHoldingNotFoundError(PortfolioError):
    pass


class PortfolioSymbolNotFoundError(PortfolioError):
    pass


class PortfolioDuplicateHoldingError(PortfolioError):
    pass


def normalize_market(value: str) -> str:
    market = (value or "").strip().lower()
    if market not in SUPPORTED_MARKETS:
        raise PortfolioError(f"Unsupported portfolio market: {value}")
    return market


def normalize_symbol(market: str, symbol: str) -> str:
    cleaned = (symbol or "").strip()
    if market == "tw":
        return cleaned.upper()
    if market == "us":
        return normalize_us_symbol(cleaned)
    if market == "jp":
        return normalize_jp_symbol(cleaned)
    if market == "kr":
        return normalize_kr_symbol(cleaned)
    raise PortfolioError(f"Unsupported portfolio market: {market}")


def _symbol_master_record(db: Session, market: str, symbol: str) -> tuple[bool, str | None]:
    if market == "tw":
        stock = db.query(StockMaster).filter(StockMaster.stock_id == symbol).first()
        if stock is None:
            return False, None
        return True, stock.stock_name

    if market == "us":
        stock = db.query(USStockMaster).filter(USStockMaster.symbol == symbol).first()
        if stock is None:
            return False, None
        return True, stock.security_name

    if market == "jp":
        stock = db.query(JPStockMaster).filter(JPStockMaster.symbol == symbol).first()
        if stock is None:
            return False, None
        return True, stock.security_name

    if market == "kr":
        stock = db.query(KRStockMaster).filter(KRStockMaster.symbol == symbol).first()
        if stock is None:
            return False, None
        return True, stock.security_name or stock.security_name_kr

    return False, None


def ensure_symbol_exists(db: Session, market: str, symbol: str) -> str | None:
    exists, name = _symbol_master_record(db, market, symbol)
    if not exists:
        raise PortfolioSymbolNotFoundError(
            f"Symbol '{symbol}' was not found in {market} stock master."
        )
    return name


def average_cost(holding: PortfolioHolding) -> float | None:
    if holding.quantity <= 0 or holding.cost_amount is None:
        return None
    return holding.cost_amount / holding.quantity


def numeric(value, *, whole=False, allow_zero=False) -> float:
    if isinstance(value, bool):
        raise PortfolioError("數量或成本格式錯誤")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PortfolioError("數量或成本格式錯誤") from exc
    if not number.is_finite() or number < 0 or (not allow_zero and not number):
        raise PortfolioError("數量或成本必須是有效正數")
    if whole and number != number.to_integral_value():
        raise PortfolioError("台股數量請輸入整數股")
    stored = float(number)
    if not math.isfinite(stored) or (number and not stored) or (whole and Decimal(stored) != number):
        raise PortfolioError("數值超出可精確保存的範圍")
    return stored


def position_context_for_holding(holding: PortfolioHolding) -> dict[str, Any]:
    active = holding.is_active and holding.quantity > 0
    avg_cost = average_cost(holding) if active else None
    evidence = json.loads(holding.evidence_json or "{}")
    return {
        "kind": "position_context", "source": "portfolio_holding", "holding_id": holding.id,
        "account_ref": holding.account_ref, "position_type": holding.position_type,
        "side": holding.side, "position_side": holding.side, "quantity_unit": holding.quantity_unit,
        "has_position_context": active, "has_entry_price": avg_cost is not None,
        "entry_price": avg_cost, "entry_price_source": "portfolio_holding.average_cost" if avg_cost else None,
        "cost_basis": evidence.get("cost_basis"), "decision_topic": "position",
        "market": holding.market, "symbol": holding.symbol, "symbol_name": holding.symbol_name,
        "quantity": holding.quantity, "cost_amount": holding.cost_amount, "currency": holding.currency,
        "holding_source": holding.source, "strategy_horizon": holding.strategy_horizon,
        "opened_at": holding.opened_at.isoformat() if holding.opened_at else None,
        "status": holding.reconciliation_status, "reconciliation_status": holding.reconciliation_status,
        "observed_at": iso(holding.observed_at), "confirmed_at": iso(holding.confirmed_at),
        "source_updated_at": iso(holding.source_updated_at), "revision": holding.revision,
        "broker_observation": evidence.get("broker_observation"),
        "source_as_of": evidence.get("source_as_of"),
    }


def holding_to_dict(holding: PortfolioHolding) -> dict[str, Any]:
    fields = ("id", "market", "symbol", "symbol_name", "quantity", "cost_amount", "currency",
              "source", "note", "tags", "strategy_horizon", "opened_at", "is_active", "account_ref",
              "position_type", "side", "quantity_unit", "revision", "reconciliation_status")
    result = {key: getattr(holding, key) for key in fields}
    for key in ("source_updated_at", "observed_at", "confirmed_at", "created_at", "updated_at"):
        result[key] = utc(getattr(holding, key))
    result.update(average_cost=average_cost(holding), evidence=json.loads(holding.evidence_json or "{}"),
                  position_context=position_context_for_holding(holding))
    return result


def get_holding(db: Session, holding_id: int) -> PortfolioHolding:
    holding = db.get(PortfolioHolding, holding_id, populate_existing=True)
    if holding is None:
        raise PortfolioHoldingNotFoundError(f"Portfolio holding id={holding_id} not found.")
    return holding


def find_position(db, market, account_ref, symbol, position_type, side):
    return db.query(PortfolioHolding).populate_existing().filter_by(
        market=market, account_ref=account_ref, symbol=symbol, position_type=position_type, side=side
    ).one_or_none()


def effective_holdings(db, *, market=None, account_ref=None, position_type=None, symbol=None, is_active=True):
    query = db.query(PortfolioHolding).populate_existing()
    if market:
        market = normalize_market(market)
        query = query.filter_by(market=market)
    if symbol:
        if not market:
            raise PortfolioError("market is required when filtering portfolio holdings by symbol.")
        query = query.filter_by(symbol=normalize_symbol(market, symbol))
    if account_ref:
        query = query.filter_by(account_ref=account_ref)
    if position_type:
        query = query.filter_by(position_type=position_type)
    if is_active is not None:
        query = query.filter_by(is_active=is_active)
        if is_active:
            query = query.filter(PortfolioHolding.quantity > 0)
    return query.order_by(PortfolioHolding.market, PortfolioHolding.symbol, PortfolioHolding.id)


def list_holdings(db: Session, *, limit=500, offset=0, **filters) -> list[dict[str, Any]]:
    return [holding_to_dict(row) for row in effective_holdings(db, **filters).offset(offset).limit(limit)]


def holdings_summary(db: Session, *, market=None, account_ref=None, position_type=None, limit=None):
    market = normalize_market(market) if market else None
    receipts = select(PortfolioReceipt)
    if market:
        receipts = receipts.filter_by(market=market)
    if account_ref:
        receipts = receipts.filter_by(account_ref=account_ref)
    latest = (receipts.filter_by(kind="inventory").order_by(PortfolioReceipt.revision.desc())
              .with_only_columns(PortfolioReceipt.result_json).limit(1).scalar_subquery())
    summary = select(
        receipts.with_only_columns(func.max(PortfolioReceipt.revision)).scalar_subquery().label("revision"),
        latest.label("observation"),
    ).subquery()
    positions = effective_holdings(db, market=market, account_ref=account_ref,
                                   position_type=position_type).order_by(None).subquery()
    holding = aliased(PortfolioHolding, positions)
    # A single statement pins receipt and holding reads to the same snapshot,
    # including when this session has already performed other reads.
    rows = db.execute(select(summary.c.revision, summary.c.observation, holding)
                      .select_from(summary.outerjoin(positions, true()))
                      .order_by(holding.market, holding.symbol, holding.id)
                      .execution_options(populate_existing=True)).all()
    revision, observation, _ = rows[0]
    holdings = [holding_to_dict(item) for _, _, item in rows if item is not None]
    costs = [h["cost_amount"] for h in holdings if h["cost_amount"] is not None]
    currencies = sorted({h["currency"] for h in holdings})
    return {
        "market": market, "revision": revision or 0,
        "latest_observation": json.loads(observation) if observation is not None else None,
        "unconfirmed_positions": [h["id"] for h in holdings
                                  if h["reconciliation_status"] not in ("user_confirmed", "observed")],
        "holding_count": len(holdings), "cost_basis_count": len(costs),
        "total_cost_amount": sum(costs) if len(costs) == len(holdings) and len(currencies) <= 1 else None,
        "missing_cost_basis_count": len(holdings) - len(costs), "currencies": currencies,
        "holdings": holdings[:limit],
    }


def get_position_context_for_scope(db: Session | None, *, scope_type: str, scope_id: str | None,
                                   account_ref=None, position_type=None) -> dict[str, Any]:
    market = SCOPE_TO_MARKET.get(scope_type)
    if db is None or market is None or not scope_id:
        return {}
    positions = [position_context_for_holding(h) for h in effective_holdings(
        db, market=market, symbol=scope_id, account_ref=account_ref, position_type=position_type)]
    if not positions:
        return {}
    scope = dict(scope_revision=scope_revision(db, market, account_ref),
                 unconfirmed_positions=[p["holding_id"] for p in positions
                                        if p["status"] not in ("observed", "user_confirmed")])
    if len(positions) == 1:
        return {**positions[0], "positions": positions, **scope}
    return dict(kind="position_context", source="portfolio_holding", market=market,
                symbol=normalize_symbol(market, scope_id), decision_topic="position",
                has_position_context=True, has_entry_price=False, multiple_positions=True,
                position_side=None, entry_price=None, positions=positions,
                revision=scope["scope_revision"], **scope)


def check_revision(actual, expected):
    if actual != expected:
        raise RevisionConflict(actual)


def mark_manual(row, receipt, fields):
    evidence = json.loads(row.evidence_json or "{}")
    mask = set(evidence.get("manual_fields", [])) | set(fields)
    evidence.update(manual_fields=sorted(mask), corrected_at=iso(receipt.recorded_at),
                    correction_revision=receipt.revision, operation_id=receipt.operation_id,
                    prior_snapshot_id=evidence.get("snapshot_id"))
    if "quantity" in fields:
        for key in ("closure_barrier", "handoff_source_as_of", "handoff_fill_ids"):
            evidence.pop(key, None)
        evidence["quantity_source"] = "manual"
    if "cost_amount" in fields:
        evidence["cost_source"] = "manual" if row.cost_amount is not None else None
    if "cost_amount" in fields:
        evidence["cost_basis"] = "user_total_cost" if row.cost_amount is not None else None
    row.revision = receipt.revision
    row.source = "manual"
    row.confirmed_at = row.source_updated_at = receipt.recorded_at
    observed = evidence.get("broker_observation") or {}
    conflict = ((observed.get("quantity") is None and "CREDIT_QUANTITY_UNIT_UNVERIFIED" in (observed.get("reason_codes") or []))
                or ("quantity" in mask and observed.get("quantity") not in (None, row.quantity)))
    row.reconciliation_status = "conflict" if conflict else "user_confirmed"
    row.evidence_json = encode(evidence)


def close_manual(row, receipt):
    row.is_active = False
    row.quantity = 0
    row.cost_amount = None
    mark_manual(row, receipt, ["quantity", "cost_amount"])


def _write_manual(db, payload, kind, market, account_ref, apply, **identity):
    args = payload.model_dump(exclude_unset=True, mode="json")
    operation_id = payload.operation_id or str(uuid4())
    return write_once(db, operation_id="manual:" + operation_id, kind=kind, market=market,
                      account_ref=account_ref, payload={**args, **identity}, apply=apply)


def record_unit_conflict(row, observed, revision):
    evidence = json.loads(row.evidence_json or "{}")
    if "last_verified_subtotal" in evidence:
        observed = dict(observed, last_verified_subtotal=evidence["last_verified_subtotal"])
    evidence.update(broker_observation=observed, snapshot_id=observed["snapshot_id"],
                    source_as_of=observed.get("source_as_of"))
    row.evidence_json = encode(evidence)
    row.observed_at = utc(observed["received_at"])
    row.reconciliation_status = "conflict"
    row.revision = revision


def _assign_position(db, receipt, row, market, account, item):
    symbol = normalize_symbol(market, item.symbol)
    if row is None:
        row = PortfolioHolding(market=market, account_ref=account, symbol=symbol,
                               symbol_name=ensure_symbol_exists(db, market, symbol),
                               position_type=item.position_type, side=item.side,
                               currency=DEFAULT_CURRENCIES[market])
        db.add(row)
    row.quantity = numeric(item.quantity, whole=market == "tw")
    row.cost_amount = numeric(item.cost_amount) if item.cost_amount is not None else None
    row.is_active = True
    mark_manual(row, receipt, ["quantity", "cost_amount"])
    # A raw credit balance may predate the first effective position. Bind
    # only that account's matching evidence, without using it as share count.
    if market == "tw" and account != "unbound":
        latest = db.query(PortfolioReceipt.result_json).filter_by(
            kind="inventory", market=market, account_ref=account, observation_accepted=True
        ).order_by(PortfolioReceipt.revision.desc()).first()
        for observed in json.loads(latest[0]).get("unresolved_observations", []) if latest else ():
            if (observed["symbol"], observed["position_type"], observed["side"]) == (
                    symbol, item.position_type, item.side):
                record_unit_conflict(row, observed, receipt.revision)
    return row


def create_holding(db: Session, payload: PortfolioHoldingCreate) -> dict[str, Any]:
    market = normalize_market(payload.market)
    symbol = normalize_symbol(market, payload.symbol)

    def apply(receipt):
        old = find_position(db, market, payload.account_ref, symbol, payload.position_type, payload.side)
        if old is not None:
            raise PortfolioDuplicateHoldingError(f"{symbol} 已有相同帳戶與類別的部位，請依 id 修改")
        row = _assign_position(db, receipt, None, market, payload.account_ref, payload)
        row.currency = (payload.currency or DEFAULT_CURRENCIES[market]).upper()
        for key in ("note", "tags", "strategy_horizon", "opened_at"):
            setattr(row, key, getattr(payload, key))
        if not payload.is_active:
            close_manual(row, receipt)
        db.flush()
        return holding_to_dict(row)

    return _write_manual(db, payload, "create", market, payload.account_ref, apply)


def update_holding(db: Session, holding_id: int, payload: PortfolioHoldingUpdate):
    identity = get_holding(db, holding_id)

    def apply(receipt):
        row = get_holding(db, holding_id)
        check_revision(row.revision, payload.expected_revision)
        changes = payload.model_dump(exclude_unset=True, exclude={"operation_id", "expected_revision"})
        if not changes or any(changes.get(k) is None for k in changes.keys() & {
            "quantity", "currency", "is_active", "position_type", "side"
        }):
            raise PortfolioError("請提供有效的修改欄位")
        remember(receipt, row)
        previous = (row.position_type, row.side)
        if "quantity" in changes:
            changes["quantity"] = numeric(changes["quantity"], whole=row.market == "tw", allow_zero=True)
            if changes["quantity"] != row.quantity:
                changes.setdefault("cost_amount", None)
        if changes.get("cost_amount") is not None:
            changes["cost_amount"] = numeric(changes["cost_amount"])
        if "currency" in changes:
            changes["currency"] = changes["currency"].strip().upper()
            if not changes["currency"]:
                raise PortfolioError("幣別不可空白")
        for key, value in changes.items():
            setattr(row, key, value)
        if (row.position_type == "short_selling") != (row.side == "short"):
            raise PortfolioError("部位類別與方向不符")
        changed_key = previous != (row.position_type, row.side)
        if changed_key:
            with db.no_autoflush:
                if find_position(db, row.market, row.account_ref, row.symbol, row.position_type, row.side):
                    raise PortfolioDuplicateHoldingError("目標類別已有部位")
            old = PortfolioHolding(account_ref=row.account_ref, market=row.market, symbol=row.symbol,
                                   symbol_name=row.symbol_name, currency=row.currency, position_type=previous[0],
                                   side=previous[1], evidence_json=row.evidence_json, observed_at=row.observed_at)
            close_manual(old, receipt)
            row.evidence_json = "{}"
            row.observed_at = None
            if "cost_amount" not in changes:
                row.cost_amount = None
        row.revision = receipt.revision
        if changes.get("is_active") is False or row.quantity == 0:
            close_manual(row, receipt)
        elif changed_key or {"quantity", "cost_amount", "is_active", "currency"} & changes.keys():
            row.is_active = True
            fields = {"quantity", "cost_amount"} if changed_key else changes.keys() & {"quantity", "cost_amount"}
            mark_manual(row, receipt, fields)
        db.flush()
        if changed_key:
            db.add(old)
            db.flush()
        return holding_to_dict(row)

    return _write_manual(db, payload, "patch", identity.market, identity.account_ref, apply, holding_id=holding_id)


def delete_holding(db, holding_id, *, expected_revision=None, operation_id=None):
    # The legacy DELETE route also retains the original ID and correction barrier.
    if expected_revision is None:
        expected_revision = get_holding(db, holding_id).revision
    update_holding(db, holding_id, PortfolioHoldingUpdate(
        expected_revision=expected_revision, operation_id=operation_id, is_active=False))


def remember(receipt, row):
    prior = json.loads(receipt.before_json or "{}")
    prior[str(row.id)] = holding_to_dict(row)
    receipt.before_json = encode(prior)


def replace_account(db: Session, payload: PortfolioReplacement):
    market, account = payload.market, payload.account_ref
    if account == "unbound":
        raise PortfolioError("請指定已識別帳戶")

    def apply(receipt):
        check_revision(scope_revision(db, market, account, before=receipt.revision), payload.expected_revision)
        rows = effective_holdings(db, market=market, account_ref=account, is_active=None).all()
        existing = {(h.symbol, h.position_type, h.side): h for h in rows}
        retained = {}
        closed = []
        for item in payload.positions:
            key = normalize_symbol(market, item.symbol), item.position_type, item.side
            if key in retained:
                raise PortfolioDuplicateHoldingError("完整清單含重複部位")
            row = existing.get(key)
            if row is not None:
                remember(receipt, row)
            retained[key] = _assign_position(db, receipt, row, market, account, item)
        for key, row in existing.items():
            if key not in retained:
                remember(receipt, row)
                close_manual(row, receipt)
                closed.append(row.id)
        for request in payload.close_legacy:
            row = get_holding(db, request.id)
            if (row.market, row.account_ref, row.position_type) != (market, "unbound", "legacy_unclassified"):
                raise PortfolioError("只能明確關閉同市場、尚未綁定帳戶的舊列")
            check_revision(row.revision, request.expected_revision)
            remember(receipt, row)
            close_manual(row, receipt)
            closed.append(row.id)
        db.flush()
        return dict(operation_id=payload.operation_id, account_ref=account, market=market,
                    revision=receipt.revision, closed_ids=closed,
                    holdings=[holding_to_dict(h) for h in retained.values()])

    return _write_manual(db, payload, "replace", market, account, apply)
