from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.market.tw_market_dashboard import (
    DEFAULT_GROUP_LIMIT,
    DEFAULT_WATCHLIST_LIMIT,
    TaiwanDashboardStockNotFoundError,
    TaiwanDashboardWatchlistGroupNotFoundError,
    build_tw_dashboard_stock_detail,
    build_tw_market_dashboard,
    build_tw_stock_chart,
    build_tw_stock_research,
    search_tw_dashboard_symbols,
)
from app.market.tw_market_dashboard_schemas import (
    TaiwanDashboardSymbolSearchRead,
    TaiwanDashboardStockDetailRead,
    TaiwanMarketDashboardRead,
    TaiwanStockChartRead,
    TaiwanStockResearchResponseRead,
    TaiwanWorkspaceHeaderRead,
    TaiwanWorkspaceWatchlistRead,
    TaiwanWorkspaceHotGroupsRead,
)
from app.market.tw_workspace import (
    build_tw_workspace_header, build_tw_workspace_watchlist, build_tw_workspace_hot_groups,
)
from app.market.tw_workspace_research import TaiwanResearchProjectionTooLarge
from app.market.technical_read_contract import TechnicalReadError, TechnicalReadScope


router = APIRouter()


def _dashboard_snapshot_db(db: Session = Depends(get_db)) -> Session:
    # Current-index receipts are upserted by event time. A later commit
    # during this read can otherwise move received_at past the request's
    # cutoff and make the latest event disappear. Pin the snapshot before
    # the market owner takes its clock. get_db retains transaction cleanup.
    if db.get_bind().dialect.name == "postgresql" and not db.in_transaction():
        connection = db.connection()
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        connection.exec_driver_sql("SELECT 1").scalar_one()
    return db


@router.get("/header", response_model=TaiwanWorkspaceHeaderRead)
def read_tw_workspace_header(db: Session = Depends(_dashboard_snapshot_db)):
    return build_tw_workspace_header(db)


@router.get("/watchlist", response_model=TaiwanWorkspaceWatchlistRead)
def read_tw_workspace_watchlist(
    watchlist_group_id: int | None = Query(default=None, ge=1),
    include_watchlist_children: bool = Query(default=True),
    watchlist_limit: int = Query(default=DEFAULT_WATCHLIST_LIMIT, ge=1, le=100),
    db: Session = Depends(get_db),
):
    try:
        return build_tw_workspace_watchlist(
            db, watchlist_group_id=watchlist_group_id,
            include_watchlist_children=include_watchlist_children, watchlist_limit=watchlist_limit,
        )
    except TaiwanDashboardWatchlistGroupNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/hot-groups", response_model=TaiwanWorkspaceHotGroupsRead)
def read_tw_workspace_hot_groups(
    group_limit: int = Query(default=DEFAULT_GROUP_LIMIT, ge=1, le=30),
    db: Session = Depends(get_db),
):
    return build_tw_workspace_hot_groups(db, group_limit=group_limit)


@router.get("/stocks/{stock_id}/chart", response_model=TaiwanStockChartRead)
def read_tw_stock_chart(
    stock_id: str, timeframe: str = Query(default="daily", pattern="^(today|daily|weekly|monthly)$"),
    bars: int = Query(default=90, ge=20, le=500), db: Session = Depends(get_db),
):
    try:
        return build_tw_stock_chart(db, stock_id=stock_id, timeframe=timeframe, bars=bars)
    except TaiwanDashboardStockNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/stocks/{stock_id}/research", response_model=TaiwanStockResearchResponseRead)
def read_tw_stock_research(
    stock_id: str, timeframe: str = Query(default="daily", pattern="^(today|daily|weekly|monthly)$"),
    projection: str = Query(default="full", pattern="^(full|workspace|technical)$"),
    indicators: str | None = Query(default=None, max_length=500),
    view: str | None = Query(default=None, pattern="^(snapshot|series|detail)$"),
    page_size: int | None = Query(default=None, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=16384),
    expected_read_revision: str | None = Query(default=None, pattern="^[0-9a-f]{64}$"),
    calculation_limit: int | None = Query(default=None, ge=1, le=1800),
    calculation_from: str | None = Query(default=None, max_length=80),
    calculation_to: str | None = Query(default=None, max_length=80),
    analysis_anchor: str | None = Query(default=None, max_length=10),
    price_view: str | None = Query(default=None, pattern="^(analysis|raw)$"),
    include_partial: bool | None = Query(default=None),
    sections: str | None = Query(default=None, max_length=150),
    max_response_bytes: int = Query(default=65536, ge=4096, le=131072),
    db: Session = Depends(get_db),
):
    try:
        scope = {key: value for key, value in {
            "view": view, "page_size": page_size, "cursor": cursor,
            "expected_read_revision": expected_read_revision,
            "calculation_limit": calculation_limit, "calculation_from": calculation_from,
            "calculation_to": calculation_to, "analysis_anchor": analysis_anchor,
            "price_view": price_view, "include_partial": include_partial,
            "indicators": indicators.split(",") if indicators is not None else None,
            "sections": sections.split(",") if sections is not None else None,
        }.items() if value is not None}
        if projection == "technical":
            TechnicalReadScope.model_validate(scope)
            return build_tw_stock_research(db, stock_id=stock_id, timeframe=timeframe, projection=projection,
                technical_scope=scope, max_response_bytes=max_response_bytes)
        if scope:
            raise ValueError("Technical scope parameters require projection=technical.")
        return build_tw_stock_research(db, stock_id=stock_id, timeframe=timeframe, projection=projection)
    except TechnicalReadError as exc:
        raise HTTPException(status_code=409 if exc.code == "TECHNICAL_VERSION_CONFLICT" else
            413 if exc.code == "RESPONSE_BUDGET_TOO_SMALL" else 422, detail=exc.as_dict()) from exc
    except TaiwanResearchProjectionTooLarge as exc:
        raise HTTPException(status_code=413, detail={"code": "TW_WORKSPACE_RESEARCH_BUDGET_EXCEEDED", "message": str(exc),
            "stage": "research_projection", "retryable": False,
            "suggestion": "Read projection=technical snapshot, then technical.indicators view=detail with its expected_read_revision."}) from exc
    except TaiwanDashboardStockNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/snapshot", response_model=TaiwanMarketDashboardRead)
def read_tw_market_dashboard(
    watchlist_group_id: int | None = Query(default=None, ge=1),
    include_watchlist_children: bool = Query(default=True),
    watchlist_limit: int = Query(
        default=DEFAULT_WATCHLIST_LIMIT,
        ge=1,
        le=100,
    ),
    group_limit: int = Query(default=DEFAULT_GROUP_LIMIT, ge=1, le=30),
    db: Session = Depends(_dashboard_snapshot_db),
):
    try:
        return build_tw_market_dashboard(
            db,
            watchlist_group_id=watchlist_group_id,
            include_watchlist_children=include_watchlist_children,
            watchlist_limit=watchlist_limit,
            group_limit=group_limit,
        )
    except TaiwanDashboardWatchlistGroupNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.get("/symbols/search", response_model=TaiwanDashboardSymbolSearchRead)
def search_tw_market_dashboard_symbols(
    keyword: str = Query(min_length=1, max_length=80),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    try:
        return search_tw_dashboard_symbols(db, keyword=keyword, limit=limit)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.get(
    "/stocks/{stock_id}",
    response_model=TaiwanDashboardStockDetailRead,
)
def read_tw_market_dashboard_stock_detail(
    stock_id: str,
    timeframe: str = Query(
        default="daily",
        pattern="^(today|daily|weekly|monthly)$",
    ),
    bars: int = Query(default=90, ge=20, le=500),
    db: Session = Depends(get_db),
):
    try:
        return build_tw_dashboard_stock_detail(
            db,
            stock_id=stock_id,
            timeframe=timeframe,
            bars=bars,
        )
    except TaiwanDashboardStockNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
