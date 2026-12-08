import time
from datetime import date, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.utils.backfill_checkpoint import BackfillContextChanged, BackfillProgress

from app.db.models import (
    InstitutionalTradeDaily,
    MarginTradingDaily,
    MarketDailyPrice,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
)
from app.market.backfill import backfill_tpex_trading_stock, backfill_twse_stock_day
from app.market.trading_calendar import taiwan_today
from app.pipelines.fetch_pipeline import refresh_source
from app.parsers.tpex_institutional_trade import TPEX_DAILY_SHARES_VERSION


SUPPORTED_PARSER_MODELS = {
    "twse_institutional_trade": InstitutionalTradeDaily,
    "tpex_institutional_trade": InstitutionalTradeDaily,
    "twse_margin_trading": MarginTradingDaily,
    "tpex_margin_trading": MarginTradingDaily,
}

DEFAULT_CATEGORIES = ("institutional_trade", "margin_trading")
MARKET_CATEGORY_PARSER_TYPES = {
    "TWSE": {
        "institutional_trade": ("twse_institutional_trade",),
        "margin_trading": ("twse_margin_trading",),
    },
    "TPEX": {
        "institutional_trade": ("tpex_institutional_trade",),
        "margin_trading": ("tpex_margin_trading",),
    },
}


def _taiwan_today() -> date:
    return taiwan_today()


def _normalize_categories(categories: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not categories:
        return DEFAULT_CATEGORIES

    normalized = tuple(dict.fromkeys(item.strip() for item in categories if item.strip()))
    invalid = [item for item in normalized if item not in DEFAULT_CATEGORIES]

    if invalid:
        raise ValueError(f"Unsupported daily metric categories: {', '.join(invalid)}.")

    return normalized


def _list_metric_sources(
    db: Session,
    categories: tuple[str, ...],
    parser_types: tuple[str, ...] | None = None,
) -> list[SourceRegistry]:
    query = (
        db.query(SourceRegistry)
        .filter(SourceRegistry.enabled.is_(True))
        .filter(SourceRegistry.category.in_(categories))
        .filter(SourceRegistry.parser_type.in_(SUPPORTED_PARSER_MODELS.keys()))
    )

    if parser_types is not None:
        query = query.filter(SourceRegistry.parser_type.in_(parser_types))

    return query.order_by(SourceRegistry.priority.asc(), SourceRegistry.id.asc()).all()


def _metric_model_for_source(source: SourceRegistry):
    if source.parser_type not in SUPPORTED_PARSER_MODELS:
        raise ValueError(f"Source id={source.id} parser_type='{source.parser_type}' is unsupported.")

    return SUPPORTED_PARSER_MODELS[source.parser_type]


def _latest_market_trade_date(
    db: Session,
    to_date: date | None,
    include_today: bool,
) -> date | None:
    query = db.query(func.max(MarketDailyPrice.trade_date))

    if to_date is not None:
        query = query.filter(MarketDailyPrice.trade_date <= to_date)

    if not include_today:
        query = query.filter(MarketDailyPrice.trade_date < _taiwan_today())

    return query.scalar()


def _market_trade_dates(
    db: Session,
    start_date: date,
    end_date: date,
) -> list[date]:
    rows = (
        db.query(MarketDailyPrice.trade_date)
        .filter(MarketDailyPrice.trade_date >= start_date)
        .filter(MarketDailyPrice.trade_date <= end_date)
        .distinct()
        .order_by(MarketDailyPrice.trade_date.asc())
        .all()
    )

    return [row.trade_date for row in rows]


def _stock_market_trade_dates(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: date,
) -> list[date]:
    rows = (
        db.query(MarketDailyPrice.trade_date)
        .filter(MarketDailyPrice.stock_id == stock_id)
        .filter(MarketDailyPrice.trade_date >= start_date)
        .filter(MarketDailyPrice.trade_date <= end_date)
        .distinct()
        .order_by(MarketDailyPrice.trade_date.asc())
        .all()
    )

    return [row.trade_date for row in rows]


def _ensure_stock_market_trade_dates(
    db: Session,
    stock: StockMaster,
    start_date: date,
    end_date: date,
    sleep_seconds: float,
) -> dict:
    existing_dates = _stock_market_trade_dates(
        db=db,
        stock_id=stock.stock_id,
        start_date=start_date,
        end_date=end_date,
    )

    if existing_dates:
        return {
            "status": "skipped_existing",
            "message": "Stock market daily prices already provide trade dates.",
            "stock_id": stock.stock_id,
            "market": stock.market,
            "start_date": start_date,
            "end_date": end_date,
            "trade_dates": existing_dates,
            "trade_date_count": len(existing_dates),
        }

    market = stock.market.upper() if stock.market else None
    backfill_sleep_seconds = max(sleep_seconds, 0.2)

    if market == "TWSE":
        result = backfill_twse_stock_day(
            db=db,
            stock_id=stock.stock_id,
            start_date=start_date,
            end_date=end_date,
            sleep_seconds=backfill_sleep_seconds,
            skip_existing_months=True,
        )
    elif market == "TPEX":
        result = backfill_tpex_trading_stock(
            db=db,
            stock_id=stock.stock_id,
            start_date=start_date,
            end_date=end_date,
            sleep_seconds=backfill_sleep_seconds,
            skip_existing_months=True,
        )
    else:
        return {
            "status": "skipped",
            "message": f"Market daily price backfill is not configured for market='{market}'.",
            "stock_id": stock.stock_id,
            "market": market,
            "start_date": start_date,
            "end_date": end_date,
            "trade_dates": [],
            "trade_date_count": 0,
        }

    trade_dates = _stock_market_trade_dates(
        db=db,
        stock_id=stock.stock_id,
        start_date=start_date,
        end_date=end_date,
    )

    return {
        "status": result.get("status"),
        "message": result.get("message"),
        "stock_id": stock.stock_id,
        "market": stock.market,
        "start_date": start_date,
        "end_date": end_date,
        "trade_dates": trade_dates,
        "trade_date_count": len(trade_dates),
        "result": result,
    }


def _source_has_date_rows(
    db: Session,
    source: SourceRegistry,
    trade_date: date,
    *, require_tpex_shares: bool = False,
) -> bool:
    model = _metric_model_for_source(source)
    query = db.query(model.id).filter(model.trade_date == trade_date)
    if require_tpex_shares and source.parser_type == "tpex_institutional_trade":
        query = query.join(RawFetchResult, RawFetchResult.id == model.raw_result_id).filter(
            RawFetchResult.source_id == source.id, RawFetchResult.parser_version == TPEX_DAILY_SHARES_VERSION)
    else:
        query = query.filter(model.source_id == source.id)
    return query.first() is not None


def _source_row_count(
    db: Session,
    source: SourceRegistry,
    trade_date: date,
) -> int:
    model = _metric_model_for_source(source)

    return (
        db.query(func.count(model.id))
        .filter(model.source_id == source.id)
        .filter(model.trade_date == trade_date)
        .scalar()
        or 0
    )


def _latest_source_trade_date(db: Session, source: SourceRegistry) -> date | None:
    model = _metric_model_for_source(source)

    return (
        db.query(func.max(model.trade_date))
        .filter(model.source_id == source.id)
        .scalar()
    )


def evaluate_daily_metrics_postcondition(
    db: Session,
    *,
    categories: list[str] | tuple[str, ...] | None,
    expected_trade_date: date,
) -> dict:
    """Evaluate whether every enabled required source reached the expected date."""

    normalized_categories = _normalize_categories(categories)
    sources = _list_metric_sources(db=db, categories=normalized_categories)
    source_outcomes: list[dict] = []
    satisfied_count = 0

    for source in sources:
        observed_max_trade_date = _latest_source_trade_date(db, source)
        satisfied = bool(
            observed_max_trade_date is not None
            and observed_max_trade_date >= expected_trade_date
        )
        satisfied_count += int(satisfied)
        source_outcomes.append(
            {
                "source_id": source.id,
                "source_name": source.source_name,
                "category": source.category,
                "parser_type": source.parser_type,
                "expected_trade_date": expected_trade_date,
                "observed_max_trade_date": observed_max_trade_date,
                "satisfied": satisfied,
                "last_success_at": source.last_success_at,
                "last_error_at": source.last_error_at,
                "last_error_message": source.last_error_message,
            }
        )

    required_count = len(source_outcomes)
    postcondition_met = required_count > 0 and satisfied_count == required_count
    if postcondition_met:
        status = "satisfied"
    elif satisfied_count > 0:
        status = "partial"
    else:
        status = "failed"

    observed_dates = [
        item["observed_max_trade_date"]
        for item in source_outcomes
        if item["observed_max_trade_date"] is not None
    ]
    return {
        "status": status,
        "postcondition_met": postcondition_met,
        "expected_trade_date": expected_trade_date,
        "observed_max_trade_date": max(observed_dates) if observed_dates else None,
        "required_source_count": required_count,
        "satisfied_source_count": satisfied_count,
        "coverage_ratio": (
            round(satisfied_count / required_count, 6) if required_count else 0.0
        ),
        "missing_source_ids": [
            item["source_id"] for item in source_outcomes if not item["satisfied"]
        ],
        "sources": source_outcomes,
    }


def _default_start_date(
    db: Session,
    sources: list[SourceRegistry],
    end_date: date,
    lookback_days: int,
) -> date:
    latest_dates = [
        latest_date
        for source in sources
        if (latest_date := _latest_source_trade_date(db, source)) is not None
    ]

    if latest_dates:
        return min(latest_dates) + timedelta(days=1)

    return end_date - timedelta(days=lookback_days)


def ensure_daily_metrics(
    db: Session,
    start_date: date,
    end_date: date,
    categories: list[str] | tuple[str, ...] | None = None,
    sleep_seconds: float = 0.2,
    skip_existing: bool = True,
    parser_types: list[str] | tuple[str, ...] | None = None,
    required_trade_dates: list[date] | tuple[date, ...] | None = None,
    checkpoint=None, resume_state: dict | None = None, require_tpex_shares: bool = False,
) -> dict:
    if end_date < start_date:
        raise ValueError("end_date must be greater than or equal to start_date.")

    normalized_categories = _normalize_categories(categories)
    normalized_parser_types = (
        tuple(dict.fromkeys(item.strip() for item in parser_types if item.strip()))
        if parser_types
        else None
    )
    sources = _list_metric_sources(
        db=db,
        categories=normalized_categories,
        parser_types=normalized_parser_types,
    )
    trade_dates = _market_trade_dates(db=db, start_date=start_date, end_date=end_date)
    if required_trade_dates:
        trade_dates = sorted(
            {
                *trade_dates,
                *(
                    item
                    for item in required_trade_dates
                    if start_date <= item <= end_date
                ),
            }
        )

    if not sources:
        if resume_state is not None:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        return {
            "status": "skipped",
            "message": "No enabled daily metric sources found.",
            "categories": list(normalized_categories),
            "parser_types": list(normalized_parser_types or []),
            "start_date": start_date,
            "end_date": end_date,
            "trade_dates": [],
            "requested_count": 0,
            "fetched_count": 0,
            "skipped_existing_count": 0,
            "error_count": 0,
            "inserted_count": 0,
            "results": [],
        }

    state = BackfillProgress(
        owner="daily_metric_source_date",
        identity=[start_date.isoformat(), end_date.isoformat(), list(normalized_categories), list(normalized_parser_types or [])],
        items=[f"{day.isoformat()}|{source.id}" for day in trade_dates for source in sources],
        counters=('metric_fetched_count', 'metric_skipped_existing_count', 'metric_error_count', 'metric_inserted_count'),
        checkpoint=checkpoint, resume_state=resume_state,
    )
    results = state.results
    item_index = 0
    for trade_date in trade_dates:
        for source in sources:
            item_index += 1
            if item_index <= state.completed:
                continue
            totals_before = state.totals.copy()
            if skip_existing and _source_has_date_rows(db, source, trade_date, require_tpex_shares=require_tpex_shares):
                row_count = _source_row_count(db=db, source=source, trade_date=trade_date)
                state.totals["metric_skipped_existing_count"] += 1
                results.append(
                    {
                        "trade_date": trade_date,
                        "source_id": source.id,
                        "source_name": source.source_name,
                        "category": source.category,
                        "parser_type": source.parser_type,
                        "status": "skipped_existing",
                        "fetch_status": None,
                        "parse_status": None,
                        "raw_result_id": None,
                        "inserted_count": 0,
                        "existing_row_count": row_count,
                        "message": f"Skipped because {row_count} rows already exist.",
                        "error_message": None,
                    }
                )
                if checkpoint is not None:
                    if db.new or db.dirty or db.deleted:
                        raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
                    db.rollback()  # Coverage reads only.
                state.advance()
                continue

            try:
                refresh_result = refresh_source(
                    db=db,
                    source_id=source.id,
                    trade_date=trade_date,
                )
                state.totals["metric_fetched_count"] += 1
                result_inserted_count = refresh_result.get("inserted_count") or 0
                state.totals["metric_inserted_count"] += result_inserted_count

                status = refresh_result.get("parse_status") or refresh_result.get("fetch_status")
                if status != "success":
                    state.totals["metric_error_count"] += 1

                results.append(
                    {
                        "trade_date": trade_date,
                        "source_id": source.id,
                        "source_name": source.source_name,
                        "category": source.category,
                        "parser_type": source.parser_type,
                        "status": status,
                        "fetch_status": refresh_result.get("fetch_status"),
                        "parse_status": refresh_result.get("parse_status"),
                        "raw_result_id": refresh_result.get("raw_result_id"),
                        "inserted_count": result_inserted_count,
                        "existing_row_count": None,
                        "message": refresh_result.get("message"),
                        "error_message": refresh_result.get("error_message"),
                    }
                )
            except Exception as exc:
                if checkpoint is not None:
                    db.rollback()  # Original refresh failed; never save its uncommitted work.
                    state.totals.update(totals_before)
                    state.checkpoint()
                state.totals["metric_error_count"] += 1
                results.append(
                    {
                        "trade_date": trade_date,
                        "source_id": source.id,
                        "source_name": source.source_name,
                        "category": source.category,
                        "parser_type": source.parser_type,
                        "status": "error",
                        "fetch_status": "error",
                        "parse_status": None,
                        "raw_result_id": None,
                        "inserted_count": 0,
                        "existing_row_count": None,
                        "message": "Daily metric refresh failed.",
                        "error_message": str(exc),
                    }
                )

            if checkpoint is not None:
                # refresh_source delegates business commits to fetch/parse owners;
                # its result projection opens only a subsequent read transaction.
                if db.new or db.dirty or db.deleted:
                    raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
                db.rollback()
            state.advance()

            if sleep_seconds > 0:
                time.sleep(sleep_seconds)

    requested_count = len(trade_dates) * len(sources)
    status = "success"

    if state.totals["metric_error_count"]:
        status = "partial_success" if state.totals["metric_inserted_count"] or state.totals["metric_skipped_existing_count"] else "error"

    return {
        "status": status,
        "message": "Daily metric ensure completed.",
        "categories": list(normalized_categories),
        "parser_types": list(normalized_parser_types or []),
        "start_date": start_date,
        "end_date": end_date,
        "trade_dates": trade_dates,
        "requested_count": requested_count,
        "fetched_count": state.totals["metric_fetched_count"],
        "skipped_existing_count": state.totals["metric_skipped_existing_count"],
        "error_count": state.totals["metric_error_count"],
        "inserted_count": state.totals["metric_inserted_count"],
        "results": results,
    }


def ensure_latest_daily_metrics(
    db: Session,
    categories: list[str] | tuple[str, ...] | None = None,
    to_date: date | None = None,
    lookback_days: int = 30,
    include_today: bool = False,
    sleep_seconds: float = 0.2,
    skip_existing: bool = True,
    expected_trade_date: date | None = None,
    checkpoint=None, resume_state: dict | None = None,
) -> dict:
    normalized_categories = _normalize_categories(categories)
    sources = _list_metric_sources(db=db, categories=normalized_categories)
    latest_trade_date = expected_trade_date or _latest_market_trade_date(
        db=db,
        to_date=to_date,
        include_today=include_today,
    )

    if latest_trade_date is None:
        if resume_state is not None:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        return {
            "status": "skipped",
            "message": "No market daily trade date is available for daily metric ensure.",
            "categories": list(normalized_categories),
            "start_date": None,
            "end_date": None,
            "trade_dates": [],
            "requested_count": 0,
            "fetched_count": 0,
            "skipped_existing_count": 0,
            "error_count": 0,
            "inserted_count": 0,
            "results": [],
        }

    start_date = _default_start_date(
        db=db,
        sources=sources,
        end_date=latest_trade_date,
        lookback_days=lookback_days,
    )

    if start_date > latest_trade_date:
        start_date = latest_trade_date

    if resume_state is not None:
        # This job's own commits advance _default_start_date. Retain the
        # original resolved request window, then compare its complete source /
        # date universe in ensure_daily_metrics. A changed release end is not
        # silently adopted by a continuation.
        try:
            saved_start, saved_end = (date.fromisoformat(value) for value in resume_state["identity"][:2])
        except (KeyError, TypeError, ValueError) as exc:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED") from exc
        if saved_end != latest_trade_date or saved_start > saved_end:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        start_date = saved_start

    result = ensure_daily_metrics(
        db=db,
        start_date=start_date,
        end_date=latest_trade_date,
        categories=normalized_categories,
        sleep_seconds=sleep_seconds,
        skip_existing=skip_existing,
        required_trade_dates=(expected_trade_date,) if expected_trade_date else None,
        **({"checkpoint": checkpoint, "resume_state": resume_state} if checkpoint else {}),
    )
    if expected_trade_date is not None:
        postcondition = evaluate_daily_metrics_postcondition(
            db,
            categories=normalized_categories,
            expected_trade_date=expected_trade_date,
        )
        result["expected_trade_date"] = expected_trade_date
        result["postcondition"] = postcondition
        result["postcondition_met"] = postcondition["postcondition_met"]
        result["observed_max_trade_date"] = postcondition["observed_max_trade_date"]
        if not postcondition["postcondition_met"]:
            result["status"] = (
                "partial_success"
                if postcondition["satisfied_source_count"] > 0
                else "error"
            )
            result["message"] = (
                "Daily metric ensure did not reach the required expected trade date."
            )
    return result


def ensure_stock_daily_metrics(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: date,
    categories: list[str] | tuple[str, ...] | None = None,
    sleep_seconds: float = 0.2,
    skip_existing: bool = True,
) -> dict:
    normalized_categories = _normalize_categories(categories)
    stock = db.query(StockMaster).filter(StockMaster.stock_id == stock_id).first()
    market = stock.market.upper() if stock and stock.market else None
    market_parser_types = MARKET_CATEGORY_PARSER_TYPES.get(market or "")

    if market_parser_types is None:
        return {
            "status": "skipped",
            "message": f"Daily metric ensure is not configured for stock_id='{stock_id}' market='{market}'.",
            "stock_id": stock_id,
            "market": market,
            "categories": list(normalized_categories),
            "parser_types": [],
            "start_date": start_date,
            "end_date": end_date,
            "trade_dates": [],
            "requested_count": 0,
            "fetched_count": 0,
            "skipped_existing_count": 0,
            "error_count": 0,
            "inserted_count": 0,
            "results": [],
        }

    parser_types = tuple(
        parser_type
        for category in normalized_categories
        for parser_type in market_parser_types.get(category, ())
    )
    market_daily_price_result = _ensure_stock_market_trade_dates(
        db=db,
        stock=stock,
        start_date=start_date,
        end_date=end_date,
        sleep_seconds=sleep_seconds,
    )
    require_shares = "tpex_institutional_trade" in parser_types
    result = ensure_daily_metrics(
        db=db,
        start_date=start_date,
        end_date=end_date,
        categories=normalized_categories,
        sleep_seconds=sleep_seconds,
        skip_existing=skip_existing,
        parser_types=parser_types,
        require_tpex_shares=require_shares,
    )
    result["stock_id"] = stock_id
    result["market"] = market
    result["market_daily_price"] = market_daily_price_result
    if require_shares:
        rows = (db.query(InstitutionalTradeDaily, RawFetchResult.parser_version, RawFetchResult.fetched_at)
                .join(SourceRegistry, SourceRegistry.id == InstitutionalTradeDaily.source_id)
                .join(RawFetchResult, RawFetchResult.id == InstitutionalTradeDaily.raw_result_id)
                .filter(SourceRegistry.parser_type == "tpex_institutional_trade", InstitutionalTradeDaily.stock_id == stock_id,
                        InstitutionalTradeDaily.trade_date.between(start_date, end_date)).all())
        observed = {row.trade_date: (row, version, stamp) for row, version, stamp in rows}
        readback = []
        for day in result.get("trade_dates", ()):
            row, version, stamp = observed.get(day, (None, None, None))
            # Legacy rankings never carry aggregate dealer buy/sell in shares.
            exact = version == TPEX_DAILY_SHARES_VERSION and row.dealer_buy is not None and row.dealer_sell is not None
            received = stamp.replace(tzinfo=timezone.utc) if stamp and stamp.tzinfo is None else stamp
            visible = max(row.created_at, row.updated_at) if row else None
            if visible and visible.tzinfo is None:
                visible = visible.replace(tzinfo=timezone.utc)
            readback.append({
                "trade_date": day.isoformat(), "status": "qualified" if exact else "unknown",
                "reason": None if exact else "TPEX_INSTITUTIONAL_EXACT_SYMBOL_NOT_VERIFIED",
                "raw_result_id": row.raw_result_id if row else None,
                "received_at": received.isoformat() if received else None,
                "canonical_available_at": visible.isoformat() if visible else None,
                "foreign_net_shares": row.foreign_investor_net if exact else None,
                "trust_net_shares": row.investment_trust_net if exact else None,
            })
        result["institutional_share_readback"] = readback
        result["institutional_share_postcondition_met"] = all(item["status"] == "qualified" for item in readback) if readback else None
        if result["status"] == "success" and result["institutional_share_postcondition_met"] is False:
            result["status"] = "partial_success"

    return result


__all__ = [
    "ensure_daily_metrics",
    "ensure_latest_daily_metrics",
    "ensure_stock_daily_metrics",
]
