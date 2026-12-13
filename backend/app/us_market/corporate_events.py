from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    ProviderEvent,
    RawFetchResult,
    SourceRegistry,
    USCorporateAction,
    USCorporateEvent,
    USStockMaster,
)
from app.db.postgres_coordination import reserve_market_writes
from app.observability.provider_health import ERROR_STATUSES, record_provider_event
from app.us_market.errors import USMarketDataFetchError
from app.us_market.corporate_action_history import announced_actions
from app.us_market.corporate_event_schemas import USCorporateEventRead
from app.us_market.providers.alphavantage import (
    ALPHAVANTAGE_QUERY_URL,
    fetch_alphavantage_earnings_calendar_csv,
)
from app.us_market.symbols import normalize_us_symbol


US_MARKET_TIMEZONE = ZoneInfo("America/New_York")
US_MARKET_TIMEZONE_NAME = "America/New_York"
EARNINGS_PROVIDER = "alphavantage"
EARNINGS_RESOURCE = "corporate_events"
EARNINGS_HORIZON = "3month"
_EARNINGS_SOURCE = "alphavantage.earnings_calendar"
_EARNINGS_PARSER = "alphavantage.earnings_calendar.v1"
_EARNINGS_URL = f"{ALPHAVANTAGE_QUERY_URL}?function=EARNINGS_CALENDAR&horizon={EARNINGS_HORIZON}"
SUPPORTED_EVENT_TYPES = frozenset({"earnings", "dividend", "split"})
REMINDER_EVENT_TYPES = SUPPORTED_EVENT_TYPES
ACTION_COVERAGE_WARNING = (
    "Dividend and split coverage is limited to symbols already refreshed in the "
    "local US watchlist cache."
)


class USCorporateEventConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class NormalizedUSEarningsEvent:
    event_uid: str
    provider: str
    symbol: str
    company_name: str | None
    title: str
    event_date: date
    fiscal_year: int | None
    fiscal_period_end: date | None
    estimated_eps: float | None
    currency: str | None
    raw_payload_hash: str


def _now_utc(now: datetime | None = None) -> datetime:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _market_now(now: datetime | None = None) -> datetime:
    return _now_utc(now).astimezone(US_MARKET_TIMEZONE)


def _clean_setting(value: str | None) -> str:
    return (value or "").strip().strip('"').strip("'")


def _require_api_key() -> str:
    api_key = _clean_setting(settings.alphavantage_api_key)
    if not api_key:
        raise USCorporateEventConfigurationError(
            "ALPHAVANTAGE_API_KEY is not configured."
        )
    return api_key


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_float(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "null", "nan", "-"}:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _row_hash(row: dict[str, Any]) -> str:
    payload = json.dumps(
        {str(key): value for key, value in row.items()},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _logical_event_uid(
    *,
    symbol: str,
    fiscal_period_end: date | None,
    event_date: date,
) -> str:
    period_key = (
        fiscal_period_end.isoformat()
        if fiscal_period_end is not None
        else f"report-{event_date.isoformat()}"
    )
    return f"us:{symbol}:earnings:{period_key}"


def parse_alphavantage_earnings_calendar_csv(
    payload: str,
) -> tuple[list[NormalizedUSEarningsEvent], int]:
    reader = csv.DictReader(StringIO(payload.lstrip("\ufeff")))
    field_names = {str(field or "").strip() for field in (reader.fieldnames or [])}
    required = {"symbol", "reportDate"}
    if not required.issubset(field_names):
        raise USMarketDataFetchError(
            "Alpha Vantage earnings calendar CSV is missing required columns: "
            f"{sorted(required - field_names)}."
        )

    normalized: dict[str, NormalizedUSEarningsEvent] = {}
    malformed_count = 0
    for raw_row in reader:
        row = {str(key or "").strip(): value for key, value in raw_row.items()}
        report_date = _parse_date(row.get("reportDate"))
        raw_symbol = str(row.get("symbol") or "").strip()
        if report_date is None or not raw_symbol:
            malformed_count += 1
            continue
        try:
            symbol = normalize_us_symbol(raw_symbol)
        except (TypeError, ValueError):
            malformed_count += 1
            continue

        fiscal_period_end = _parse_date(row.get("fiscalDateEnding"))
        company_name = str(row.get("name") or "").strip() or None
        event_uid = _logical_event_uid(
            symbol=symbol,
            fiscal_period_end=fiscal_period_end,
            event_date=report_date,
        )
        normalized[event_uid] = NormalizedUSEarningsEvent(
            event_uid=event_uid,
            provider=EARNINGS_PROVIDER,
            symbol=symbol,
            company_name=company_name,
            title=f"{company_name or symbol} Earnings",
            event_date=report_date,
            fiscal_year=fiscal_period_end.year if fiscal_period_end else None,
            fiscal_period_end=fiscal_period_end,
            estimated_eps=_parse_float(row.get("estimate")),
            currency=str(row.get("currency") or "").strip().upper() or None,
            raw_payload_hash=_row_hash(row),
        )
    if not normalized:
        raise USMarketDataFetchError(
            "Alpha Vantage earnings calendar CSV contained no valid events."
        )
    return list(normalized.values()), malformed_count


def _event_changed(
    existing: USCorporateEvent,
    record: NormalizedUSEarningsEvent,
    *,
    source_url: str,
) -> bool:
    return any(
        (
            existing.provider != record.provider,
            existing.symbol != record.symbol,
            existing.company_name != record.company_name,
            existing.title != record.title,
            existing.event_date != record.event_date,
            existing.fiscal_year != record.fiscal_year,
            existing.fiscal_period_end != record.fiscal_period_end,
            existing.estimated_eps != record.estimated_eps,
            existing.currency != record.currency,
            existing.source_url != source_url,
            existing.raw_payload_hash != record.raw_payload_hash,
            not existing.is_active,
        )
    )


def _earnings_row(record: NormalizedUSEarningsEvent, *, source_url: str, fetched_at: datetime):
    return USCorporateEvent(
        event_uid=record.event_uid,
        provider=record.provider,
        source_event_id=None,
        symbol=record.symbol,
        company_name=record.company_name,
        event_type="earnings",
        event_subtype="quarterly_earnings",
        title=record.title,
        description=None,
        event_status="scheduled",
        verification_status="third_party",
        event_date=record.event_date,
        event_time=None,
        timezone_name=US_MARKET_TIMEZONE_NAME,
        market_session="unknown",
        is_all_day=True,
        fiscal_year=record.fiscal_year,
        fiscal_quarter=None,
        fiscal_period_end=record.fiscal_period_end,
        estimated_eps=record.estimated_eps,
        currency=record.currency,
        source_url=source_url,
        raw_payload_hash=record.raw_payload_hash,
        first_seen_at=fetched_at,
        last_seen_at=fetched_at,
        fetched_at=fetched_at,
        is_active=True,
        created_at=fetched_at,
        updated_at=fetched_at,
    )


def _store_earnings_receipt(db: Session, payload: str, fetched_at: datetime, digest: str) -> int:
    # The provider request has returned. Own the source and its projections in
    # the same transaction, including when scheduler and explicit calls overlap.
    reserve_market_writes(db, ["source:" + _EARNINGS_SOURCE])
    source = db.query(SourceRegistry).filter_by(source_name=_EARNINGS_SOURCE).one_or_none()
    if source is None:
        source = SourceRegistry(source_name=_EARNINGS_SOURCE, source_type="api", category="market_data",
            endpoint_url=ALPHAVANTAGE_QUERY_URL, enabled=True, auth_type="api_key",
            parser_type=_EARNINGS_PARSER, reliability_level="vendor")
        db.add(source)
        db.flush()
    receipt = RawFetchResult(source_id=source.id, fetched_at=fetched_at, url=_EARNINGS_URL, method="GET",
        status_code=200, content_type="text/csv", content_hash=digest, raw_text=payload,
        parser_version=_EARNINGS_PARSER)
    db.add(receipt)
    db.flush()
    return receipt.id


def _upsert_earnings_events(
    *,
    db: Session,
    records: list[NormalizedUSEarningsEvent],
    source_url: str,
    fetched_at: datetime,
) -> tuple[int, int, int]:
    event_uids = [record.event_uid for record in records]
    existing_by_uid = {
        item.event_uid: item
        for item in db.query(USCorporateEvent)
        .filter(USCorporateEvent.event_uid.in_(event_uids))
        .all()
    }
    inserted_count = 0
    updated_count = 0
    unchanged_count = 0

    for record in records:
        existing = existing_by_uid.get(record.event_uid)
        if existing is None:
            db.add(_earnings_row(record, source_url=source_url, fetched_at=fetched_at))
            inserted_count += 1
            continue

        # An earlier observation that finishes committing late must not
        # roll back a newer earnings correction.
        if existing.fetched_at is not None and _as_utc(existing.fetched_at) > fetched_at:
            unchanged_count += 1
            continue
        changed = _event_changed(existing, record, source_url=source_url)
        existing.provider = record.provider
        existing.symbol = record.symbol
        existing.company_name = record.company_name
        existing.title = record.title
        existing.event_date = record.event_date
        existing.fiscal_year = record.fiscal_year
        existing.fiscal_period_end = record.fiscal_period_end
        existing.estimated_eps = record.estimated_eps
        existing.currency = record.currency
        existing.source_url = source_url
        existing.raw_payload_hash = record.raw_payload_hash
        existing.last_seen_at = fetched_at
        existing.fetched_at = fetched_at
        existing.is_active = True
        existing.updated_at = fetched_at
        if changed:
            updated_count += 1
        else:
            unchanged_count += 1

    return inserted_count, updated_count, unchanged_count


def refresh_us_corporate_events(
    *,
    db: Session,
    now: datetime | None = None,
) -> dict[str, Any]:
    started_at = _now_utc(now)
    api_key = _require_api_key()
    source_url: str | None = None
    evidence = {}
    try:
        payload, _ = fetch_alphavantage_earnings_calendar_csv(
            api_key=api_key,
            horizon=EARNINGS_HORIZON,
            timeout_seconds=max(
                int(settings.us_corporate_event_http_timeout_seconds),
                1,
            ),
        )
        fetched_at = _now_utc(now)
        source_url = _EARNINGS_URL
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        evidence = {"content_sha256": digest, "response_lines": len(payload.splitlines())}
        records, malformed_count = parse_alphavantage_earnings_calendar_csv(payload)
        raw_id = _store_earnings_receipt(db, payload, fetched_at, digest)
        inserted_count, updated_count, unchanged_count = _upsert_earnings_events(
            db=db,
            records=records,
            source_url=source_url,
            fetched_at=fetched_at,
        )
        warnings = (
            [f"Skipped {malformed_count} malformed earnings calendar rows."]
            if malformed_count
            else []
        )
        record_provider_event(
            db,
            market="us",
            provider=EARNINGS_PROVIDER,
            resource=EARNINGS_RESOURCE,
            target="all",
            status="success",
            event_time=fetched_at, observed_at=fetched_at, raw_result_id=raw_id,
            source_url=source_url,
            message="US earnings calendar refresh completed.",
            detail={
                **evidence,
                "horizon": EARNINGS_HORIZON,
                "fetched_count": len(records) + malformed_count,
                "valid_count": len(records),
                "malformed_count": malformed_count,
                "inserted_count": inserted_count,
                "updated_count": updated_count,
                "unchanged_count": unchanged_count,
                "request_count": 1,
                "request_limit": 1,
            },
            commit=False,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        failed_at = _now_utc(now)
        try:
            record_provider_event(
                db,
                market="us",
                provider=EARNINGS_PROVIDER,
                resource=EARNINGS_RESOURCE,
                target="all",
                status="error",
                event_time=failed_at, observed_at=failed_at,
                source_url=source_url,
                message="US earnings calendar refresh failed.",
                error_message=str(exc).replace(api_key, "[redacted]"),
                detail={
                    **evidence,
                    "horizon": EARNINGS_HORIZON,
                    "request_count": 1,
                    "request_limit": 1,
                },
            )
        except Exception:
            db.rollback()
        raise

    completed_at = _now_utc()
    return {
        "status": "completed",
        "provider": EARNINGS_PROVIDER,
        "horizon": EARNINGS_HORIZON,
        "started_at": started_at,
        "completed_at": completed_at,
        "fetched_count": len(records) + malformed_count,
        "valid_count": len(records),
        "malformed_count": malformed_count,
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "unchanged_count": unchanged_count,
        "request_count": 1,
        "request_limit": 1,
        "source_url": source_url,
        "warnings": warnings,
        "message": "Refreshed the cached US earnings calendar.",
    }


def _freshness(
    fetched_at: datetime | None,
    *,
    now: datetime,
    stale_after_hours: int,
) -> str:
    normalized = _as_utc(fetched_at)
    if normalized is None:
        return "missing"
    age = max((now - normalized).total_seconds(), 0)
    return "stale" if age > max(stale_after_hours, 1) * 3600 else "current"


def _earnings_observations(db: Session, cutoff: datetime):
    return (
        db.query(ProviderEvent)
        .filter(
            ProviderEvent.market == "us",
            ProviderEvent.provider == EARNINGS_PROVIDER,
            ProviderEvent.resource == EARNINGS_RESOURCE,
            ProviderEvent.target == "all",
            ProviderEvent.event_time <= cutoff,
            ProviderEvent.observed_at <= cutoff,
        )
        .order_by(ProviderEvent.event_time.desc(), ProviderEvent.id.desc())
    )


def next_earnings_refresh(db: Session, *, now: datetime, interval: timedelta) -> datetime:
    """A process restart does not reset the existing provider interval."""
    now = _now_utc(now)
    latest = _earnings_observations(db, now).first()
    return max(now, _as_utc(latest.observed_at) + interval) if latest else now


def _dated_earnings(db: Session, *, symbol: str | None, start: date, end: date, cutoff: datetime):
    """Recover a prior earnings revision only from a verified provider receipt."""
    cutoff = _now_utc(cutoff)
    model = USCorporateEvent
    available = db.query(model).filter(model.is_active.is_(True), model.event_type == "earnings",
                                       model.first_seen_at <= cutoff)
    if symbol:
        available = available.filter(model.symbol == symbol)
    current = available.filter(model.fetched_at <= cutoff, model.last_seen_at <= cutoff,
                               model.event_date.between(start, end)).all()
    known = [(item, None) for item in current]
    # The new date may lie outside the old requested range. Filter by day
    # only after recovering the old observation for the same fiscal event.
    revised = {uid for uid, in available.with_entities(model.event_uid).filter(
        model.provider == EARNINGS_PROVIDER, model.last_seen_at > cutoff)}
    if not revised:
        return known
    event = _earnings_observations(db, cutoff).filter(ProviderEvent.status == "success").first()
    if event is None or event.raw_result_id is None:
        return known
    raw = (db.query(RawFetchResult).join(SourceRegistry, RawFetchResult.source_id == SourceRegistry.id)
           .filter(RawFetchResult.id == event.raw_result_id, SourceRegistry.source_name == _EARNINGS_SOURCE,
                   RawFetchResult.fetched_at == event.observed_at, RawFetchResult.parser_version == _EARNINGS_PARSER,
                   RawFetchResult.url == _EARNINGS_URL, RawFetchResult.method == "GET",
                   RawFetchResult.status_code == 200, RawFetchResult.error_message.is_(None)).one_or_none())
    if not raw or not raw.raw_text or raw.content_hash != hashlib.sha256(raw.raw_text.encode("utf-8")).hexdigest():
        return known
    try:
        detail = json.loads(event.detail_json or "{}")
        if (not isinstance(detail, dict) or detail.get("content_sha256") != raw.content_hash
                or detail.get("horizon") != EARNINGS_HORIZON):
            return known
        records, rejected = parse_alphavantage_earnings_calendar_csv(raw.raw_text)
    except (ValueError, TypeError, csv.Error, USMarketDataFetchError):
        return known
    if len(records) != detail.get("valid_count") or rejected != detail.get("malformed_count"):
        return known
    for record in records:
        if record.event_uid in revised and start <= record.event_date <= end and (not symbol or record.symbol == symbol):
            known.append((_earnings_row(record, source_url=raw.url, fetched_at=_as_utc(raw.fetched_at)), raw.id))
    return known


def _source_statuses(
    *,
    db: Session,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    stale_after_hours = max(
        int(settings.us_corporate_event_cache_stale_hours),
        1,
    )
    earnings_count, earnings_fetched_at = (
        db.query(
            func.count(USCorporateEvent.id),
            func.max(USCorporateEvent.fetched_at),
        )
        .filter(
            USCorporateEvent.provider == EARNINGS_PROVIDER,
            USCorporateEvent.event_type == "earnings",
            USCorporateEvent.is_active.is_(True),
            USCorporateEvent.fetched_at <= now,
            USCorporateEvent.last_seen_at <= now,
        )
        .one()
    )
    action_count, actions_fetched_at = db.query(
        func.count(USCorporateAction.id),
        func.max(USCorporateAction.fetched_at),
    ).filter(USCorporateAction.fetched_at <= now, USCorporateAction.updated_at <= now).one()

    earnings_freshness = _freshness(
        earnings_fetched_at,
        now=now,
        stale_after_hours=stale_after_hours,
    )
    latest_provider_event = _earnings_observations(db, now).first()
    latest_event_time = _as_utc(
        latest_provider_event.event_time if latest_provider_event else None
    )
    normalized_earnings_fetched_at = _as_utc(earnings_fetched_at)
    provider_failed_after_cache = bool(
        latest_provider_event
        and latest_provider_event.status in ERROR_STATUSES
        and latest_event_time is not None
        and (
            normalized_earnings_fetched_at is None
            or latest_event_time >= normalized_earnings_fetched_at
        )
    )
    key_configured = bool(_clean_setting(settings.alphavantage_api_key))
    if provider_failed_after_cache:
        earnings_status = "degraded"
        earnings_warning = (
            latest_provider_event.error_message
            or "The latest earnings calendar refresh failed; cached data is shown."
        )
    elif not key_configured:
        earnings_status = "provider_not_configured"
        earnings_warning = (
            "ALPHAVANTAGE_API_KEY is not configured; only existing cached earnings "
            "events are available."
        )
    elif earnings_freshness == "missing":
        earnings_status = "missing"
        earnings_warning = "The US earnings calendar has not been refreshed yet."
    else:
        earnings_status = earnings_freshness
        earnings_warning = (
            "The cached US earnings calendar is older than the freshness target."
            if earnings_freshness == "stale"
            else None
        )

    actions_freshness = _freshness(
        actions_fetched_at,
        now=now,
        stale_after_hours=max(stale_after_hours, 24),
    )
    return {
        "alphavantage_earnings": {
            "source": "Alpha Vantage Earnings Calendar",
            "status": earnings_status,
            "freshness": earnings_freshness,
            "coverage": "us_market_3month",
            "fetched_at": _as_utc(earnings_fetched_at),
            "entry_count": int(earnings_count or 0),
            "warning": earnings_warning,
        },
        "alphavantage_actions": {
            "source": "Alpha Vantage Corporate Actions",
            "status": "watchlist_only",
            "freshness": actions_freshness,
            "coverage": "cached_symbols_only",
            "fetched_at": _as_utc(actions_fetched_at),
            "entry_count": int(action_count or 0),
            "warning": ACTION_COVERAGE_WARNING,
        },
    }


def _stock_metadata(
    db: Session,
    symbols: set[str],
) -> dict[str, tuple[str | None, str | None]]:
    if not symbols:
        return {}
    return {
        item.symbol: (item.security_name, item.exchange)
        for item in db.query(USStockMaster)
        .filter(USStockMaster.symbol.in_(symbols))
        .all()
    }


def _earnings_public_event(
    item: USCorporateEvent,
    *,
    as_of: date,
    now: datetime,
    stock_metadata: dict[str, tuple[str | None, str | None]],
) -> dict[str, Any]:
    security_name, exchange = stock_metadata.get(item.symbol, (None, None))
    freshness = _freshness(
        item.fetched_at,
        now=now,
        stale_after_hours=max(int(settings.us_corporate_event_cache_stale_hours), 1),
    )
    return {
        "event_id": item.event_uid,
        "event_uid": item.event_uid,
        "symbol": item.symbol,
        "company_name": item.company_name or security_name,
        "exchange": exchange,
        "country": "US",
        "currency": item.currency,
        "event_type": item.event_type,
        "event_subtype": item.event_subtype,
        "title": item.title,
        "description": item.description,
        "event_status": item.event_status,
        "verification_status": item.verification_status,
        "event_date": item.event_date,
        "event_time": item.event_time,
        "event_datetime_utc": None,
        "timezone": item.timezone_name,
        "market_session": item.market_session,
        "is_all_day": item.is_all_day,
        "days_until": (item.event_date - as_of).days,
        "fiscal_year": item.fiscal_year,
        "fiscal_quarter": item.fiscal_quarter,
        "fiscal_period_end": item.fiscal_period_end,
        "estimated_eps": item.estimated_eps,
        "declaration_date": None,
        "ex_date": None,
        "record_date": None,
        "payment_date": None,
        "dividend_amount": None,
        "dividend_currency": None,
        "split_from": None,
        "split_to": None,
        "split_ratio": None,
        "source": item.provider,
        "source_type": "provider_api",
        "source_event_id": item.source_event_id,
        "source_url": item.source_url,
        "first_seen_at": _as_utc(item.first_seen_at),
        "last_seen_at": _as_utc(item.last_seen_at),
        "fetched_at": _as_utc(item.fetched_at),
        "freshness": "stale" if freshness == "stale" else "fresh",
        "data_mode": "stale_cache" if freshness == "stale" else "cached",
        "is_stale": freshness == "stale",
        "missing_fields": ["event_time"],
        "warnings": [
            "The provider does not supply a reliable earnings release time."
        ],
    }


def _action_public_event(
    item: USCorporateAction,
    *,
    as_of: date,
    now: datetime,
    stock_metadata: dict[str, tuple[str | None, str | None]],
) -> dict[str, Any]:
    security_name, exchange = stock_metadata.get(item.symbol, (None, None))
    is_dividend = item.action_type == "dividend"
    event_type = "dividend" if is_dividend else "split"
    title = (
        f"{security_name or item.symbol} Cash Dividend"
        if is_dividend
        else f"{security_name or item.symbol} Stock Split"
    )
    freshness = _freshness(
        item.fetched_at,
        now=now,
        stale_after_hours=max(
            int(settings.us_corporate_event_cache_stale_hours),
            24,
        ),
    )
    event_uid = (
        f"us:{item.symbol}:{event_type}:{item.event_date.isoformat()}:"
        f"{item.provider}"
    )
    return {
        "event_id": event_uid,
        "event_uid": event_uid,
        "symbol": item.symbol,
        "company_name": security_name,
        "exchange": exchange,
        "country": "US",
        "currency": "USD" if is_dividend else None,
        "event_type": event_type,
        "event_subtype": "cash_dividend" if is_dividend else "stock_split",
        "title": title,
        "description": None,
        "event_status": "scheduled",
        "verification_status": "third_party",
        "event_date": item.event_date,
        "event_time": None,
        "event_datetime_utc": None,
        "timezone": US_MARKET_TIMEZONE_NAME,
        "market_session": "unknown",
        "is_all_day": True,
        "days_until": (item.event_date - as_of).days,
        "fiscal_year": None,
        "fiscal_quarter": None,
        "fiscal_period_end": None,
        "estimated_eps": None,
        "declaration_date": item.declaration_date,
        "ex_date": item.event_date if is_dividend else None,
        "record_date": item.record_date,
        "payment_date": item.payment_date,
        "dividend_amount": item.amount,
        "dividend_currency": "USD" if is_dividend else None,
        "split_from": item.split_from,
        "split_to": item.split_to,
        "split_ratio": item.split_ratio,
        "source": item.provider,
        "source_type": "provider_api",
        "source_event_id": None,
        "source_url": item.source_url,
        "first_seen_at": _as_utc(item.created_at),
        "last_seen_at": _as_utc(item.updated_at),
        "fetched_at": _as_utc(item.fetched_at),
        "freshness": "stale" if freshness == "stale" else "fresh",
        "data_mode": "stale_cache" if freshness == "stale" else "cached",
        "is_stale": freshness == "stale",
        "missing_fields": ["event_time"],
        "warnings": [ACTION_COVERAGE_WARNING],
    }


def _event_rows(db, *, selected_types, normalized_symbol, start_filter, end_filter, current_utc, as_of,
                include_stock_metadata):
    earnings = _dated_earnings(db, symbol=normalized_symbol, start=start_filter, end=end_filter,
                               cutoff=current_utc) if "earnings" in selected_types else []
    actions: list[USCorporateAction] = []
    action_types = selected_types & {"dividend", "split"}
    if action_types:
        query = db.query(USCorporateAction).filter(
            USCorporateAction.action_type.in_(action_types),
            USCorporateAction.fetched_at <= current_utc, USCorporateAction.updated_at <= current_utc,
            USCorporateAction.event_date >= start_filter,
            USCorporateAction.event_date <= end_filter,
        )
        if normalized_symbol:
            query = query.filter(USCorporateAction.symbol == normalized_symbol)
        actions = query.all()

    symbols = {item.symbol for item, _ in earnings}
    symbols.update(item.symbol for item in actions)
    announcements = announced_actions(db, start=start_filter, end=end_filter, cutoff=current_utc,
                                      symbol=normalized_symbol) if action_types else ()
    symbols.update(action.event["symbol"] for action in announcements)
    stock_metadata = _stock_metadata(db, symbols) if include_stock_metadata else {}
    results = []
    for item, receipt_id in earnings:
        row = _earnings_public_event(item, as_of=as_of, now=current_utc, stock_metadata=stock_metadata)
        if receipt_id is not None:
            row["raw_result_ids"] = [receipt_id]
        results.append(row)
    results.extend(
        _action_public_event(
            item,
            as_of=as_of,
            now=current_utc,
            stock_metadata=stock_metadata,
        )
        for item in actions
    )
    reported = []
    invalid_dates = 0
    for action in announcements:
        event, fetched = action.event, action.fetched_at
        kind = event.get("kind")
        event_type = {"cash_dividends": "dividend", "forward_splits": "split", "reverse_splits": "split"}.get(kind)
        if event_type not in action_types:
            continue
        security_name, exchange = stock_metadata.get(event["symbol"], (None, None))
        uid = f"alpaca:{event['id']}"
        event_day = _parse_date(event.get("ex_date") or event.get("effective_date"))
        if event_day is None:
            invalid_dates += 1
            continue
        old_rate, new_rate = _parse_float(event.get("old_rate")), _parse_float(event.get("new_rate"))
        freshness = _freshness(fetched, now=current_utc, stale_after_hours=max(24, settings.us_corporate_event_cache_stale_hours))
        reported.append(USCorporateEventRead(
            event_id=uid, event_uid=uid, symbol=event["symbol"], company_name=security_name, exchange=exchange,
            event_type=event_type, event_subtype=kind, title=f"{security_name or event['symbol']} {kind.replace('_', ' ')}",
            event_status="scheduled", verification_status="third_party", event_date=event_day,
            days_until=(event_day - as_of).days, ex_date=event_day, record_date=_parse_date(event.get("record_date")),
            payment_date=_parse_date(event.get("payable_date")), declaration_date=_parse_date(event.get("declaration_date")),
            dividend_amount=_parse_float(event.get("rate")), dividend_currency=event.get("currency"), currency=event.get("currency"),
            split_from=old_rate, split_to=new_rate,
            split_ratio=new_rate / old_rate if old_rate and new_rate and old_rate > 0 and new_rate > 0 else None,
            source="alpaca", source_event_id=event["id"], source_url="https://data.alpaca.markets/v1/corporate-actions",
            first_seen_at=action.first_seen_at, last_seen_at=fetched, fetched_at=fetched,
            freshness="stale" if freshness == "stale" else "fresh", data_mode="cached", is_stale=freshness == "stale",
            source_checkpoint_id=action.checkpoint_id, raw_result_ids=action.raw_result_ids, old_symbol=event.get("old_symbol"),
            new_symbol=event.get("new_symbol"), missing_fields=["event_time"],
        ).model_dump())
    results.extend(reported)
    return results, reported, invalid_dates


def list_us_corporate_events(
    *,
    db: Session,
    symbol: str | None = None,
    event_types: set[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 500,
    offset: int = 0,
    now: datetime | None = None,
) -> dict[str, Any]:
    current_utc = _now_utc(now)
    market_now = current_utc.astimezone(US_MARKET_TIMEZONE)
    as_of = market_now.date()
    start_filter = date_from or as_of
    end_filter = date_to or (as_of + timedelta(days=90))
    if end_filter < start_filter:
        raise ValueError("date_to must be on or after date_from.")
    if (end_filter - start_filter).days > 366:
        raise ValueError("The corporate-event date range cannot exceed 366 days.")

    normalized_symbol = normalize_us_symbol(symbol) if symbol else None
    normalized_types = {
        str(item).strip().lower()
        for item in (event_types or set())
        if str(item).strip()
    }
    unsupported_types = normalized_types - SUPPORTED_EVENT_TYPES
    if unsupported_types:
        raise ValueError(
            f"Unsupported US corporate event types: {sorted(unsupported_types)}."
        )
    selected_types = normalized_types or set(SUPPORTED_EVENT_TYPES)
    normalized_limit = max(1, min(int(limit), 1000))
    normalized_offset = max(0, int(offset))

    results, reported, invalid_dates = _event_rows(
        db, selected_types=selected_types, normalized_symbol=normalized_symbol, start_filter=start_filter,
        end_filter=end_filter, current_utc=current_utc, as_of=as_of, include_stock_metadata=True,
    )
    type_priority = {"earnings": 0, "dividend": 1, "split": 2}
    results.sort(
        key=lambda item: (
            item["event_date"],
            type_priority.get(str(item["event_type"]), 9),
            str(item["symbol"]),
        )
    )
    paged_results = results[
        normalized_offset : normalized_offset + normalized_limit
    ]
    sources = _source_statuses(db=db, now=current_utc)
    replayed = [item for item in results if item["event_type"] == "earnings" and item.get("raw_result_ids")]
    if replayed:
        source = sources["alphavantage_earnings"]
        fetched_at = max(item["fetched_at"] for item in replayed)
        source["entry_count"] += len(replayed)
        if not source["fetched_at"] or source["fetched_at"] < fetched_at:
            source["fetched_at"] = fetched_at
            source["freshness"] = _freshness(fetched_at, now=current_utc,
                stale_after_hours=settings.us_corporate_event_cache_stale_hours)
            if source["status"] in ("missing", "stale", "current"):
                source["status"] = source["freshness"]
                source["warning"] = None if source["freshness"] == "current" else "Historical earnings receipt."
    if reported:
        checked = max(row["fetched_at"] for row in reported)
        sources["alpaca_actions"] = {"source": "Alpaca Corporate Actions", "status": "observed",
            "freshness": _freshness(checked, now=current_utc, stale_after_hours=max(24, settings.us_corporate_event_cache_stale_hours)),
            "coverage": "announced_events_in_completed_process_date_queries", "fetched_at": checked, "entry_count": len(reported),
            "warning": "Published actions cover the provider process dates already received."}
    warnings = [
        str(source["warning"])
        for source in sources.values()
        if source.get("warning")
    ]
    if invalid_dates:
        warnings.append(f"Skipped {invalid_dates} announced actions with invalid ex-dates.")
    return {
        "kind": "us_corporate_events",
        "generated_at": current_utc,
        "as_of": as_of,
        "timezone": US_MARKET_TIMEZONE_NAME,
        "date_from": start_filter,
        "date_to": end_filter,
        "symbol": normalized_symbol,
        "event_types": sorted(normalized_types),
        "offset": normalized_offset,
        "limit": normalized_limit,
        "total_count": len(results),
        "result_count": len(paged_results),
        "warning": " ".join(dict.fromkeys(warnings)) or None,
        "sources": sources,
        "results": paged_results,
    }


def fixed_session_events(db: Session, *, symbol: str, basis: date, cutoff: datetime) -> dict:
    """Known local event receipts only. A current table cannot certify historical absence."""
    end = basis + timedelta(days=40)
    records, _, _ = _event_rows(
        db, selected_types=SUPPORTED_EVENT_TYPES, normalized_symbol=normalize_us_symbol(symbol),
        start_filter=basis, end_filter=end, current_utc=_now_utc(cutoff), as_of=basis, include_stock_metadata=False,
    )
    records.sort(key=lambda row: (row["event_date"], row["event_uid"]))
    return {"status": "partial" if records else "unknown", "scope": "cached_earnings_dividends_splits",
            "from_date": str(basis), "to_date": str(end), "as_of": cutoff.isoformat(),
            "items": records[:10], "has_more": len(records) > 10, "absence_verified": False}


def read_upcoming_event_evidence(
    db: Session, *, symbol: str, now: datetime, days: int, limit: int,
) -> dict[str, Any]:
    start = now.astimezone(US_MARKET_TIMEZONE).date()
    listing = list_us_corporate_events(
        db=db, symbol=symbol, now=now, date_from=start, date_to=start + timedelta(days=days), limit=limit,
    )
    sources = listing["sources"]
    missing = [key for key, info in sources.items() if info["freshness"] == "missing"]
    warnings = [info["warning"] for info in sources.values() if info["warning"]]
    # A complete current earnings feed covers its own horizon. A local
    # dividend/split cache does not prove the absence of future announcements.
    status = "missing" if len(missing) == len(sources) else "partial"
    return {
        "kind": "us_stock_upcoming_events", "status": status, "stock_id": symbol,
        "as_of": listing["as_of"], "days": days, "limit": limit,
        "result_count": listing["result_count"], "total_count": listing["total_count"],
        "events": listing["results"], "source": "us_corporate_events", "sources": sources,
        "cache_policy": "cache_only", "cache_status": status, "empty_result_is_valid": False,
        "missing": missing, "warnings": warnings,
    }


def get_us_stock_event_summary(
    *,
    db: Session,
    symbol: str,
    reminder_days: int | None = None,
    max_results: int = 3,
    now: datetime | None = None,
) -> dict[str, Any]:
    current_utc = _now_utc(now)
    market_now = current_utc.astimezone(US_MARKET_TIMEZONE)
    days = max(
        min(
            int(
                reminder_days
                if reminder_days is not None
                else settings.us_corporate_event_reminder_days
            ),
            30,
        ),
        1,
    )
    listing = list_us_corporate_events(
        db=db,
        symbol=symbol,
        event_types=set(REMINDER_EVENT_TYPES),
        date_from=market_now.date(),
        date_to=market_now.date() + timedelta(days=days),
        limit=max(max_results, 1) * 3,
        now=current_utc,
    )
    results = listing["results"][: max(1, min(max_results, 10))]
    status_rank = {
        "missing": 5,
        "provider_not_configured": 4,
        "degraded": 3,
        "stale": 2,
        "watchlist_only": 1,
        "current": 0,
    }
    statuses = [
        str(source.get("status") or "missing")
        for source in listing["sources"].values()
    ]
    cache_status = (
        max(statuses, key=lambda value: status_rank.get(value, 5))
        if statuses
        else "missing"
    )
    fetched_dates = [
        source.get("fetched_at")
        for source in listing["sources"].values()
        if source.get("fetched_at") is not None
    ]
    return {
        "symbol": normalize_us_symbol(symbol),
        "checked_at": current_utc,
        "as_of": market_now.date(),
        "timezone": US_MARKET_TIMEZONE_NAME,
        "reminder_days": days,
        "cache_status": cache_status,
        "cache_fetched_at": min(fetched_dates) if fetched_dates else None,
        "warning": listing["warning"],
        "result_count": len(results),
        "results": results,
    }
