from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.db.models import StockMaster, StockProfile, SourceRegistry, RawFetchResult, TaiwanEtfProfile
from app.market.index_parsers import regular_stock_code
from app.market.trading_calendar import TAIWAN_TZ


TAIWAN_STOCK_MARKETS = ("TWSE", "TPEX")
TAIWAN_STOCK_INSTRUMENT_TYPE = "stock"


def effective_venue_departures(db, stocks, *, trade_date=None, available_at=None):
    cutoff = available_at or datetime.now(timezone.utc)
    events = effective_venue_departure_evidence(
        db, {s.stock_id: str(s.market or "").upper() for s in stocks},
        trade_date=trade_date or cutoff.astimezone(TAIWAN_TZ).date(), available_at=cutoff,
    )
    return {code: date.fromisoformat(proof["start_date"]) for code, proof in events.items()}


def effective_venue_departure_evidence(db, symbol_venues, *, trade_date, available_at):
    """Apply the same venue and subsequent-listing test to frozen and live scopes."""
    from app.market.tw_corporate_events import taiwan_delisting_evidence
    cutoff, day = available_at, trade_date
    events = taiwan_delisting_evidence(trade_date=day, available_at=cutoff)
    departed = {code: events[(venue, code)]["start_date"] for code, venue in symbol_venues.items()
                if (venue, code) in events}
    if not departed:
        return departed
    # A later, venue-matched official listing supersedes a previous departure.
    venues = symbol_venues
    profiles = (db.query(StockProfile.stock_id, StockProfile.market, StockProfile.listed_date,
                         StockProfile.report_date, RawFetchResult.parser_version, StockProfile.short_name)
        .join(RawFetchResult, RawFetchResult.id == StockProfile.raw_result_id)
        .join(SourceRegistry, SourceRegistry.id == StockProfile.source_id)
        .filter(StockProfile.stock_id.in_(departed), RawFetchResult.source_id == SourceRegistry.id,
                RawFetchResult.fetched_at <= cutoff, RawFetchResult.content_hash.is_not(None)))
    ambiguous = {}
    for code, market, listed, report, parser, short_name in profiles:
        expected_parser = "twse_company_profile." if venues[code] == "TWSE" else "tpex_company_profile."
        if ((parser or "").startswith(expected_parser) and str(market).upper() == venues[code] and report
                and ((listed and departed[code] < listed <= day and listed <= report)
                     or departed[code] < report <= day)):
            departed.pop(code)
        elif ((parser or "").startswith(expected_parser) and str(market).upper() == venues[code]
              and short_name and report and report > day and listed and listed <= day and departed[code] < day):
            ambiguous.setdefault(venues[code], {})[code] = short_name
    if ambiguous:
        from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
        reader = TaiwanOfficialDailyBarRepository(db)
        for venue, names in ambiguous.items():
            for code in reader.traded_listing_identities(venue, names, day, as_of=cutoff):
                departed.pop(code)
    result = {}
    for code, start in departed.items():
        venue = venues[code]
        lineage = events[(venue, code)]["lineage"]
        result[code] = {
            "reason": "OFFICIAL_VENUE_DELISTING", "symbol": code, "venue": venue,
            "trade_date": day.isoformat(), "start_date": start.isoformat(),
            "receipt_id": lineage.raw_receipt_id, "sha256": lineage.content_hash,
        }
    return result


def normalize_taiwan_markets(markets: Iterable[str] | None) -> tuple[str, ...]:
    normalized = tuple(
        dict.fromkeys(
            str(market or "").strip().upper()
            for market in (markets or TAIWAN_STOCK_MARKETS)
            if str(market or "").strip()
        )
    )
    unsupported = sorted(set(normalized) - set(TAIWAN_STOCK_MARKETS))
    if unsupported:
        raise ValueError(
            "Taiwan stock universe only supports markets: "
            + ", ".join(TAIWAN_STOCK_MARKETS)
        )
    return normalized


def list_taiwan_stock_universe(
    db: Session,
    *,
    markets: Iterable[str] | None = None,
    stock_ids: Iterable[str] | None = None,
    exclude_stock_ids: Iterable[str] | None = None,
    trade_date: date | None = None,
    available_at: datetime | None = None,
) -> list[StockMaster]:
    """Return active TWSE/TPEx ordinary stocks in stable stock-id order."""

    normalized_markets = normalize_taiwan_markets(markets)
    included = tuple(
        dict.fromkeys(
            str(stock_id or "").strip()
            for stock_id in (stock_ids or ())
            if str(stock_id or "").strip()
        )
    )
    excluded = tuple(
        dict.fromkeys(
            str(stock_id or "").strip()
            for stock_id in (exclude_stock_ids or ())
            if str(stock_id or "").strip()
        )
    )

    query = (
        db.query(StockMaster)
        .filter(StockMaster.is_active.is_(True))
        .filter(func.upper(StockMaster.market).in_(normalized_markets))
        .filter(
            func.lower(StockMaster.instrument_type)
            == TAIWAN_STOCK_INSTRUMENT_TYPE
        )
    )
    if included:
        query = query.filter(StockMaster.stock_id.in_(included))
    if excluded:
        query = query.filter(StockMaster.stock_id.notin_(excluded))
    stocks = [
        row for row in query.order_by(StockMaster.stock_id.asc()).all()
        if regular_stock_code(row.stock_id) is not None
    ]
    departed = effective_venue_departures(db, stocks, trade_date=trade_date, available_at=available_at)
    return [stock for stock in stocks if stock.stock_id not in departed]


def list_taiwan_stock_ids(
    db: Session,
    *,
    markets: Iterable[str] | None = None,
    stock_ids: Iterable[str] | None = None,
    exclude_stock_ids: Iterable[str] | None = None,
) -> list[str]:
    return [
        row.stock_id
        for row in list_taiwan_stock_universe(
            db,
            markets=markets,
            stock_ids=stock_ids,
            exclude_stock_ids=exclude_stock_ids,
        )
    ]


def list_taiwan_daily_collection_universe(
    db: Session, *, markets: Iterable[str] | None = None,
    trade_date: date | None = None,
) -> list[StockMaster]:
    """Daily collection includes ETFs; ordinary-stock research stays separate."""
    normalized = normalize_taiwan_markets(markets)
    query = (db.query(StockMaster)
            .filter(StockMaster.is_active.is_(True))
            .filter(func.upper(func.trim(StockMaster.market)).in_(normalized))
            .filter(func.lower(func.trim(StockMaster.instrument_type)).in_(("etf", "exchange_traded_fund", "fund"))))
    if trade_date is not None:
        query = query.outerjoin(TaiwanEtfProfile, (TaiwanEtfProfile.stock_id == StockMaster.stock_id)
                                & (func.upper(func.trim(TaiwanEtfProfile.market)) ==
                                   func.upper(func.trim(StockMaster.market)))).filter(
            or_(TaiwanEtfProfile.listed_date.is_(None), TaiwanEtfProfile.listed_date <= trade_date))
    stocks = list_taiwan_stock_universe(db, markets=normalized, trade_date=trade_date)
    return sorted((*stocks, *query.all()), key=lambda row: row.stock_id)
