import json
import time
from calendar import monthrange
from datetime import date, datetime, time as day_time, timedelta, timezone

from sqlalchemy.orm import Session

from app.utils.backfill_checkpoint import BackfillContextChanged, BackfillProgress

from app.db.models import (
    DataQualityCheck,
    FetchLog,
    MarketDailyPrice,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
    utc_now,
)
from app.parsers.twse_stock_day import (
    parse_twse_stock_day_raw,
    validate_twse_stock_day_payload,
)
from app.parsers.twse_common import parse_float, parse_int
from app.market.trading_calendar import (
    is_taiwan_trading_day,
    previous_taiwan_trading_day,
    taiwan_today,
)
from app.market.taiwan_rules import expected_daily_price_date
from app.http_client import get as http_get, post as http_post
from app.observability.provider_http import retry_after_seconds
from app.sources.defaults import (
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
)
from app.utils.hash import sha256_text


TWSE_STOCK_DAY_URL = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"
TPEX_TRADING_STOCK_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"
MAX_MISSING_ONLY_FETCH_MONTHS = 64


def _official_daily_backfill_window(
    *,
    start_date: date,
    end_date: date,
) -> tuple[date | None, bool]:
    """Cap canonical daily persistence at the latest released Taiwan session."""
    released_end_date = expected_daily_price_date()
    if start_date > released_end_date:
        return None, True
    effective_end_date = min(end_date, released_end_date)
    return effective_end_date, effective_end_date != end_date


def _unreleased_daily_backfill_result(
    *,
    stock_id: str,
    start_date: date,
    end_date: date,
) -> dict:
    from app.market.taiwan_rules import taiwan_daily_price_release_at

    return {
        "stock_id": stock_id,
        "stock_name": None,
        "source_id": None,
        "start_date": start_date,
        "end_date": end_date,
        "effective_end_date": None,
        "release_limited": True,
        "requested_month_count": 0,
        "fetched_month_count": 0,
        "skipped_existing_month_count": 0,
        "parsed_count": 0,
        "inserted_count": 0,
        "skipped_count": 0,
        "status": "skipped_unreleased",
        "retry_at": taiwan_daily_price_release_at(start_date).isoformat(),
        "external_call_count": 0,
        "message": (
            "Taiwan official daily backfill skipped because the requested range "
            "has not reached the canonical release window."
        ),
        "months": [],
    }


def _month_starts(start_date: date, end_date: date) -> list[date]:
    months: list[date] = []

    current = date(start_date.year, start_date.month, 1)

    while current <= end_date:
        months.append(current)

        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)

    return months


def _month_end(month_start: date) -> date:
    last_day = monthrange(month_start.year, month_start.month)[1]
    return date(month_start.year, month_start.month, last_day)


def _get_stock_name(db: Session, stock_id: str) -> str | None:
    stock = db.query(StockMaster).filter(StockMaster.stock_id == stock_id).first()

    if stock:
        return stock.stock_name

    latest_market_row = (
        db.query(MarketDailyPrice)
        .filter(MarketDailyPrice.stock_id == stock_id)
        .order_by(MarketDailyPrice.trade_date.desc())
        .first()
    )

    if latest_market_row:
        return latest_market_row.stock_name

    return None


def _get_source(
    db: Session,
    source_id: int | None,
    fallback_source_name: str,
) -> SourceRegistry:
    query = db.query(SourceRegistry)

    if source_id is not None:
        source = query.filter(SourceRegistry.id == source_id).first()

        if source is None:
            raise ValueError(f"Source id={source_id} not found.")

        return source

    source = query.filter(SourceRegistry.source_name == fallback_source_name).first()

    if source is None:
        raise ValueError(f"Source name='{fallback_source_name}' not found.")

    return source


def _build_twse_stock_day_url(stock_id: str, month_start: date) -> str:
    date_param = month_start.strftime("%Y%m%d")

    return (
        f"{TWSE_STOCK_DAY_URL}"
        f"?response=json"
        f"&date={date_param}"
        f"&stockNo={stock_id}"
    )


def _build_tpex_trading_stock_url(stock_id: str, month_start: date) -> str:
    date_param = month_start.strftime("%Y%m%d")

    return (
        f"{TPEX_TRADING_STOCK_URL}"
        f"?response=json"
        f"&code={stock_id}"
        f"&date={date_param}"
    )


def _existing_market_row_stats(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: date,
) -> tuple[int, date | None]:
    rows = (
        db.query(MarketDailyPrice.trade_date)
        .filter(MarketDailyPrice.stock_id == stock_id)
        .filter(MarketDailyPrice.trade_date >= start_date)
        .filter(MarketDailyPrice.trade_date <= end_date)
        .filter(MarketDailyPrice.open_price > 0)
        .filter(MarketDailyPrice.high_price > 0)
        .filter(MarketDailyPrice.low_price > 0)
        .filter(MarketDailyPrice.close_price > 0)
        .filter(MarketDailyPrice.high_price >= MarketDailyPrice.open_price)
        .filter(MarketDailyPrice.high_price >= MarketDailyPrice.close_price)
        .filter(MarketDailyPrice.low_price <= MarketDailyPrice.open_price)
        .filter(MarketDailyPrice.low_price <= MarketDailyPrice.close_price)
        .all()
    )
    dates = {row.trade_date for row in rows if is_taiwan_trading_day(row.trade_date)}

    return len(dates), max(dates) if dates else None


def _trading_day_count(start_date: date, end_date: date) -> int:
    if end_date < start_date:
        return 0

    count = 0
    current = start_date

    while current <= end_date:
        if is_taiwan_trading_day(current):
            count += 1

        current += timedelta(days=1)

    return count


def _minimum_existing_rows_for_skip(
    expected_trading_day_count: int,
    *,
    is_closed_historical_month: bool,
) -> int:
    if expected_trading_day_count <= 0:
        return 0

    # A completed calendar month does not prove complete price history.
    return expected_trading_day_count


def _should_skip_existing_month(
    existing_count: int,
    latest_existing_date: date | None,
    effective_start: date,
    effective_end: date,
    month_end: date,
    today: date | None = None,
) -> bool:
    if existing_count <= 0 or latest_existing_date is None:
        return False

    local_today = today or taiwan_today()
    expected_latest_date = previous_taiwan_trading_day(
        effective_end,
        include_value=True,
    )

    if latest_existing_date < expected_latest_date:
        return False

    expected_trading_day_count = _trading_day_count(effective_start, effective_end)
    is_closed_historical_month = month_end < local_today
    minimum_existing_count = _minimum_existing_rows_for_skip(
        expected_trading_day_count,
        is_closed_historical_month=is_closed_historical_month,
    )

    if existing_count >= minimum_existing_count:
        return True

    return False


def _parse_roc_date(value: str | None) -> date | None:
    if not value:
        return None

    parts = value.replace(".", "/").replace("-", "/").split("/")

    if len(parts) != 3:
        return None

    try:
        year = int(parts[0]) + 1911
        month = int(parts[1])
        day = int(parts[2])
        return date(year, month, day)
    except ValueError:
        return None


def _row_values(row) -> list:
    if isinstance(row, dict):
        value = row.get("value")
        if isinstance(value, list):
            return value

    if isinstance(row, list):
        return row

    return []


def _parse_tpex_trading_stock_raw(
    raw_text: str,
    stock_id: str,
    stock_name: str | None,
    source_id: int,
    raw_result_id: int,
    start_date: date,
    end_date: date,
) -> tuple[list[dict], int]:
    payload = json.loads(raw_text)
    tables = payload.get("tables") or []
    table = tables[0] if tables else {}
    rows = table.get("data") or []

    parsed_rows: list[dict] = []
    skipped_count = 0

    for row in rows:
        values = _row_values(row)

        if len(values) < 9:
            skipped_count += 1
            continue

        trade_date = _parse_roc_date(str(values[0]))

        if trade_date is None or trade_date < start_date or trade_date > end_date:
            skipped_count += 1
            continue

        trade_volume = parse_int(values[1])
        trade_value = parse_int(values[2])

        parsed_rows.append(
            {
                "source_id": source_id,
                "raw_result_id": raw_result_id,
                "trade_date": trade_date,
                "stock_id": stock_id,
                "stock_name": stock_name,
                "trade_volume": trade_volume * 1000 if trade_volume is not None else None,
                "trade_value": trade_value * 1000 if trade_value is not None else None,
                "open_price": parse_float(values[3]),
                "high_price": parse_float(values[4]),
                "low_price": parse_float(values[5]),
                "close_price": parse_float(values[6]),
                "price_change": parse_float(values[7]),
                "transaction_count": parse_int(values[8]),
            }
        )

    return parsed_rows, skipped_count


def _create_fetch_log(
    db: Session,
    source_id: int,
    stock_id: str,
    month_start: date,
    job_prefix: str = "backfill_twse",
    message: str = "TWSE stock day backfill started.",
) -> FetchLog:
    fetch_log = FetchLog(
        source_id=source_id,
        job_name=f"{job_prefix}:{stock_id}:{month_start.strftime('%Y%m')}",
        status="running",
        started_at=utc_now(),
        message=message,
    )

    db.add(fetch_log)
    db.commit()
    db.refresh(fetch_log)

    return fetch_log


def _save_market_rows(
    db: Session,
    rows: list[dict],
) -> int:
    if not rows:
        return 0

    source_id = rows[0]["source_id"]
    stock_id = rows[0]["stock_id"]
    trade_dates = sorted({row["trade_date"] for row in rows})

    existing = {row.trade_date: row for row in db.query(MarketDailyPrice).filter(
        MarketDailyPrice.source_id == source_id, MarketDailyPrice.stock_id == stock_id,
        MarketDailyPrice.trade_date.in_(trade_dates)).all()}
    raw_ids = {item.raw_result_id for item in existing.values()} | {item["raw_result_id"] for item in rows}
    parsers = dict(db.query(RawFetchResult.id, RawFetchResult.parser_version)
                   .filter(RawFetchResult.id.in_(raw_ids)).all())
    written = 0
    for values in rows:
        row = existing.get(values["trade_date"])
        if row is None:
            row = MarketDailyPrice(**values)
            db.add(row)
            existing[row.trade_date] = row
        elif row.official is True or (row.raw_result_id and
                (row.raw_result_id not in parsers or parsers[row.raw_result_id] != parsers.get(values["raw_result_id"]))):
            # Keep an existing daily report and its identity across monthly jobs.
            continue
        else:
            for key, value in values.items():
                setattr(row, key, value)
        written += 1
    return written


_TWSE_MONTH_FIELDS = ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌價差", "成交筆數"]


def _write_twse_monthly_rows(db, rows, source, raw):
    """Route verified share-unit monthly observations through the daily writer."""
    from app.market.daily_price_transaction import TaiwanOfficialDailyTransaction
    from app.market.providers.tw_official_daily import OfficialDailyRecord, official_daily_record_to_bar
    from app.market.tw_instrument import resolve_taiwan_instrument
    from app.market_data.contracts import BarFinalization
    if not rows:
        return 0
    payload = json.loads(raw.raw_text)
    symbol = rows[0]["stock_id"]
    if (source.source_name != TWSE_DAILY_TRADING_SOURCE_NAME or payload.get("stat") != "OK"
            or symbol not in str(payload.get("title", "")).split()
            or (payload.get("fields") or [])[:9] != _TWSE_MONTH_FIELDS):
        return _save_market_rows(db, rows)
    instrument = resolve_taiwan_instrument(db, symbol)
    if instrument.venue != "TWSE":
        return _save_market_rows(db, rows)
    writer = TaiwanOfficialDailyTransaction(db)
    missing, written = [], 0
    for row in rows:
        try:
            record = OfficialDailyRecord(venue="TWSE", symbol=symbol, trade_date=row["trade_date"],
                instrument_name=row.get("stock_name"), **{key: row.get(key) for key in (
                "open_price", "high_price", "low_price", "close_price", "trade_volume",
                "trade_value", "transaction_count", "price_change")})
        except ValueError:
            # Record reported activity independently of price qualification.
            # The repository still rejects the missing OHLC as a daily bar.
            if (row.get("trade_volume") is not None and any(row.get(field) is None for field in
                    ("open_price", "high_price", "low_price", "close_price"))):
                from app.market.taiwan_rules import taiwan_daily_price_release_at
                if raw.fetched_at.replace(tzinfo=timezone.utc) >= taiwan_daily_price_release_at(row["trade_date"]):
                    row.update(official=True, authority="exchange", release_status="released",
                               finalization="final", venue="TWSE", canonical_market="TW",
                               instrument_type=instrument.instrument_type.value)
            missing.append(row)
            continue
        bar = official_daily_record_to_bar(record, instrument=instrument, provider="twse_openapi",
            source=source.source_name, parser_version=raw.parser_version, content_hash=raw.content_hash,
            fetched_at=raw.fetched_at.replace(tzinfo=timezone.utc))
        if bar.finalization != BarFinalization.FINAL:
            missing.append(row)
            continue
        written += writer.upsert_official_bar(bar, source=source, raw=raw) != "unchanged"
    return written + _save_market_rows(db, missing)


def twse_monthly_repair_evidence(db, symbols, trade_date):
    """Classify the official per-stock month response at the requested session."""
    if not symbols:
        return {}
    urls = {_build_twse_stock_day_url(symbol, trade_date.replace(day=1)): symbol for symbol in symbols}
    from app.market.taiwan_rules import taiwan_daily_price_release_at
    rows = db.query(RawFetchResult).join(SourceRegistry).filter(
        SourceRegistry.source_name == TWSE_DAILY_TRADING_SOURCE_NAME,
        RawFetchResult.parser_version == "twse_stock_day_v1", RawFetchResult.url.in_(urls),
        RawFetchResult.fetched_at >= taiwan_daily_price_release_at(trade_date).astimezone(timezone.utc),
        RawFetchResult.status_code == 200, RawFetchResult.error_message.is_(None),
    ).order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc())
    evidence = {}
    for raw in rows:
        symbol = urls[raw.url]
        if symbol in evidence or not raw.raw_text or sha256_text(raw.raw_text) != raw.content_hash:
            continue
        try:
            payload = json.loads(raw.raw_text)
            if not isinstance(payload, dict):
                continue
            if payload.get("stat") == "很抱歉，沒有符合條件的資料!":
                reason = "OFFICIAL_MONTH_QUERY_NO_MATCH"
            elif (payload.get("stat") == "OK" and symbol in str(payload.get("title", "")).split()
                    and (payload.get("fields") or [])[:9] == _TWSE_MONTH_FIELDS):
                parsed, skipped = parse_twse_stock_day_raw(raw_text=raw.raw_text, stock_id=symbol,
                    source_id=raw.source_id, raw_result_id=raw.id, start_date=trade_date, end_date=trade_date)
                if skipped or len(parsed) > 1:
                    continue
                reason = ("SYMBOL_DATE_ABSENT_FROM_MONTH_REPORT" if not parsed else
                    "PROVIDER_REQUIRED_OHLC_MISSING" if any(parsed[0][f] is None for f in (
                        "open_price", "high_price", "low_price", "close_price")) else "MONTH_ROW_AVAILABLE")
            else:
                continue
        except (TypeError, ValueError):
            continue
        evidence[symbol] = {"raw_result_id": raw.id, "reason": reason}
    return evidence


def repair_twse_monthly_session(db, symbol, trade_date, *, timeout_seconds):
    """Reuse a verified month receipt before issuing a new exact-stock request."""
    evidence = twse_monthly_repair_evidence(db, [symbol], trade_date).get(symbol)
    if evidence:
        raw = db.get(RawFetchResult, evidence["raw_result_id"])
        source = db.get(SourceRegistry, raw.source_id)
        try:
            rows, _ = parse_twse_stock_day_raw(raw_text=raw.raw_text, stock_id=symbol, source_id=source.id,
                raw_result_id=raw.id, start_date=trade_date, end_date=trade_date)
            count = _write_twse_monthly_rows(db, rows, source, raw)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return {"raw_result_id": raw.id, "inserted_count": count, "status": "success"}, 0
    result = backfill_twse_stock_day(db, stock_id=symbol, start_date=trade_date, end_date=trade_date,
        sleep_seconds=0, repair_dates=(trade_date,), timeout_seconds=timeout_seconds)
    row = result["months"][0]
    disposition = twse_monthly_repair_evidence(db, [symbol], trade_date).get(symbol)
    if disposition and disposition["raw_result_id"] == row.get("raw_result_id"):
        row = {**row, "official_disposition": disposition["reason"]}
    return row, 1


def native_quantity_window(db, *, instrument, job_type, target, request_json):
    """Identify a public official missing-only stock backfill by its native request."""
    if (instrument.instrument_type.value not in {"stock", "etf"} or target != instrument.symbol
            or job_type != f"market.{instrument.venue.lower()}_daily_price_backfill"):
        return None
    try:
        request = json.loads(request_json or "{}")
        if (not isinstance(request, dict) or request.get("stock_id") != target
                or request.get("missing_only") is not True or request.get("skip_existing_months") is not False
                or request.get("repair_dates")):
            return None
        if (source_id := request.get("source_id")) is not None:
            source = db.get(SourceRegistry, source_id) if type(source_id) is int else None
            expected = TWSE_DAILY_TRADING_SOURCE_NAME if instrument.venue == "TWSE" else TPEX_DAILY_QUOTES_SOURCE_NAME
            if source is None or source.source_name != expected:
                return None
        lower, upper = (date.fromisoformat(request[key]) for key in ("start_date", "end_date"))
        return (lower, upper) if lower <= upper else None
    except (ValueError, TypeError, KeyError):
        return None


def _validate_repair_dates(repair_dates, *, start_date, end_date, skip_existing_months, missing_only=False):
    """Retain legacy single-month scope; range mode accepts bounded exact groups."""
    if missing_only:
        if ((end_date - start_date).days > 5000 or (repair_dates is not None and (
                not isinstance(repair_dates, tuple) or not 1 <= len(repair_dates) <= 5000
                or any(type(day) is not date or not start_date <= day <= end_date for day in repair_dates)
                or len(set(repair_dates)) != len(repair_dates)))):
            raise ValueError("missing_only requires a bounded date range and unique in-range repair_dates")
        return
    if repair_dates is None:
        return
    if (not isinstance(repair_dates, tuple) or not 1 <= len(repair_dates) <= 31
            or any(type(day) is not date for day in repair_dates)
            or len(set(repair_dates)) != len(repair_dates)
            or len({(day.year, day.month) for day in repair_dates}) != 1
            or min(repair_dates) != start_date or max(repair_dates) != end_date
            or skip_existing_months):
        raise ValueError("repair_dates requires an exact single-month gap scope")


def _historical_listing_boundary(db, *, instrument, cutoff):
    """Use the original profile owner with the canonical receipt visibility."""
    from app.market.tw_company_profile import read_taiwan_listing
    listing = read_taiwan_listing(db, instrument, cutoff)
    if listing is None:
        return None
    return {"listed_date": listing.listed_date.isoformat(), "raw_result_id": listing.raw_result_id,
            "fetched_at": listing.fetched_at.isoformat(), "source_name": listing.source_name}


def twse_alternate_disposition(db, symbol, day):
    """A monthly alternate may fill an unpriced market-wide observation once."""
    evidence = twse_monthly_repair_evidence(db, [symbol], day).get(symbol)
    return evidence["reason"] if evidence else "MONTH_REPORT_REQUIRED"


def _missing_price_plan(db, stock_id, start, end, repair_dates=None):
    """Plan from the existing canonical day-state owner, never from row counts."""
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_instrument import resolve_taiwan_instrument
    from app.market.trading_calendar import TAIWAN_TZ

    cutoff = datetime.now(timezone.utc)
    instrument = resolve_taiwan_instrument(db, stock_id)
    listing = _historical_listing_boundary(db, instrument=instrument, cutoff=cutoff)
    lower = max(start, date.fromisoformat(listing["listed_date"])) if listing else start
    requested = sorted(day for day in (repair_dates if repair_dates is not None else
        (start + timedelta(days=i) for i in range((end - start).days + 1))) if start <= day <= end)
    blocked = [{"trade_date": day.isoformat(), "reasons": ["REPAIR_BEFORE_VERIFIED_LISTING"]}
               for day in requested if day < lower]
    dates, qualified = [], 0
    if lower <= end:
        series = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
            from_time=datetime.combine(lower, day_time.min, TAIWAN_TZ),
            to_time=datetime.combine(end, day_time.max, TAIWAN_TZ),
            requested_at=cutoff, include_partial=False, limit=min(5000, (end - lower).days + 1))
        requested_set = set(requested)
        for item in series.day_states:
            if item.trade_date not in requested_set:
                continue
            if item.confirmed_expected_session and (
                (item.state.value == "MISSING_EVIDENCE" and "OFFICIAL_DAILY_EVIDENCE_REQUIRED" in item.blockers)
                or (instrument.venue == "TPEX" and item.state.value == "TRADE_ACTIVITY_WITHOUT_PRICE"
                    and "ALTERNATE_OFFICIAL_PRICE_REQUIRED" in item.blockers)
            ):
                dates.append(item.trade_date)
            elif (instrument.venue == "TWSE" and item.confirmed_expected_session
                    and item.state.value == "TRADE_ACTIVITY_WITHOUT_PRICE"
                    and "ALTERNATE_OFFICIAL_PRICE_REQUIRED" in item.blockers):
                reason = twse_alternate_disposition(db, stock_id, item.trade_date)
                if reason in {"MONTH_REPORT_REQUIRED", "MONTH_ROW_AVAILABLE"}:
                    dates.append(item.trade_date)
                else:
                    blocked.append({"trade_date": item.trade_date.isoformat(),
                                    "reasons": [*item.blockers, reason]})
            elif item.blockers:
                blocked.append({"trade_date": item.trade_date.isoformat(), "reasons": list(item.blockers)})
            elif item.state.value == "TRADED_WITH_PRICE":
                qualified += 1
    return {"dates": sorted(dates), "requested_dates": [day.isoformat() for day in requested],
            "blocked": blocked, "qualified_count": qualified,
            "listing_boundary": listing}


def _range_identity(repair_dates, missing_only):
    dates = [day.isoformat() for day in sorted(repair_dates)] if repair_dates is not None else None
    return ([{"missing_only": True, "repair_dates": dates}] if missing_only else
            [dates] if dates is not None else [])


def _missing_month_receipt(plan, *, month, url):
    return {"month": month, "url": url, "fetch_log_id": None, "raw_result_id": None,
        "http_status_code": None, "status": "blocked" if plan["blocked"] else "skipped_existing",
        "parsed_count": 0, "inserted_count": 0, "skipped_count": 0,
        "requested_dates": plan["requested_dates"], "repair_dates": [], "actual_missing_dates": [], "remaining_dates": [],
        "preserved_count": plan["qualified_count"], "out_of_scope_count": 0,
        "blocked": plan["blocked"], "listing_boundary": plan["listing_boundary"],
        "canonical_qualified": not plan["blocked"], "next_action": "REVIEW_CANONICAL_BLOCKERS"
            if plan["blocked"] else "COMPLETE"}


def _range_result(state, pending_plan):
    pending = state.items[state.completed:]
    remaining = sorted({day for row in state.results for day in row.get("remaining_dates", [])}
                       | {day.isoformat() for day in pending_plan["dates"]})
    blocked = [item for row in state.results for item in row.get("blocked", [])] + pending_plan["blocked"]
    return {"missing_only": True, "remaining_months": [value[:7] for value in pending],
        "remaining_dates": remaining, "blocked": blocked, "resume_state": state.state,
        "next_action": "CONTINUE_SAME_JOB" if pending else "REVIEW_CANONICAL_BLOCKERS"
            if remaining or blocked else "WAIT_ORIGINAL_PRICE_MAP_PRODUCER"}


def _pending_range_plan(db, state, stock_id, start, end, repair_dates):
    """Report exact pending dates, including a bounded dispatch's unvisited months."""
    pending = {value[:7] for value in state.items[state.completed:]}
    if not pending:
        return {"dates": [], "blocked": []}
    plan = _missing_price_plan(db, stock_id, start, end, repair_dates)
    db.rollback()
    return {"dates": [day for day in plan["dates"] if day.isoformat()[:7] in pending],
            "blocked": [item for item in plan["blocked"] if item["trade_date"][:7] in pending]}


def _repair_rows_to_write(db, rows, repair_dates):
    if repair_dates is None:
        return rows, {}
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.tw_instrument import resolve_taiwan_instrument

    scoped = [row for row in rows if row["trade_date"] in repair_dates]
    preserved_dates = set()
    if scoped:
        instrument = resolve_taiwan_instrument(db, scoped[0]["stock_id"])
        reader = TaiwanOfficialDailyBarRepository(db)
        existing = db.query(MarketDailyPrice).filter(
            MarketDailyPrice.stock_id == scoped[0]["stock_id"],
            MarketDailyPrice.source_id == scoped[0]["source_id"],
            MarketDailyPrice.trade_date.in_(repair_dates),
        ).all()
        # Raw has already been flushed in the original write transaction. A
        # queued/replayed gap may now be filled: preserve qualified row identity,
        # lineage and technical generation using the canonical reader's gate.
        preserved_dates = {row.trade_date for row in existing
                           if reader.has_qualified_final_row(row=row, instrument=instrument)}
    selected = [row for row in scoped if row["trade_date"] not in preserved_dates]
    return selected, {"repair_dates": [day.isoformat() for day in sorted(repair_dates)],
        "out_of_scope_count": len(rows) - len(scoped),
        "preserved_count": len(scoped) - len(selected)}


def _reuse_twse_month(db, *, stock_id, stock_name, source, days, month, start, end):
    evidence = twse_monthly_repair_evidence(db, [stock_id], max(days)).get(stock_id)
    if evidence is None:
        return None
    raw = db.get(RawFetchResult, evidence["raw_result_id"])
    rows, skipped = parse_twse_stock_day_raw(raw_text=raw.raw_text, stock_id=stock_id,
        stock_name=stock_name, source_id=source.id, raw_result_id=raw.id, start_date=start, end_date=end)
    writable, counts = _repair_rows_to_write(db, rows, days)
    inserted = _write_twse_monthly_rows(db, writable, source, raw)
    result = {"month": month, "fetch_log_id": raw.fetch_log_id, "raw_result_id": raw.id,
              "url": raw.url, "resource_id": "twse_stock_day", "http_status_code": raw.status_code,
              "data_quality_status": "valid", "row_count": len(rows), "status": "success",
              "parsed_count": len(rows), "inserted_count": inserted, "skipped_count": skipped,
              "external_call_count": 0, "error_message": None, **counts}
    db.commit()
    return result


def _checkpoint_twse_missing_month(db, *, row, stock_id, start, end, repair_dates, month_dates,
                                   plan, after_month):
    row.update(requested_dates=plan["requested_dates"], repair_dates=[day.isoformat() for day in month_dates])
    if after_month is not None:
        after_month(row)
    post = _missing_price_plan(db, stock_id, start, end, repair_dates)
    row.update(actual_missing_dates=[day.isoformat() for day in month_dates],
        remaining_dates=[day.isoformat() for day in post["dates"]],
        blocked=post["blocked"], listing_boundary=post["listing_boundary"],
        canonical_qualified=not post["dates"] and not post["blocked"],
        next_action="REVIEW_CANONICAL_BLOCKERS" if post["dates"] or post["blocked"] else "COMPLETE")
    db.rollback()


def backfill_twse_stock_day(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: date,
    source_id: int | None = None,
    sleep_seconds: float = 0.8,
    skip_existing_months: bool = False,
    *, checkpoint=None, resume_state: dict | None = None, timeout_seconds: float = 30,
    repair_dates: tuple[date, ...] | None = None,
    missing_only: bool = False, max_fetch_months: int = MAX_MISSING_ONLY_FETCH_MONTHS,
    before_month=None, after_month=None,
) -> dict:
    if end_date < start_date:
        raise ValueError("end_date must be greater than or equal to start_date.")
    _validate_repair_dates(repair_dates, start_date=start_date, end_date=end_date,
                          skip_existing_months=skip_existing_months, missing_only=missing_only)
    if missing_only and (type(max_fetch_months) is not int or not 1 <= max_fetch_months <= MAX_MISSING_ONLY_FETCH_MONTHS):
        raise ValueError("missing_only monthly fetch budget exceeds supported bounds")

    if (checkpoint is not None or missing_only) and (db.new or db.dirty or db.deleted):
        raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
    requested_end_date = end_date
    effective_end_date, release_limited = _official_daily_backfill_window(
        start_date=start_date,
        end_date=end_date,
    )
    if effective_end_date is None:
        if resume_state is not None:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        return _unreleased_daily_backfill_result(
            stock_id=stock_id,
            start_date=start_date,
            end_date=requested_end_date,
        )
    end_date = effective_end_date

    source = _get_source(
        db=db,
        source_id=source_id,
        fallback_source_name=TWSE_DAILY_TRADING_SOURCE_NAME,
    )
    stock_name = _get_stock_name(db, stock_id)
    if missing_only:
        from app.market.tw_instrument import resolve_taiwan_instrument
        if (resolve_taiwan_instrument(db, stock_id).venue != "TWSE"
                or source.source_name != TWSE_DAILY_TRADING_SOURCE_NAME):
            raise ValueError("missing_only requires the instrument's original official owner")

    month_starts = _month_starts(start_date, end_date)
    if missing_only and repair_dates is not None:
        priority = list(dict.fromkeys(day.replace(day=1) for day in repair_dates))
        month_starts.sort(key=lambda month: priority.index(month) if month in priority else len(priority))

    state = BackfillProgress(
        owner='twse_price_month', identity=[stock_id, source.id, start_date.isoformat(), requested_end_date.isoformat(), end_date.isoformat()]
            + _range_identity(repair_dates, missing_only),
        items=[value.isoformat() for value in month_starts],
        counters=('total_parsed_count', 'total_inserted_count', 'total_skipped_count', 'skipped_existing_month_count', 'fetched_month_count'),
        checkpoint=checkpoint, resume_state=resume_state,
    )
    month_results = state.results
    fetched_this_dispatch = 0

    headers = {
        "User-Agent": "OpenMarketIntelligence/1.1 (+local development)",
        "Accept": "application/json,text/plain,*/*",
    }

    for index, month_value in enumerate(state.items):
        if index < state.completed:
            continue
        month_start = date.fromisoformat(month_value)
        month_started_perf = time.perf_counter()

        month_label = month_start.strftime("%Y-%m")
        url = _build_twse_stock_day_url(stock_id, month_start)
        month_end = _month_end(month_start)
        effective_start = max(start_date, month_start)
        effective_end = min(end_date, month_end)

        month_repair_dates = repair_dates
        month_timeout_seconds = timeout_seconds
        if missing_only:
            plan = _missing_price_plan(db, stock_id, effective_start, effective_end, repair_dates)
            month_repair_dates = tuple(plan["dates"])
            db.rollback()  # End canonical read before admission or provider IO.
            if not month_repair_dates:
                row = _missing_month_receipt(plan, month=month_label, url=url)
                month_results.append(row)
                if row["status"] == "skipped_existing":
                    state.totals['skipped_existing_month_count'] += 1
                state.advance()
                continue
            if fetched_this_dispatch >= max_fetch_months:
                break
            if before_month is not None:
                admission = before_month(month_label, month_repair_dates)
                if not admission:
                    break
                if type(admission) in (int, float):
                    month_timeout_seconds = min(timeout_seconds, admission)
            fetched_this_dispatch += 1
            retained = _reuse_twse_month(db, stock_id=stock_id, stock_name=stock_name, source=source,
                days=month_repair_dates, month=month_label, start=effective_start, end=effective_end)
            if retained is not None:
                month_results.append(retained)
                for name in ("parsed_count", "inserted_count", "skipped_count"):
                    state.totals["total_" + name] += retained[name]
                _checkpoint_twse_missing_month(db, row=retained, stock_id=stock_id,
                    start=effective_start, end=effective_end, repair_dates=repair_dates, month_dates=month_repair_dates,
                    plan=plan, after_month=after_month)
                state.advance()
                continue
            db.rollback()

        if skip_existing_months and not missing_only:
            existing_count, latest_existing_date = _existing_market_row_stats(
                db=db,
                stock_id=stock_id,
                start_date=effective_start,
                end_date=effective_end,
            )

            if _should_skip_existing_month(
                existing_count=existing_count,
                latest_existing_date=latest_existing_date,
                effective_start=effective_start,
                effective_end=effective_end,
                month_end=month_end,
            ):
                state.totals['skipped_existing_month_count'] += 1
                month_results.append(
                    {
                        "month": month_label,
                        "url": url,
                        "fetch_log_id": None,
                        "raw_result_id": None,
                        "http_status_code": None,
                        "data_quality_status": "skipped",
                        "data_quality_message": (
                            f"Skipped because {existing_count} existing daily rows "
                            f"were found in this month."
                        ),
                        "row_count": existing_count,
                        "parsed_count": 0,
                        "inserted_count": 0,
                        "skipped_count": 0,
                        "status": "skipped_existing",
                        "error_message": None,
                    }
                )
                if checkpoint is not None:
                    # This branch only read existing coverage; no business mutation.
                    if db.new or db.dirty or db.deleted:
                        raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
                    db.rollback()
                state.advance()
                continue

        fetch_log = _create_fetch_log(
            db=db,
            source_id=source.id,
            stock_id=stock_id,
            month_start=month_start,
        )
        fetch_log_id, source_id = fetch_log.id, source.id
        db.rollback()  # The fetch-log reservation has committed; HTTP owns no transaction.

        raw_result: RawFetchResult | None = None
        totals_before = state.totals.copy()

        try:
            response = http_get(url, headers=headers, timeout=month_timeout_seconds)
            raw_text = response.text
            content_hash = sha256_text(raw_text)
            content_type = response.headers.get("content-type")

            raw_result = RawFetchResult(
                source_id=source_id,
                fetch_log_id=fetch_log_id,
                fetched_at=datetime.now(timezone.utc),
                url=url,
                method="GET",
                status_code=response.status_code,
                content_type=content_type,
                content_hash=content_hash,
                raw_text=raw_text,
                parser_version="twse_stock_day_v1",
                error_message=None if response.ok else f"HTTP {response.status_code}",
            )

            db.add(raw_result)
            db.flush()

            is_duplicate = False

            duplicate = (
                db.query(RawFetchResult)
                .filter(RawFetchResult.source_id == source.id)
                .filter(RawFetchResult.content_hash == content_hash)
                .filter(RawFetchResult.id != raw_result.id)
                .first()
            )

            if duplicate is not None:
                is_duplicate = True

            quality_status, quality_message, row_count = validate_twse_stock_day_payload(raw_text)

            if is_duplicate and quality_status != "error":
                quality_status = "warning"
                quality_message = (
                    f"{quality_message} Raw content hash already exists for this source."
                )

            quality_check = DataQualityCheck(
                source_id=source.id,
                fetch_log_id=fetch_log.id,
                raw_result_id=raw_result.id,
                status=quality_status,
                check_name="twse_stock_day_payload",
                message=quality_message,
                row_count=row_count,
                is_duplicate=is_duplicate,
                detail_json=None,
            )

            db.add(quality_check)

            parsed_count = 0
            skipped_count = 0
            inserted_count = 0
            repair_counts = {}

            if response.ok and quality_status in {"valid", "warning"}:
                parsed_rows, skipped_count = parse_twse_stock_day_raw(
                    raw_text=raw_text,
                    stock_id=stock_id,
                    stock_name=stock_name,
                    source_id=source.id,
                    raw_result_id=raw_result.id,
                    start_date=effective_start,
                    end_date=effective_end,
                )

                parsed_count = len(parsed_rows)
                write_rows, repair_counts = _repair_rows_to_write(db, parsed_rows, month_repair_dates)
                inserted_count = _write_twse_monthly_rows(db, write_rows, source, raw_result)

                state.totals['total_parsed_count'] += parsed_count
                state.totals['total_inserted_count'] += inserted_count
                state.totals['total_skipped_count'] += skipped_count

            effective_status = "success"

            if not response.ok or quality_status == "error":
                effective_status = "error"

            fetch_log.status = effective_status
            fetch_log.ended_at = utc_now()
            fetch_log.duration_ms = int((time.perf_counter() - month_started_perf) * 1000)

            fetch_log.message = (
                f"TWSE stock day backfill completed. "
                f"Data quality: {quality_status}. {quality_message}"
            )
            fetch_log.error_message = None if effective_status == "success" else quality_message

            if effective_status == "success":
                source.last_success_at = utc_now()
                source.last_error_at = None
                source.last_error_message = None
                state.totals['fetched_month_count'] += 1
            else:
                source.last_error_at = utc_now()
                source.last_error_message = quality_message

            fetch_log_id = fetch_log.id
            raw_result_id = raw_result.id if raw_result else None
            fetch_error = fetch_log.error_message
            db.commit()

            month_results.append(
                {
                    "month": month_label,
                    "url": url,
                    "fetch_log_id": fetch_log_id,
                    "raw_result_id": raw_result_id,
                    "http_status_code": response.status_code,
                    "resource_id": "twse_stock_day",
                    "external_call_count": 1,
                    "data_quality_status": quality_status,
                    **({"retry_after_seconds": retry_after_seconds(response.headers.get("Retry-After"))}
                       if not response.ok and response.headers.get("Retry-After") else {}),
                    "data_quality_message": quality_message,
                    "row_count": row_count,
                    "parsed_count": parsed_count,
                    "inserted_count": inserted_count,
                    "skipped_count": skipped_count,
                    **repair_counts,
                    "status": effective_status,
                    "error_message": fetch_error,
                }
            )

        except Exception as exc:
            db.rollback()
            # Rolled-back rows are never counted or skipped by a continuation.
            state.totals.update(totals_before)

            fetch_log.status = "error"
            fetch_log.ended_at = utc_now()
            fetch_log.duration_ms = int((time.perf_counter() - month_started_perf) * 1000)
            
            fetch_log.message = "TWSE stock day backfill failed."
            fetch_log.error_message = str(exc)

            source.last_error_at = utc_now()
            source.last_error_message = str(exc)

            db.add(fetch_log)
            db.add(source)
            fetch_log_id = fetch_log.id
            fetch_error = fetch_log.error_message
            db.commit()
            state.checkpoint()  # Error log durable; failed month remains pending.

            month_results.append(
                {
                    "month": month_label,
                    "url": url,
                    "fetch_log_id": fetch_log_id,
                    "raw_result_id": None,
                    "http_status_code": None,
                    "resource_id": "twse_stock_day",
                    "external_call_count": 1,
                    "data_quality_status": "error",
                    "data_quality_message": str(exc),
                    "error_type": type(exc).__name__,
                    "row_count": None,
                    "parsed_count": 0,
                    "inserted_count": 0,
                    "skipped_count": 0,
                    "status": "error",
                    "error_message": str(exc),
                }
            )

        if missing_only:
            _checkpoint_twse_missing_month(db, row=month_results[-1], stock_id=stock_id,
                start=effective_start, end=effective_end, repair_dates=repair_dates, month_dates=month_repair_dates,
                plan=plan, after_month=after_month)
        state.advance()

        if index < len(state.items) - 1 and sleep_seconds > 0:
            time.sleep(sleep_seconds)

    overall_status = "success"
    if missing_only and (state.completed < len(state.items)
            or any(not row.get("canonical_qualified") for row in month_results)):
        overall_status = "partial"

    if any(item["status"] == "error" for item in month_results):
        overall_status = "partial_success" if state.totals['total_inserted_count'] > 0 else "error"

    return {
        "stock_id": stock_id,
        "stock_name": stock_name,
        "source_id": source.id,
        "start_date": start_date,
        "end_date": requested_end_date,
        "effective_end_date": end_date,
        "release_limited": release_limited,
        "requested_month_count": len(state.items),
        "fetched_month_count": state.totals['fetched_month_count'],
        "skipped_existing_month_count": state.totals['skipped_existing_month_count'],
        "parsed_count": state.totals['total_parsed_count'],
        "inserted_count": state.totals['total_inserted_count'],
        "skipped_count": state.totals['total_skipped_count'],
        "status": overall_status,
        "message": "TWSE stock day backfill completed.",
        "months": month_results,
        **(_range_result(state, _pending_range_plan(db, state, stock_id, start_date, end_date, repair_dates))
           if missing_only else {}),
    }


def _retryable_daily_transport(reasons):
    transient = {"HTTP_408", "HTTP_429", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504",
                 "PROVIDER_TRANSPORT_CONNECTIONERROR", "PROVIDER_TRANSPORT_TIMEOUT",
                 "PROVIDER_TRANSPORT_READTIMEOUT", "PROVIDER_TRANSPORT_CONNECTTIMEOUT"}
    return bool(transient.intersection(reasons))


def _resume_tpex_transport_dates(db, stock_id, state, *, timeout_seconds):
    """After visiting all months, revisit only unresolved transient dates in the same ledger."""
    due = []
    now = utc_now().timestamp()
    for index, row in enumerate(state.results):
        latest = {receipt["repair_dates"][0]: receipt for receipt in row["daily_receipts"]}
        for day in row["remaining_dates"]:
            receipt = latest.get(day) or {}
            if receipt.get("retry_at") is not None:
                due.append((receipt["retry_at"], index, day))
            elif (receipt.get("status") == "error" and not receipt.get("raw_result_ids")
                  and "PROVIDER_ERROR_PROVIDERHTTPERROR" in (receipt.get("limitations") or [])
                  and not receipt.get("rechecked_by_missing_only_owner")):
                # Previous releases lost the HTTP cause. Let the canonical
                # missing-only owner check storage first, then classify this
                # historical GET once with the current transport diagnostics.
                due.append((0, index, day))
    last = state.results[-1]
    last.pop("provider_retry_at", None)
    if not due:
        return
    earliest, index, day = min(due)
    if earliest <= now:
        row = state.results[index]
        target = date.fromisoformat(day)
        # The missing-only owner rereads the exact date before IO. Another
        # owner might have qualified it since the failed request.
        followup = backfill_tpex_trading_stock(db, stock_id, target, target, missing_only=True,
            repair_dates=(target,), timeout_seconds=timeout_seconds, sleep_seconds=0)
        update = followup["months"][0]
        for receipt in row["daily_receipts"]:
            if receipt.get("repair_dates") == [day]:
                receipt["rechecked_by_missing_only_owner"] = True
        row["daily_receipts"].extend(update["daily_receipts"])
        row["raw_result_ids"].extend(update["raw_result_ids"])
        row["remaining_dates"] = sorted((set(row["remaining_dates"]) - {day}) | set(update["remaining_dates"]))
        row["blocked"] = [item for item in row["blocked"] if item["trade_date"] != day] + update["blocked"]
        for count in ("inserted_count", "parsed_count"):
            row[count] += update[count]
            state.state["deltas"][index]["total_" + count] += update[count]
            state.totals["total_" + count] += update[count]
        row["external_call_count"] += update.get("external_call_count", 0)
        row["canonical_qualified"] = not row["remaining_dates"] and not row["blocked"]
        if row["canonical_qualified"]:
            row.update(status="success", next_action="COMPLETE")
        due.remove((earliest, index, day))
        if day in row["remaining_dates"] and update["daily_receipts"]:
            next_at = update["daily_receipts"][-1].get("retry_at")
            if next_at is not None:
                due.append((next_at, index, day))
    if due:
        last["provider_retry_at"] = min(due)[0]
    db.rollback()
    state.checkpoint()


def backfill_tpex_trading_stock(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: date,
    source_id: int | None = None,
    sleep_seconds: float = 0.8,
    skip_existing_months: bool = False,
    *, checkpoint=None, resume_state: dict | None = None, timeout_seconds: float = 30,
    repair_dates: tuple[date, ...] | None = None,
    missing_only: bool = False, max_fetch_months: int = MAX_MISSING_ONLY_FETCH_MONTHS,
    before_month=None, after_month=None, recover_transport_failures: bool = False,
) -> dict:
    if end_date < start_date:
        raise ValueError("end_date must be greater than or equal to start_date.")
    _validate_repair_dates(repair_dates, start_date=start_date, end_date=end_date,
                          skip_existing_months=skip_existing_months, missing_only=missing_only)
    if missing_only and (type(max_fetch_months) is not int or not 1 <= max_fetch_months <= MAX_MISSING_ONLY_FETCH_MONTHS):
        raise ValueError("missing_only monthly fetch budget exceeds supported bounds")

    if (checkpoint is not None or missing_only) and (db.new or db.dirty or db.deleted):
        raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
    requested_end_date = end_date
    effective_end_date, release_limited = _official_daily_backfill_window(
        start_date=start_date,
        end_date=end_date,
    )
    if effective_end_date is None:
        if resume_state is not None:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        return _unreleased_daily_backfill_result(
            stock_id=stock_id,
            start_date=start_date,
            end_date=requested_end_date,
        )
    end_date = effective_end_date

    source = _get_source(
        db=db,
        source_id=source_id,
        fallback_source_name=TPEX_DAILY_QUOTES_SOURCE_NAME,
    )
    stock_name = _get_stock_name(db, stock_id)
    if missing_only:
        from app.market.tw_instrument import resolve_taiwan_instrument
        if (resolve_taiwan_instrument(db, stock_id).venue != "TPEX"
                or source.source_name != TPEX_DAILY_QUOTES_SOURCE_NAME):
            raise ValueError("missing_only requires the instrument's original official owner")
    month_starts = _month_starts(start_date, end_date)
    if missing_only and repair_dates is not None:
        priority = list(dict.fromkeys(day.replace(day=1) for day in repair_dates))
        month_starts.sort(key=lambda month: priority.index(month) if month in priority else len(priority))

    state = BackfillProgress(
        owner='tpex_price_month', identity=[stock_id, source.id, start_date.isoformat(), requested_end_date.isoformat(), end_date.isoformat()]
            + _range_identity(repair_dates, missing_only),
        items=[value.isoformat() for value in month_starts],
        counters=('total_parsed_count', 'total_inserted_count', 'total_skipped_count', 'skipped_existing_month_count', 'fetched_month_count'),
        checkpoint=checkpoint, resume_state=resume_state,
    )
    month_results = state.results
    fetched_this_dispatch = 0

    for index, month_value in enumerate(state.items):
        if index < state.completed:
            continue
        month_start = date.fromisoformat(month_value)
        month_label = month_start.strftime("%Y-%m")
        month_end = _month_end(month_start)
        effective_start = max(start_date, month_start)
        effective_end = min(end_date, month_end)

        from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily
        from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor

        plan = _missing_price_plan(db, stock_id, effective_start, effective_end, repair_dates)
        db.rollback()
        pending_days = plan["dates"]
        force_refresh = not (missing_only or repair_dates or skip_existing_months)
        if force_refresh:
            from app.market.trading_calendar import has_taiwan_calendar_year
            blocked = {entry["trade_date"] for entry in plan["blocked"]}
            requested = (date.fromisoformat(value) for value in plan["requested_dates"] if value not in blocked)
            pending_days = [day for day in requested if has_taiwan_calendar_year(day.year) and is_taiwan_trading_day(day)]
        row = _missing_month_receipt(plan, month=month_label, url=None)
        row.update(repair_dates=[], raw_result_ids=[], daily_receipts=[])
        for day in pending_days:
            admitted = before_month(month_label, (day,)) if before_month else True
            if not admitted:
                break
            timeout = min(timeout_seconds, admitted) if type(admitted) in (int, float) else timeout_seconds
            try:
                daily = refresh_taiwan_official_daily(db, stock_id=stock_id, trade_date=day,
                    timeout_seconds=max(1, int(timeout)), repair_missing=True, max_external_calls=1,
                    acquisition=TaiwanOfficialDailyAcquisitionExecutor() if force_refresh else None)
            except Exception:
                db.rollback()
                state.checkpoint(retry_current_scope=True)
                raise
            receipt = {"month": month_label, "repair_dates": [day.isoformat()],
                "status": "success" if daily.postcondition_satisfied and (
                    not force_refresh or daily.persistence.observations_written + daily.persistence.observations_unchanged > 0
                ) else "error",
                "external_call_count": daily.acquisition.external_calls,
                "raw_result_id": next(iter(daily.persistence.raw_result_ids), None),
                "raw_result_ids": list(daily.persistence.raw_result_ids),
                "inserted_count": daily.persistence.observations_written,
                "limitations": list(daily.limitations),
                "resource_attempts": [item.model_dump(mode="json")
                                      for item in getattr(daily.acquisition, "resource_attempts", ())]}
            if "DATED_REPORT_NO_QUALIFIED_TARGET" in daily.acquisition.limitations:
                from app.market.providers.tw_official_daily import TPEX_DATED_DAILY_RESOURCE_ID

                receipt["route_exhaustion"] = {"resource_id": TPEX_DATED_DAILY_RESOURCE_ID,
                    "venue": "TPEX", "stock_id": stock_id, "trade_date": str(day),
                    "raw_result_ids": receipt["raw_result_ids"]}
            receipt["source_exhausted"] = bool(receipt.get("route_exhaustion") and receipt["raw_result_ids"])
            if receipt["status"] == "error" and _retryable_daily_transport(receipt["limitations"]):
                from app.config import settings
                retry_after = max((health.retry_after_seconds for health in daily.result.provider_health
                                   if health.retry_after_seconds is not None), default=None)
                if retry_after is not None:
                    receipt["retry_after_seconds"] = retry_after
                delay = (retry_after if retry_after is not None
                         else settings.scheduler_market_daily_repair_base_backoff_seconds)
                receipt["retry_at"] = (utc_now() + timedelta(seconds=delay)).timestamp()
                receipt["retry_at_source"] = "retry_after" if retry_after is not None else "local_backoff"
            row["daily_receipts"].append(receipt)
            row["raw_result_ids"].extend(receipt["raw_result_ids"])
            row["repair_dates"].append(day.isoformat())
            row["inserted_count"] += receipt["inserted_count"]
            row["parsed_count"] += daily.persistence.observations_written + daily.persistence.observations_unchanged
            if after_month:
                after_month(receipt)
        if len(row["repair_dates"]) != len(pending_days):
            break
        row["actual_missing_dates"] = [day.isoformat() for day in plan["dates"]]
        post = _missing_price_plan(db, stock_id, effective_start, effective_end, repair_dates)
        db.rollback()
        row.update(remaining_dates=[str(day) for day in post["dates"]], blocked=post["blocked"],
            canonical_qualified=not post["dates"] and not post["blocked"] and all(
                item["status"] == "success" for item in row["daily_receipts"]),
            raw_result_id=next(iter(row["raw_result_ids"]), None))
        for item in row["daily_receipts"]:
            if item["source_exhausted"]:
                row["blocked"].append({"trade_date": item["repair_dates"][0], "reasons": item["limitations"],
                    "raw_result_ids": item["raw_result_ids"]})
        if pending_days:
            if row["canonical_qualified"]:
                row["status"] = "success"
            elif all(item["status"] == "success" or item["source_exhausted"] for item in row["daily_receipts"]):
                row["status"] = "blocked"
            else:
                row["status"] = "error"
        row["next_action"] = "COMPLETE" if row["canonical_qualified"] else "REVIEW_CANONICAL_BLOCKERS"
        month_results.append(row)
        state.totals["total_inserted_count"] += row["inserted_count"]
        state.totals["total_parsed_count"] += row["parsed_count"]
        state.totals["skipped_existing_month_count"] += int(row["status"] == "skipped_existing")
        row["external_call_count"] = sum(item["external_call_count"] for item in row["daily_receipts"])
        state.totals["fetched_month_count"] += int(row["external_call_count"] > 0)
        state.advance()
        if missing_only and pending_days:
            fetched_this_dispatch += 1
            if fetched_this_dispatch >= max_fetch_months:
                break

        if index < len(state.items) - 1 and sleep_seconds > 0 and (not missing_only or row["external_call_count"]):
            time.sleep(sleep_seconds)

    if recover_transport_failures and checkpoint and missing_only and state.completed == len(state.items):
        _resume_tpex_transport_dates(db, stock_id, state, timeout_seconds=timeout_seconds)
    overall_status = "success"
    if state.completed < len(state.items) or any(not row.get("canonical_qualified") for row in month_results):
        overall_status = "partial"

    if any(item["status"] == "error" for item in month_results):
        overall_status = "partial_success" if state.totals['total_inserted_count'] > 0 else "error"

    return {
        "stock_id": stock_id,
        "stock_name": stock_name,
        "source_id": source.id,
        "start_date": start_date,
        "end_date": requested_end_date,
        "effective_end_date": end_date,
        "release_limited": release_limited,
        "requested_month_count": len(state.items),
        "fetched_month_count": state.totals['fetched_month_count'],
        "skipped_existing_month_count": state.totals['skipped_existing_month_count'],
        "parsed_count": state.totals['total_parsed_count'],
        "inserted_count": state.totals['total_inserted_count'],
        "skipped_count": state.totals['total_skipped_count'],
        "status": overall_status,
        "message": "TPEx trading stock backfill completed.",
        "months": month_results,
        **(_range_result(state, _pending_range_plan(db, state, stock_id, start_date, end_date, repair_dates))
           if missing_only else {}),
    }
