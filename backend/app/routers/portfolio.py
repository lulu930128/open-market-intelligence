from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.portfolio import service
from app.portfolio import kgi_sync
from app.portfolio.position_cost import PositionCostInput, save_position_cost
from app.portfolio.verified_close import verified_close_valuation
from .exit_plans import invoke
from app.portfolio.schemas import (
    KgiPortfolioSyncRead,
    KgiPortfolioSyncRequest,
    PortfolioHoldingCreate,
    PortfolioHoldingRead,
    PortfolioHoldingSummaryRead,
    PortfolioHoldingUpdate,
    PortfolioReplacement,
)


router = APIRouter()


@router.get("/holdings/risk")
def holdings_risk(
    market: Literal["tw", "us"],
    budget: float | None = Query(None, gt=0, le=1e16),
    sector_limit: float | None = Query(None, gt=0, le=100),
    symbol_limit: float | None = Query(None, gt=0, le=100),
    db: Session = Depends(get_db),
):
    from app.portfolio.risk import read_risk
    return read_risk(db, market, budget=budget, sector_limit=sector_limit, symbol_limit=symbol_limit)


def _handle_portfolio_error(exc: Exception) -> HTTPException:
    if isinstance(exc, service.RevisionConflict):
        return HTTPException(status_code=409, detail={"message": str(exc), "revision": exc.revision})
    if isinstance(exc, kgi_sync.KgiPortfolioUnavailableError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, service.PortfolioHoldingNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, service.PortfolioSymbolNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, service.PortfolioDuplicateHoldingError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/holdings", response_model=list[PortfolioHoldingRead])
def list_holdings(
    market: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    account_ref: str | None = None,
    position_type: str | None = None,
    is_active: bool | None = Query(default=True),
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    try:
        return service.list_holdings(
            db,
            market=market,
            symbol=symbol, account_ref=account_ref, position_type=position_type,
            is_active=is_active,
            limit=limit,
            offset=offset,
        )
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.get("/holdings/summary", response_model=PortfolioHoldingSummaryRead)
def holdings_summary(
    market: str = Query(..., min_length=1),
    account_ref: str | None = None,
    position_type: str | None = None,
    db: Session = Depends(get_db),
):
    try:
        return service.holdings_summary(db, market=market, account_ref=account_ref, position_type=position_type)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.post("/position-cost")
def set_position_cost(payload: PositionCostInput, db: Session = Depends(get_db)):
    catalog = invoke(None, "trade_status", market=payload.market)
    try:
        return save_position_cost(db, payload, catalog, verified_close_valuation)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.post("/holdings/replace")
def replace_account_holdings(payload: PortfolioReplacement, db: Session = Depends(get_db)):
    try:
        return service.replace_account(db, payload)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.post("/holdings/kgi-sync", response_model=KgiPortfolioSyncRead)
def sync_kgi_holdings(
    payload: KgiPortfolioSyncRequest,
    db: Session = Depends(get_db),
):
    try:
        return kgi_sync.sync_kgi_holdings(db, market=payload.market)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.post(
    "/holdings",
    response_model=PortfolioHoldingRead,
    status_code=status.HTTP_201_CREATED,
)
def create_holding(
    payload: PortfolioHoldingCreate,
    db: Session = Depends(get_db),
):
    try:
        return service.create_holding(db, payload)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.get("/holdings/{holding_id}", response_model=PortfolioHoldingRead)
def get_holding(
    holding_id: int,
    db: Session = Depends(get_db),
):
    try:
        return service.holding_to_dict(service.get_holding(db, holding_id))
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.patch("/holdings/{holding_id}", response_model=PortfolioHoldingRead)
def update_holding(
    holding_id: int,
    payload: PortfolioHoldingUpdate,
    db: Session = Depends(get_db),
):
    try:
        return service.update_holding(db, holding_id, payload)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc


@router.delete("/holdings/{holding_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_holding(
    holding_id: int,
    expected_revision: int | None = Query(default=None, ge=0),
    operation_id: str | None = Query(default=None, min_length=1, max_length=128),
    db: Session = Depends(get_db),
):
    try:
        service.delete_holding(db, holding_id, expected_revision=expected_revision, operation_id=operation_id)
    except service.PortfolioError as exc:
        raise _handle_portfolio_error(exc) from exc
