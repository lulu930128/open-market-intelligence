"""TW session windows, frozen listing eligibility and EOD coverage inputs."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Callable

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models import MarketDailyPrice, StockMaster
from app.market.taiwan_rules import (
    TAIWAN_DAILY_PRICE_RELEASE_TIME,
    expected_daily_price_date,
)
from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day
from app.market.tw_universe import list_taiwan_stock_universe
from app.market_data.eod_coverage import (
    TW_DATASET_ID, TW_SCOPE_KEY, CoverageComputation, IneligibleUniverseMember,
    UniverseMember, _classify_symbols, _universe_hash, normalize_coverage_market,
)

TaiwanDailyQualifier = Callable[..., dict[str, Any]]


def taiwan_bulk_eod_refresh_window(
    *,
    expected_trade_date: date,
    now: datetime | None = None,
) -> tuple[bool, datetime | None, str]:
    local_now = now or datetime.now(TAIWAN_TZ)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=TAIWAN_TZ)
    else:
        local_now = local_now.astimezone(TAIWAN_TZ)
    latest_expected = expected_daily_price_date(now=local_now)
    if not is_taiwan_trading_day(expected_trade_date):
        return False, None, "requested_date_is_not_trading_session"
    if (expected_trade_date == local_now.date()
        and expected_trade_date == expected_daily_price_date(now=local_now, allow_early_regular=True)
        and local_now < datetime.combine(expected_trade_date, TAIWAN_DAILY_PRICE_RELEASE_TIME, tzinfo=TAIWAN_TZ)):
        return True, None, "early_regular_research_opportunity"
    release_at = datetime.combine(
        local_now.date(),
        TAIWAN_DAILY_PRICE_RELEASE_TIME,
        tzinfo=TAIWAN_TZ,
    )
    if expected_trade_date > latest_expected:
        if (
            expected_trade_date == local_now.date()
            and is_taiwan_trading_day(local_now.date())
        ):
            return (
                False,
                release_at.astimezone(timezone.utc),
                "current_trading_session_not_finalized",
            )
        return False, None, "requested_date_is_not_released"
    if not is_taiwan_trading_day(local_now.date()):
        return True, None, "closed_day_latest_bulk_snapshot"
    if expected_trade_date < local_now.date():
        return True, None, "released_historical_session"
    if local_now >= release_at and expected_trade_date == local_now.date():
        return True, None, "post_release_latest_bulk_snapshot"
    return (
        False,
        release_at.astimezone(timezone.utc),
        "current_trading_session_not_finalized",
    )


def _tw_universe(db: Session, trade_date: date | None = None) -> tuple[UniverseMember, ...]:
    return tuple(
        UniverseMember(symbol=row.stock_id, venue=str(row.market or "").upper())
        for row in list_taiwan_stock_universe(db, trade_date=trade_date)
    )


def _tw_ineligible_universe(
    db: Session,
) -> tuple[IneligibleUniverseMember, ...]:
    rows = (
        db.query(StockMaster)
        .filter(StockMaster.is_active.is_(True))
        .filter(func.upper(StockMaster.market).in_(("TWSE", "TPEX")))
        .filter(func.lower(StockMaster.instrument_type) != "stock")
        .order_by(StockMaster.stock_id.asc())
        .all()
    )
    return tuple(
        IneligibleUniverseMember(
            symbol=row.stock_id,
            venue=str(row.market or "").upper(),
            instrument_type=str(row.instrument_type or "unknown"),
            reason="outside_active_ordinary_stock_dataset_scope",
        )
        for row in rows
    )


def build_eod_universe(db: Session, market: str, *, trade_date: date | None = None) -> tuple[UniverseMember, ...]:
    if normalize_coverage_market(market) != "TW":
        raise ValueError("US universe ownership is outside Shared EOD lifecycle")
    return _tw_universe(db, trade_date)


def compute_taiwan_eod_coverage(
    db: Session, *, expected: date, taiwan_daily_qualifier: TaiwanDailyQualifier,
    include_published: bool = False,
) -> CoverageComputation:
    members = build_eod_universe(db, "TW", trade_date=expected)
    symbols = {member.symbol for member in members}
    qualification = taiwan_daily_qualifier(db, trade_date=expected,
        **({"include_published": True} if include_published else {}))
    dispositions = qualification.get("collection_dispositions", {})
    etf_scope = qualification.get("etf_scope")
    etf_coverage = None
    if etf_scope is not None:
        etf_members = tuple(UniverseMember(**item) for item in etf_scope["members"])
        etf_latest = etf_scope["latest_by_symbol"]
        etf_current, etf_partial, etf_stale, etf_missing = _classify_symbols(
            members=etf_members, latest_by_symbol=etf_latest,
            usable_expected_symbols=set(etf_scope["qualified_symbols"]), expected_trade_date=expected)
        etf_coverage = CoverageComputation(market="TW", dataset_id=TW_DATASET_ID,
            scope_key="twse_tpex_active_etfs", universe_source="stock_master.active.TWSE_TPEX.etf",
            expected_trade_date=expected, latest_data_date=max(etf_latest.values(), default=None),
            universe_hash=_universe_hash(etf_members), members=etf_members,
            current_symbols=etf_current, partial_symbols=etf_partial, stale_symbols=etf_stale, missing_symbols=etf_missing,
            collection_dispositions={m.symbol: dispositions[m.symbol] for m in etf_members if m.symbol in dispositions},
            qualification_reasons={s: tuple(r) for s,r in etf_scope["rejection_reasons"].items()})
    published_breadth = qualification.get("published_breadth", {})
    provider_diagnostics = tuple(qualification.get("provider_diagnostics", ()))
    usable_expected_symbols = set(qualification["qualified_symbols"]) & set(symbols)
    qualification_reasons = {
        symbol: tuple(reasons) for symbol, reasons in qualification["rejection_reasons"].items()
        if symbol in symbols and symbol not in usable_expected_symbols
    }
    latest_by_symbol = {
        str(symbol): latest
        for symbol, latest in (
            db.query(MarketDailyPrice.stock_id, func.max(MarketDailyPrice.trade_date))
            .filter(MarketDailyPrice.stock_id.in_(symbols))
            .filter(MarketDailyPrice.trade_date <= expected)
            .group_by(MarketDailyPrice.stock_id)
            .all()
        )
        if latest is not None
    }
    current, partial, stale, missing = _classify_symbols(
        members=members,
        latest_by_symbol=latest_by_symbol,
        usable_expected_symbols=usable_expected_symbols,
        expected_trade_date=expected,
    )
    return CoverageComputation(
        market="TW",
        dataset_id=TW_DATASET_ID,
        scope_key=TW_SCOPE_KEY,
        universe_source="stock_master.active.TWSE_TPEX.ordinary_stock",
        expected_trade_date=expected,
        latest_data_date=max(latest_by_symbol.values(), default=None),
        universe_hash=_universe_hash(members),
        members=members,
        current_symbols=current,
        collection_dispositions={m.symbol: dispositions[m.symbol] for m in members if m.symbol in dispositions},
        odd_lot_lanes_due=qualification.get("odd_lot_lanes_due", {}),
        etf_unit_venues_due=tuple(qualification.get("etf_unit_venues_due", ())),
        etf_turnover_pending=qualification.get("etf_turnover_pending", {}),
        tpex_status_due=bool(qualification.get("tpex_status_due")),
        twse_status_due=tuple(qualification.get("twse_status_due", ())),
        qualification_reasons=qualification_reasons,
        provider_diagnostics=provider_diagnostics,
        monthly_repair_symbols=tuple(qualification.get("monthly_repair_symbols", ())),
        exhausted_official_reports=qualification.get("exhausted_official_reports", {}),
        published_breadth=published_breadth,
        etf_coverage=etf_coverage,
        partial_symbols=partial,
        stale_symbols=stale,
        missing_symbols=missing,
        ineligible_members=_tw_ineligible_universe(db),
    )
