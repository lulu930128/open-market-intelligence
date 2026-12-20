"""Bind US watchlist workflows to the catalog, resolved prices and explicit refresh operations."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

from app.db.models import USStockMaster, USWatchlistItem
from app.market.technical_radar import (
    TechnicalRadarBar,
    build_technical_watchlist_radar,
)
from app.us_market import watchlist_workflows
from app.us_market.catalog_sync import ensure_us_stock_master
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform, refresh_us_daily_ohlcv
from app.us_market.errors import USWatchlistDuplicateItemError
from app.us_market.intraday_platform import USIntradayMarketPlatform
from app.us_market.intraday_projection import _us_daily_close_reference
from app.us_market.quote_projection import _project_us_quote_temporal_contract
from app.us_market.resolved_reads import read_resolved_us_daily_bars_for_symbols
from app.us_market.resource_refresh import (
    refresh_us_company_profile_from_alphavantage,
    refresh_us_corporate_actions_from_alphavantage,
)
from app.us_market.schemas import USWatchlistItemCreate, USWatchlistItemUpdate
from app.us_market.sec_reports import refresh_us_sec_companyfacts
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.sources import normalize_us_symbol
from app.us_market.trading_calendar import (
    US_MARKET_TIMEZONE,
    expected_us_daily_price_date,
)
from app.us_market.watchlist_metrics import _parse_us_row_trade_date
from app.us_market.watchlist_store import (
    _us_watchlist_item_to_dict,
    get_us_watchlist_group,
    get_us_watchlist_item,
)
from app.us_market.watchlist_workflows import ProgressCallback
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


def _ensure_us_stock_exists(db: Session, symbol: str) -> USStockMaster:
    return ensure_us_stock_master(db=db, symbol=symbol)


def create_us_watchlist_item(
    db: Session,
    payload: USWatchlistItemCreate,
) -> dict:
    get_us_watchlist_group(db, payload.group_id)
    stock = _ensure_us_stock_exists(db, payload.symbol)
    payload_data = payload.model_dump()
    payload_data["symbol"] = stock.symbol

    item = USWatchlistItem(**payload_data)
    db.add(item)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise USWatchlistDuplicateItemError(
            f"US symbol='{stock.symbol}' already exists in group id={payload.group_id}."
        ) from exc

    db.refresh(item)
    return _us_watchlist_item_to_dict(db, item)


def _read_us_watchlist_resolved_daily_batch(
    db: Session,
    *,
    symbols: list[str],
    bars: int,
    now: datetime | None = None,
    radar_volume_dates: dict | None = None,
) -> dict[str, dict]:
    now = now or datetime.now(timezone.utc)
    if radar_volume_dates is not None:
        # Resolve the complete requested window first. Older candidates may
        # affect eligibility and source selection even beyond the MA window.
        def radar_projection(daily):
            symbol = daily.identity.instrument.symbol
            return _radar_projection(daily.projection, radar_volume_dates[symbol])

        return USDailyOhlcvPlatform(db).read_many(
            symbols=tuple(symbols), bars=bars, now=now,
            to_date=expected_us_daily_price_date(now=now), project=radar_projection,
        )
    return read_resolved_us_daily_bars_for_symbols(
        db=db,
        symbols=symbols,
        bars=bars,
        expected_trade_date=expected_us_daily_price_date(now=now),
        now=now,
    )


def _radar_projection(projection: dict, volume_date) -> dict:
    """Release unused history per symbol before the rest of the batch loads.

    ResolvedBarSeries is strictly ordered. The shared lite radar uses at most
    MA60 for price and the 20 bars before the volume reference for volume.
    Keep the original window when a gap in valid OHLC rows or a lagged volume
    reference might require older observations. Never fill or shift a date.
    """
    bars = projection.get("bars") or []
    if len(bars) <= 60:
        return {"bars": bars}
    tail = bars[-60:]
    for bar in tail:
        if (not isinstance(bar, dict) or _parse_us_row_trade_date(bar.get("start_at")) is None
                or any(watchlist_workflows._finite_float(bar.get(field)) is None
                       for field in ("open_price", "high_price", "low_price", "close_price"))):
            return {"bars": bars}
    if volume_date is not None and _parse_us_row_trade_date(tail[19]["start_at"]) >= volume_date:
        return {"bars": bars}
    return {"bars": tail}


def _refresh_us_watchlist_daily_through_platform(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
    adjusted: bool = False,
    rollout_state=None,
) -> dict:
    return refresh_us_daily_ohlcv(
        db=db,
        symbol=symbol,
        outputsize=outputsize,
        adjusted=adjusted,
        rollout_state=rollout_state,
    )


def _us_watchlist_workflow_dependencies() -> watchlist_workflows.USWatchlistWorkflowDependencies:
    return watchlist_workflows.USWatchlistWorkflowDependencies(
        expected_daily_price_date=expected_us_daily_price_date,
        resolved_daily_batch_loader=_read_us_watchlist_resolved_daily_batch,
        current_quote_overlay_loader=_get_us_current_quote_overlays,
        refresh_daily_prices=_refresh_us_watchlist_daily_through_platform,
        ensure_stock=_ensure_us_stock_exists,
        refresh_sec_facts=refresh_us_sec_companyfacts,
        refresh_company_profile=refresh_us_company_profile_from_alphavantage,
        refresh_corporate_actions=refresh_us_corporate_actions_from_alphavantage,
    )


@exchange_calendar_read_scope()
def _get_us_current_quote_overlays(*, symbols: tuple[str, ...], db: Session, now: datetime) -> dict[str, dict]:
    quotes = USIntradayMarketPlatform(db).read_quotes(symbols=symbols, now=now)
    overlays = {key: item for key, quote in quotes.items()
                if (item := _project_quote_overlay(quote, now)) is not None}
    if not overlays:
        return {}

    def close_reference(daily):
        symbol = daily.identity.instrument.symbol
        return _us_daily_close_reference(daily, now=now, quote_trade_date=overlays[symbol]["trade_date"])

    references = USDailyOhlcvPlatform(db).read_many(
        symbols=tuple(overlays), bars=30, now=now, to_date=expected_us_daily_price_date(now=now),
        project=close_reference,
    )
    for symbol, reference in references.items():
        overlays[symbol].update(
            previous_close=reference["prior_regular_close"],
            previous_close_trade_date=reference["prior_regular_close_trade_date"],
            previous_close_status=reference["prior_regular_close_status"],
        )
    return overlays


def _project_quote_overlay(platform_result, requested_at: datetime) -> dict | None:
    projection, source_status = _project_us_quote_temporal_contract(
        platform_result,
        now=requested_at,
    )
    quote = projection.get("quote")
    if projection.get("facts_usable") is not True or not isinstance(quote, dict):
        return None
    latest_price = watchlist_workflows._finite_float(quote.get("last_trade_price"))
    if latest_price is None:
        return None
    selected_session = projection.get("selected_session")

    try:
        quote_at = datetime.fromisoformat(str(quote.get("event_at") or projection.get("selected_event_at")).replace("Z", "+00:00"))
        if quote_at.utcoffset() is None or quote_at > requested_at:
            return None
    except ValueError:
        return None
    quote_date = quote_at.astimezone(US_MARKET_TIMEZONE).date()
    if quote.get("trade_date") is not None and str(quote["trade_date"]) != quote_date.isoformat():
        return None
    if selected_session != us_session_for_timestamp(quote_at).value:
        return None
    return {
        "time": quote.get("event_at") or projection.get("selected_event_at"),
        "session": selected_session,
        "close": float(latest_price),
        "trade_date": quote_date,
        "source": projection.get("selected_source"),
        "provider": projection.get("selected_provider"),
        "has_extended_hours": selected_session in {"pre_open", "post_close"},
        "selection_reason": projection.get("selection_reason"),
        "fallback_used": bool(projection.get("fallback_used")),
        "is_live": bool(
            source_status.get("is_live_window")
            and source_status.get("decision_usable")
        ),
        "limitations": list(projection.get("limitations") or ()),
    }


def get_us_watchlist_ranking(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    rank_by: str = "none",
    sort_order: str = "asc",
    use_current_quote: bool = False,
    use_intraday: bool = False,
    intraday_limit: int = 30,
    intraday_session_scope: str = "regular",
    evaluated_at: datetime | None = None,
) -> dict:
    return watchlist_workflows.get_us_watchlist_ranking(
        db,
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        rank_by=rank_by,
        sort_order=sort_order,
        use_current_quote=use_current_quote,
        use_intraday=use_intraday,
        intraday_limit=intraday_limit,
        intraday_session_scope=intraday_session_scope,
        evaluated_at=evaluated_at,
    )


def get_us_watchlist_technical_radar(
    db: Session,
    *,
    group_id: int,
    include_children: bool = True,
    enabled_only: bool = True,
    mode: str = "action",
    max_results: int = 30,
    calculation_limit: int = 100,
    use_intraday: bool = False,
    intraday_limit: int = 30,
    history_reader: Callable | None = None,
    evaluated_at: datetime | None = None,
) -> dict:
    ranking = get_us_watchlist_ranking(
        db=db,
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        rank_by="none",
        sort_order="asc",
        use_intraday=use_intraday,
        intraday_limit=intraday_limit,
        **({"evaluated_at": evaluated_at} if evaluated_at is not None else {}),
    )
    volume_dates = {
        symbol: _parse_us_row_trade_date(row.get("volume_trade_date"))
        for row in ranking.get("results", [])
        if (symbol := normalize_us_symbol(row.get("symbol")))
    }
    symbols = list(volume_dates)
    histories: dict[str, list[TechnicalRadarBar]] = {}
    reader = history_reader or _us_watchlist_workflow_dependencies().resolved_daily_batch_loader
    resolved_daily_by_symbol = reader(
        db=db,
        symbols=symbols,
        bars=calculation_limit,
        radar_volume_dates=volume_dates,
        **({"now": evaluated_at} if evaluated_at is not None else {}),
    )

    for symbol in symbols:
        resolved_daily = resolved_daily_by_symbol.get(symbol, {})
        history: list[TechnicalRadarBar] = []
        for bar in resolved_daily.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            trade_date = _parse_us_row_trade_date(bar.get("start_at"))
            open_price = watchlist_workflows._finite_float(bar.get("open_price"))
            high_price = watchlist_workflows._finite_float(bar.get("high_price"))
            low_price = watchlist_workflows._finite_float(bar.get("low_price"))
            close_price = watchlist_workflows._finite_float(bar.get("close_price"))
            volume_value = watchlist_workflows._finite_float(bar.get("volume"))
            if (
                trade_date is None
                or open_price is None
                or high_price is None
                or low_price is None
                or close_price is None
            ):
                continue
            history.append(
                TechnicalRadarBar(
                    trade_date=trade_date,
                    open=open_price,
                    high=high_price,
                    low=low_price,
                    close=close_price,
                    volume=(
                        int(volume_value)
                        if volume_value is not None and volume_value >= 0
                        else None
                    ),
                    volume_unit=bar.get("volume_unit"),
                    volume_source=bar.get("source"),
                )
            )
        histories[symbol] = history

    radar = build_technical_watchlist_radar(
        ranking=ranking,
        histories=histories,
        market="US",
        include_children=include_children,
        mode=mode,
        max_results=max_results,
    )
    radar["group_id"] = radar.get("group_id") or group_id
    return radar


def refresh_us_watchlist_daily_prices(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 12.0,
    progress_callback: ProgressCallback | None = None,
    explicit_operation: bool = False,
) -> dict:
    return watchlist_workflows.refresh_us_watchlist_daily_prices(
        db,
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        outputsize=outputsize,
        adjusted=adjusted,
        sleep_seconds=sleep_seconds,
        progress_callback=progress_callback,
        explicit_operation=explicit_operation,
    )


def refresh_us_watchlist_resources(
    db: Session,
    *,
    group_id: int | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    include_daily: bool = True,
    include_sec_facts: bool = True,
    include_profile: bool = True,
    include_actions: bool = False,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 12.0,
    progress_callback: ProgressCallback | None = None,
    checkpoint=None,
    resume_state: dict | None = None,
    symbols_filter: list[str] | None = None,
) -> dict:
    return watchlist_workflows.refresh_us_watchlist_resources(
        db,
        **({"symbols_filter": symbols_filter} if symbols_filter is not None else {}),
        dependencies=_us_watchlist_workflow_dependencies(),
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        include_daily=include_daily,
        include_sec_facts=include_sec_facts,
        include_profile=include_profile,
        include_actions=include_actions,
        outputsize=outputsize,
        adjusted=adjusted,
        sleep_seconds=sleep_seconds,
        progress_callback=progress_callback,
        checkpoint=checkpoint,
        resume_state=resume_state,
    )


def update_us_watchlist_item(
    db: Session,
    item_id: int,
    payload: USWatchlistItemUpdate,
) -> dict:
    item = get_us_watchlist_item(db, item_id)
    update_data = payload.model_dump(exclude_unset=True)

    if "group_id" in update_data:
        get_us_watchlist_group(db, update_data["group_id"])

    if "symbol" in update_data:
        stock = _ensure_us_stock_exists(db, update_data["symbol"])
        update_data["symbol"] = stock.symbol

    for key, value in update_data.items():
        setattr(item, key, value)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise USWatchlistDuplicateItemError(
            "Duplicate US symbol in the same watchlist group."
        ) from exc

    db.refresh(item)
    return _us_watchlist_item_to_dict(db, item)
