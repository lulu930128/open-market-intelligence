"""Synchronize the US symbol catalog and perform opt-in symbol discovery."""
from __future__ import annotations

from datetime import datetime

import requests
from app.config import settings
from app.db.models import USStockMaster
from app.us_market import catalog_store
from app.us_market.catalog_store import (
    _apply_sec_company_data,
    get_us_stock,
    list_us_stocks,
    upsert_us_symbol_records,
)
from app.us_market.errors import (
    USMarketConfigurationError,
    USMarketDataFetchError,
    USStockNotFoundError,
)
from app.us_market.provider_settings import (
    _clean_setting,
    _require_sec_user_agent,
    _translate_us_provider_errors,
)
from app.us_market.providers.sec import fetch_sec_company_tickers_exchange_payload
from app.us_market.providers.yahoo import fetch_yahoo_chart_payload
from app.us_market.sources import (
    fetch_symbol_directories,
    normalize_us_symbol,
    parse_sec_company_tickers_exchange,
    parse_yahoo_symbol_record,
    sec_ticker_for_listing,
)
from app.us_market.trading_calendar import US_MARKET_TIMEZONE, previous_us_trading_day
from sqlalchemy import case, or_
from sqlalchemy.orm import Session


@_translate_us_provider_errors
def sync_us_symbol_master(
    db: Session,
    *,
    include_sec_company_data: bool = True,
    deactivate_missing: bool = False,
) -> dict:
    directory_evidence = {}
    records = fetch_symbol_directories(
        include_sec_company_data=include_sec_company_data,
        sec_user_agent=_require_sec_user_agent() if include_sec_company_data else settings.us_sec_user_agent,
        timeout_seconds=settings.us_market_http_timeout_seconds,
        **({"directory_evidence": directory_evidence, "minimum_directory_date": previous_us_trading_day(datetime.now(US_MARKET_TIMEZONE).date(), include_value=False)}
           if deactivate_missing else {}),
    )
    return upsert_us_symbol_records(
        db=db,
        records=records,
        deactivate_missing=deactivate_missing,
        **({"directory_evidence": directory_evidence} if directory_evidence else {}),
    )


@_translate_us_provider_errors
def sync_us_sec_company_data(db: Session) -> dict:
    from app.db.postgres_coordination import reserve_market_writes
    payload, _source_url = fetch_sec_company_tickers_exchange_payload(
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    sec_mapping = parse_sec_company_tickers_exchange(payload)

    updated_count = 0
    matched_tickers = set()
    reserve_market_writes(db, [catalog_store.DIRECTORY_WRITE_KEY])
    master = db.query(USStockMaster).populate_existing().filter(or_(
        USStockMaster.symbol.in_(sec_mapping), USStockMaster.symbol.like("%._"),
    ))
    for stock in master:
        ticker = sec_ticker_for_listing(stock, sec_mapping)
        if ticker is None:
            continue
        matched_tickers.add(ticker)
        if _apply_sec_company_data(stock, sec_mapping[ticker]):
            updated_count += 1

    db.commit()

    return {
        "status": "success",
        "scanned_count": len(sec_mapping),
        "created_count": 0,
        "updated_count": updated_count,
        "deactivated_count": 0,
        "missing_count": len(sec_mapping) - len(matched_tickers),
        "message": "US stock master SEC CIK data synced from SEC company tickers.",
    }


def _ensure_us_stock_cik(db: Session, *, symbol: str) -> USStockMaster:
    from app.db.postgres_coordination import reserve_market_writes
    stock = get_us_stock(db, symbol=symbol)
    if _clean_setting(stock.cik):
        return stock

    payload, _source_url = fetch_sec_company_tickers_exchange_payload(
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    sec_mapping = parse_sec_company_tickers_exchange(payload)
    reserve_market_writes(db, [catalog_store.DIRECTORY_WRITE_KEY])
    db.refresh(stock)
    sec_item = sec_mapping.get(sec_ticker_for_listing(stock, sec_mapping))
    if sec_item is None or not _clean_setting(sec_item.get("cik")):
        raise USMarketConfigurationError(
            f"US symbol='{stock.symbol}' has no SEC CIK in SEC company ticker data."
        )

    if _apply_sec_company_data(stock, sec_item):
        db.commit()
        db.refresh(stock)

    return stock


def search_us_stocks(
    db: Session,
    *,
    keyword: str,
    limit: int = 50,
    discover_missing_exact_symbol: bool = False,
) -> list[USStockMaster]:
    keyword = keyword.strip()
    if not keyword:
        return list_us_stocks(db, is_active=True, limit=limit)

    normalized_keyword = normalize_us_symbol(keyword)
    pattern = f"%{keyword}%"
    symbol_prefix_pattern = f"{normalized_keyword}%"
    ranking = case(
        (USStockMaster.symbol == normalized_keyword, 0),
        (USStockMaster.symbol.ilike(symbol_prefix_pattern), 1),
        (USStockMaster.security_name.ilike(pattern), 2),
        (USStockMaster.sec_company_name.ilike(pattern), 3),
        else_=4,
    )

    results = (
        db.query(USStockMaster)
        .filter(
            or_(
                USStockMaster.symbol == normalized_keyword,
                USStockMaster.symbol.ilike(pattern),
                USStockMaster.security_name.ilike(pattern),
                USStockMaster.sec_company_name.ilike(pattern),
                USStockMaster.exchange.ilike(pattern),
                USStockMaster.asset_type.ilike(pattern),
            )
        )
        .order_by(ranking.asc(), USStockMaster.symbol.asc())
        .limit(limit)
        .all()
    )
    has_exact_match = any(stock.symbol == normalized_keyword for stock in results)

    if discover_missing_exact_symbol and normalized_keyword and not has_exact_match:
        is_exact_symbol_lookup = keyword.upper() == normalized_keyword
        if is_exact_symbol_lookup:
            try:
                discovered = ensure_us_stock_master(db=db, symbol=normalized_keyword)
            except USStockNotFoundError:
                return results

            return [
                discovered,
                *[stock for stock in results if stock.symbol != discovered.symbol],
            ][:limit]

    return results


def discover_us_stock_master_from_yahoo_chart(db: Session, *, symbol: str) -> USStockMaster:
    normalized_symbol = normalize_us_symbol(symbol)
    if not normalized_symbol:
        raise USStockNotFoundError("US symbol is required.")

    payload, _source_url = fetch_yahoo_chart_payload(
        symbol=normalized_symbol,
        range_value="5d",
        interval="1d",
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    record = parse_yahoo_symbol_record(payload, symbol=normalized_symbol)
    upsert_us_symbol_records(db=db, records=[record])
    return get_us_stock(db=db, symbol=record.symbol)


def ensure_us_stock_master(db: Session, *, symbol: str) -> USStockMaster:
    normalized_symbol = normalize_us_symbol(symbol)
    try:
        return get_us_stock(db=db, symbol=normalized_symbol)
    except USStockNotFoundError:
        pass

    try:
        return discover_us_stock_master_from_yahoo_chart(db=db, symbol=normalized_symbol)
    except (requests.RequestException, USMarketDataFetchError) as exc:
        raise USStockNotFoundError(
            f"US symbol='{normalized_symbol}' not found in us_stock_master and Yahoo discovery failed: {exc}"
        ) from exc
