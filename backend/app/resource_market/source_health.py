from __future__ import annotations

from dataclasses import dataclass
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func
from sqlalchemy.orm import Session, load_only

from app.db.models import ResourceOhlcvBar, ResourceQuoteSnapshot
from app.observability.provider_health import enrich_source_health_entries
from app.observability.source_health_contract import summarize_source_health
from app.resource_market.contract import (
    PROVIDER_BEST_EFFORT,
    YAHOO_CHART_PROVIDER,
    list_resource_instruments,
    normalize_resource_symbol,
)
from app.resource_market.sources import normalize_resource_interval
from app.resource_market.fx_freshness import (
    FxFreshnessEvaluation,
    completed_fx_data_date,
    evaluate_fx_freshness,
    fx_daily_data_date,
    latest_completed_fx_data_date,
)


RESOURCE_QUOTE_STALE_SECONDS = 30 * 60
RESOURCE_BEST_EFFORT_QUOTE_STALE_SECONDS = 4 * 60 * 60
RESOURCE_MAINTENANCE_QUOTE_STALE_SECONDS = 6 * 60 * 60
RESOURCE_CLOSED_SESSION_QUOTE_STALE_SECONDS = 72 * 60 * 60
RESOURCE_OHLCV_STALE_SECONDS_BY_INTERVAL = {
    "1m": 30 * 60,
    "5m": 2 * 60 * 60,
    "15m": 4 * 60 * 60,
    "30m": 8 * 60 * 60,
    "1h": 12 * 60 * 60,
    "1d": 7 * 24 * 60 * 60,
    "1w": 45 * 24 * 60 * 60,
    "1M": 400 * 24 * 60 * 60,
}
DEFAULT_HEALTH_INTERVALS = ("1m", "1d", "1w", "1M")
ERROR_STATUSES = {"error", "failed", "timeout", "rate_limited", "blocked", "partial_success"}
EXCHANGE_TIMEZONE_BY_EXCHANGE = {
    "COMEX": "America/New_York",
    "NYMEX": "America/New_York",
}
SESSION_OPEN = "open"
SESSION_MAINTENANCE = "maintenance"
SESSION_CLOSED = "closed"
SESSION_UNKNOWN = "unknown"
RESOURCE_QUOTE_HEALTH_COLUMNS = (
    ResourceQuoteSnapshot.id,
    ResourceQuoteSnapshot.provider_symbol,
    ResourceQuoteSnapshot.event_time,
    ResourceQuoteSnapshot.last_price,
    ResourceQuoteSnapshot.fetched_at,
)
RESOURCE_OHLCV_HEALTH_COLUMNS = (
    ResourceOhlcvBar.id,
    ResourceOhlcvBar.exchange,
    ResourceOhlcvBar.symbol,
    ResourceOhlcvBar.provider,
    ResourceOhlcvBar.instrument_type,
    ResourceOhlcvBar.contract_key,
    ResourceOhlcvBar.open_price,
    ResourceOhlcvBar.high_price,
    ResourceOhlcvBar.low_price,
    ResourceOhlcvBar.close_price,
    ResourceOhlcvBar.volume,
    ResourceOhlcvBar.bar_time,
    ResourceOhlcvBar.fetched_at,
)


@dataclass(frozen=True)
class ResourceSourceHealthEntry:
    resource: str
    provider: str
    target: str
    status: str
    ok: bool
    row_count: int
    required: bool = True
    latest_fetched_at: datetime | None = None
    latest_data_key: str | None = None
    data_quality: str = "unknown"
    reason: str = ""
    age_seconds: int | None = None
    stale_seconds: int | None = None
    session_status: str = SESSION_UNKNOWN
    freshness: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "provider": self.provider,
            "target": self.target,
            "status": self.status,
            "ok": self.ok,
            "row_count": self.row_count,
            "required": self.required,
            "latest_fetched_at": self.latest_fetched_at.isoformat() if self.latest_fetched_at else None,
            "latest_data_key": self.latest_data_key,
            "data_quality": self.data_quality,
            "reason": self.reason,
            "age_seconds": self.age_seconds,
            "stale_seconds": self.stale_seconds,
            "session_status": self.session_status,
            "freshness": self.freshness,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _age_seconds(now: datetime, value: datetime | None) -> int | None:
    if value is None:
        return None
    return max(int((_as_utc(now) - _as_utc(value)).total_seconds()), 0)


def _exchange_session_status(exchange: str | None, now: datetime) -> str:
    timezone_name = EXCHANGE_TIMEZONE_BY_EXCHANGE.get((exchange or "").strip().upper())
    if not timezone_name:
        return SESSION_UNKNOWN

    try:
        exchange_tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        exchange_tz = timezone(timedelta(hours=-5))

    local_time = _as_utc(now).astimezone(exchange_tz)
    weekday = local_time.weekday()
    hour = local_time.hour

    if weekday == 5:
        return SESSION_CLOSED
    if weekday == 6 and hour < 18:
        return SESSION_CLOSED
    if weekday == 4 and hour >= 17:
        return SESSION_CLOSED
    if hour == 17:
        return SESSION_MAINTENANCE
    return SESSION_OPEN


def _quote_stale_seconds(*, provider_status: str, session_status: str) -> int:
    threshold = RESOURCE_QUOTE_STALE_SECONDS
    if provider_status == PROVIDER_BEST_EFFORT:
        threshold = max(threshold, RESOURCE_BEST_EFFORT_QUOTE_STALE_SECONDS)
    if session_status == SESSION_MAINTENANCE:
        threshold = max(threshold, RESOURCE_MAINTENANCE_QUOTE_STALE_SECONDS)
    if session_status == SESSION_CLOSED:
        threshold = max(threshold, RESOURCE_CLOSED_SESSION_QUOTE_STALE_SECONDS)
    return threshold


def _commodity_close(local: datetime) -> datetime:
    close = local.replace(hour=17, minute=0, second=0, microsecond=0)
    if close > local:
        close -= timedelta(days=1)
    while close.weekday() >= 5:
        close -= timedelta(days=1)
    return close


def _commodity_label(local: datetime) -> date:
    return local.date() + timedelta(days=int(local.hour >= 18))


def expected_daily_date(exchange: str, now: datetime) -> date | None:
    if exchange == "FX":
        return latest_completed_fx_data_date(now)
    try:
        tz = ZoneInfo(EXCHANGE_TIMEZONE_BY_EXCHANGE[exchange])
    except (KeyError, ZoneInfoNotFoundError):
        return None
    return _commodity_close(_as_utc(now).astimezone(tz)).date()


def _fx_metadata(row):
    return row.raw_payload if hasattr(row, "raw_payload") else row.raw_payload_json


def daily_bar_data_date(row) -> date | None:
    if row.exchange == "FX":
        return fx_daily_data_date(row.bar_time, _fx_metadata(row))
    try:
        tz = ZoneInfo(EXCHANGE_TIMEZONE_BY_EXCHANGE[row.exchange])
    except (KeyError, ZoneInfoNotFoundError):
        return None
    return _commodity_label(_as_utc(row.bar_time).astimezone(tz))


def daily_price_valid(row) -> bool:
    prices = row.open_price, row.high_price, row.low_price, row.close_price
    if any(p is None or not math.isfinite(p) for p in prices):
        return False
    if row.exchange == "FX" and min(prices) <= 0:
        return False
    return (row.low_price == min(prices) and row.high_price == max(prices)
            and (row.volume is None or (math.isfinite(row.volume) and row.volume >= 0)))


def released_daily_date(row) -> date | None:
    if row.exchange == "FX":
        return completed_fx_data_date(row.bar_time, _fx_metadata(row), row.fetched_at)
    if not row.fetched_at or _as_utc(row.bar_time) > _as_utc(row.fetched_at):
        return None
    close = expected_daily_date(row.exchange, row.fetched_at)
    label = daily_bar_data_date(row)
    return label if close and label and label.weekday() < 5 and label <= close else None


def completed_daily_bars(query, *, limit: int, now: datetime, coverage: dict | None = None):
    """Read the requested number of distinct, released, coherent provider bars.

    An invalid range never qualifies as OHLC. FX close-only consumers apply
    their own price qualification to the original observation.
    """
    return _completed_daily_window(query, limit=limit, now=now, coverage=coverage, fx_close=False)


def completed_fx_closes(query, *, limit: int, now: datetime, coverage: dict | None = None):
    rows = _completed_daily_window(query, limit=limit, now=now, coverage=coverage, fx_close=True)
    return [(daily_bar_data_date(row), float(row.close_price)) for row in rows]


def _completed_daily_window(query, *, limit, now, coverage, fx_close):
    now = _as_utc(now)
    query = query.populate_existing().filter(
        ResourceOhlcvBar.bar_time <= now, ResourceOhlcvBar.fetched_at <= now,
    ).order_by(ResourceOhlcvBar.bar_time.desc(), ResourceOhlcvBar.symbol,
               ResourceOhlcvBar.fetched_at.desc(), ResourceOhlcvBar.id.desc())
    chosen = {}
    invalid = set()
    provisional = set()
    # Yield size bounds transport only. Keep reading past duplicates and
    # provisional observations until the window is filled or exhausted.
    for row in query.yield_per(min(max(limit, 32), 512)):
        label = daily_bar_data_date(row)
        if not label or label.weekday() >= 5:
            continue
        key = (row.provider, row.symbol, row.instrument_type, row.contract_key, label)
        if len(chosen) >= limit and label < next(reversed(chosen))[-1]:
            break
        if not released_daily_date(row):
            provisional.add(key)
            continue
        valid = (row.exchange == "FX" and row.close_price is not None
                 and math.isfinite(row.close_price) and row.close_price > 0) if fx_close else daily_price_valid(row)
        if not valid:
            invalid.add(key)
            continue
        prior = chosen.get(key)
        if prior is None or (row.fetched_at, row.bar_time, row.id) > (prior.fetched_at, prior.bar_time, prior.id):
            chosen[key] = row
    rows = list(chosen.values())[:limit]
    if coverage is not None:
        invalid -= chosen.keys()
        provisional -= chosen.keys()
        coverage.update(
            requested_bars=limit, qualified_bars=len(rows),
            invalid_ohlc_count=len(invalid), provisional_count=len(provisional),
            coverage_status="complete" if len(rows) == limit and not invalid else "partial",
        )
        if fx_close:
            coverage.update(price_basis="close_only", invalid_close_count=len(invalid),
                            invalid_ohlc_count=len(invalid) + sum(not daily_price_valid(r) for r in rows))
        if rows:
            latest = daily_bar_data_date(rows[0])
            expected = expected_daily_date(rows[0].exchange, now)
            coverage.update(latest_data_date=latest.isoformat(),
                            expected_data_date=expected.isoformat() if expected else None)
            if latest != expected:
                coverage["coverage_status"] = "partial"
    return rows


def commodity_freshness(*, exchange: str, event_time: datetime | None,
                        now: datetime, daily: bool = False) -> dict[str, Any]:
    """Event-time policy for watch-only futures; never infer time from receipt.

    Regular Globex hours only. Special holiday hours and instrument halts are
    not verified by this calendar and must remain visible to consumers.
    """
    limitations = ["best_effort_delayed", "watch_only",
                  "commodity_holiday_and_halt_calendar_unverified"]
    try:
        tz = ZoneInfo(EXCHANGE_TIMEZONE_BY_EXCHANGE[exchange])
    except (KeyError, ZoneInfoNotFoundError):
        return {"status": "unknown", "usable": False, "session_status": "unknown",
                "event_time": event_time.isoformat() if event_time else None,
                "reason_codes": ["exchange_timezone_unavailable"], "limitations": limitations}
    local = _as_utc(now).astimezone(tz)
    session = _exchange_session_status(exchange, now)
    close = _commodity_close(local)
    reference = local if session == SESSION_OPEN else close
    age = _age_seconds(now, event_time)
    lag = _age_seconds(reference, event_time)
    reasons = []
    if event_time is None:
        status = "missing"
        reasons.append("source_event_time_missing")
    elif _as_utc(event_time) > _as_utc(now) + timedelta(minutes=5):
        status = "stale"
        reasons.append("source_event_time_in_future")
    elif daily:
        bar_local = _as_utc(event_time).astimezone(tz)
        data_date = _commodity_label(bar_local)
        status = "delayed" if data_date == close.date() else "stale"
        reasons.append("daily_bar_not_official_settlement")
    else:
        status = "delayed" if lag is not None and lag <= 7200 else "stale"
    if status == "delayed" and session != SESSION_OPEN:
        status = "latest_completed_session"
    if status == "stale":
        reasons.append("source_event_time_behind_required_session")
    return {"status": status, "usable": status in {"delayed", "latest_completed_session"},
            "session_status": session, "event_time": _as_utc(event_time).isoformat() if event_time else None,
            "event_age_seconds": age, "required_session_lag_seconds": lag,
            "stale_after_seconds": 7200 if not daily else None,
            "required_as_of": reference.isoformat(), "latest_completed_session": close.isoformat(),
            "reason_codes": reasons, "limitations": limitations}


def _commodity_health_entry(*, instrument, latest, row_count: int, now: datetime,
                            interval: str | None = None) -> ResourceSourceHealthEntry:
    freshness = commodity_freshness(
        exchange=instrument.exchange, now=now, daily=interval == "1d",
        event_time=(latest.bar_time if interval else latest.event_time) if latest else None,
    )
    if not interval and latest and (latest.last_price is None or not math.isfinite(latest.last_price)):
        freshness.update(status="missing", usable=False)
        freshness["reason_codes"].append("source_price_missing")
    return ResourceSourceHealthEntry(
        resource="ohlcv" if interval else "quote", provider=instrument.provider,
        target=f"{instrument.symbol}:{interval}" if interval else instrument.symbol,
        status="delayed" if freshness["usable"] else "stale" if latest else "empty",
        ok=freshness["usable"], row_count=row_count,
        latest_fetched_at=latest.fetched_at if latest else None,
        latest_data_key=freshness.get("event_time"),
        data_quality=PROVIDER_BEST_EFFORT if freshness["usable"] else freshness["status"],
        reason=f"Commodity source event freshness={freshness['status']}; calendar is regular-hours only.",
        age_seconds=freshness.get("event_age_seconds"), stale_seconds=freshness.get("stale_after_seconds"),
        session_status=freshness["session_status"], freshness=freshness,
    )


def _status_for_latest(
    *,
    row_count: int,
    latest_fetched_at: datetime | None,
    now: datetime,
    stale_seconds: int,
    provider_status: str,
    session_status: str,
) -> tuple[str, bool, str, str, int | None, int]:
    if row_count <= 0:
        return (
            "empty",
            False,
            "empty",
            "No local resource rows are available for this target.",
            None,
            stale_seconds,
        )

    age = _age_seconds(now, latest_fetched_at)
    if age is None:
        return (
            "stale",
            False,
            "stale",
            "Latest resource row is missing fetched_at.",
            None,
            stale_seconds,
        )
    if age > stale_seconds:
        return (
            "stale",
            False,
            "stale",
            f"Latest resource row is {age}s old; threshold is {stale_seconds}s; session is {session_status}.",
            age,
            stale_seconds,
        )
    if provider_status == PROVIDER_BEST_EFFORT:
        return (
            "delayed",
            True,
            PROVIDER_BEST_EFFORT,
            f"Latest resource row is within threshold; provider is best-effort delayed; session is {session_status}.",
            age,
            stale_seconds,
        )
    return (
        "live",
        True,
        "ok",
        f"Latest resource row is within threshold; session is {session_status}.",
        age,
        stale_seconds,
    )


def _fx_health_status(
    freshness: FxFreshnessEvaluation,
    *,
    provider_status: str,
) -> tuple[str, bool, str, str]:
    reason = (
        f"FX freshness={freshness.status}; session={freshness.session_status}; "
        f"reasons={','.join(freshness.reason_codes)}."
    )
    if freshness.status == "missing":
        return "empty", False, "empty", reason
    if not freshness.usable:
        return "stale", False, freshness.status, reason
    if provider_status == PROVIDER_BEST_EFFORT or freshness.status in {
        "delayed",
        "latest_completed_session",
    }:
        return "delayed", True, PROVIDER_BEST_EFFORT, reason
    return "live", True, "ok", reason


def _split_symbols(symbols: str | None) -> list[str] | None:
    if not symbols:
        return None
    normalized: list[str] = []
    for symbol in symbols.split(","):
        item = normalize_resource_symbol(symbol)
        if item and item not in normalized:
            normalized.append(item)
    return normalized or None


def _split_intervals(intervals: str | None) -> list[str]:
    raw_values = intervals.split(",") if intervals else list(DEFAULT_HEALTH_INTERVALS)
    normalized: list[str] = []
    for value in raw_values:
        if not value.strip():
            continue
        interval = normalize_resource_interval(value)
        if interval not in normalized:
            normalized.append(interval)
    return normalized or list(DEFAULT_HEALTH_INTERVALS)


def _matching_resource_instruments(
    *,
    symbols: str | None,
    group: str | None,
):
    symbol_values = _split_symbols(symbols)
    if not symbol_values:
        return list_resource_instruments(group=group)

    instruments = []
    for symbol in symbol_values:
        instruments.extend(list_resource_instruments(group=group, symbol=symbol))
    return instruments


def _quote_entry(db: Session, *, instrument, now: datetime) -> ResourceSourceHealthEntry:
    session_status = _exchange_session_status(instrument.exchange, now)
    stale_seconds = _quote_stale_seconds(
        provider_status=instrument.provider_status,
        session_status=session_status,
    )
    query = (
        db.query(ResourceQuoteSnapshot)
        .filter(ResourceQuoteSnapshot.provider == instrument.provider)
        .filter(ResourceQuoteSnapshot.symbol == instrument.symbol)
        .filter(ResourceQuoteSnapshot.instrument_type == instrument.instrument_type)
        .filter(ResourceQuoteSnapshot.contract_key == instrument.contract_type)
    )
    row_count, latest_fetched_at = (
        query.with_entities(
            func.count(ResourceQuoteSnapshot.id),
            func.max(ResourceQuoteSnapshot.fetched_at),
        )
        .one()
    )
    latest = (
        query.options(load_only(*RESOURCE_QUOTE_HEALTH_COLUMNS))
        .filter(ResourceQuoteSnapshot.fetched_at == latest_fetched_at)
        .order_by(ResourceQuoteSnapshot.fetched_at.desc(), ResourceQuoteSnapshot.id.desc())
        .first()
        if latest_fetched_at is not None
        else None
    )
    latest_fetched_at = latest.fetched_at if latest else None
    if instrument.root_folder == "commodity":
        return _commodity_health_entry(instrument=instrument, latest=latest,
                                       row_count=row_count, now=now)
    if (instrument.exchange or "").strip().upper() == "FX":
        freshness = evaluate_fx_freshness(
            purpose="spot_quote",
            now=now,
            event_time=(latest.event_time or latest.fetched_at) if latest else None,
            fetched_at=latest.fetched_at if latest else None,
        )
        status, ok, data_quality, reason = _fx_health_status(
            freshness,
            provider_status=instrument.provider_status,
        )
        return ResourceSourceHealthEntry(
            resource="quote",
            provider=instrument.provider,
            target=instrument.symbol,
            status=status,
            ok=ok,
            row_count=row_count,
            latest_fetched_at=latest_fetched_at,
            latest_data_key=(
                latest.provider_symbol if latest else instrument.provider_symbol
            ),
            data_quality=data_quality,
            reason=reason,
            age_seconds=freshness.event_age_seconds,
            stale_seconds=freshness.stale_after_seconds,
            session_status=freshness.session_status,
            freshness=freshness.as_payload(),
        )
    status, ok, data_quality, reason, age_seconds, stale_seconds = _status_for_latest(
        row_count=row_count,
        latest_fetched_at=latest_fetched_at,
        now=now,
        stale_seconds=stale_seconds,
        provider_status=instrument.provider_status,
        session_status=session_status,
    )
    return ResourceSourceHealthEntry(
        resource="quote",
        provider=instrument.provider,
        target=instrument.symbol,
        status=status,
        ok=ok,
        row_count=row_count,
        latest_fetched_at=latest_fetched_at,
        latest_data_key=latest.provider_symbol if latest else instrument.provider_symbol,
        data_quality=data_quality,
        reason=reason,
        age_seconds=age_seconds,
        stale_seconds=stale_seconds,
        session_status=session_status,
    )


def _ohlcv_entry(
    db: Session,
    *,
    instrument,
    interval: str,
    now: datetime,
    coverage: dict | None = None,
    daily_limit: int = 1,
) -> ResourceSourceHealthEntry:
    session_status = _exchange_session_status(instrument.exchange, now)
    stale_seconds = RESOURCE_OHLCV_STALE_SECONDS_BY_INTERVAL[interval]
    query = (
        db.query(ResourceOhlcvBar)
        .filter(ResourceOhlcvBar.provider == instrument.provider)
        .filter(ResourceOhlcvBar.symbol == instrument.symbol)
        .filter(ResourceOhlcvBar.instrument_type == instrument.instrument_type)
        .filter(ResourceOhlcvBar.contract_key == instrument.contract_type)
        .filter(ResourceOhlcvBar.interval == interval)
    )
    row_count, latest_fetched_at = (
        query.with_entities(
            func.count(ResourceOhlcvBar.id),
            func.max(ResourceOhlcvBar.fetched_at),
        )
        .one()
    )
    is_fx = (instrument.exchange or "").strip().upper() == "FX"
    if interval == "1d" and (is_fx or instrument.root_folder == "commodity"):
        if is_fx:
            query = query.options(load_only(ResourceOhlcvBar.raw_payload_json))
        latest = next(iter(completed_daily_bars(
            query.options(load_only(*RESOURCE_OHLCV_HEALTH_COLUMNS)), limit=daily_limit, now=now, coverage=coverage,
        )), None)
    elif instrument.root_folder == "commodity":
        latest = query.options(load_only(*RESOURCE_OHLCV_HEALTH_COLUMNS)).order_by(
            ResourceOhlcvBar.bar_time.desc(), ResourceOhlcvBar.id.desc()
        ).first()
    else:
        latest = (
            query.options(load_only(*RESOURCE_OHLCV_HEALTH_COLUMNS))
            .filter(ResourceOhlcvBar.fetched_at == latest_fetched_at)
            .order_by(ResourceOhlcvBar.fetched_at.desc(), ResourceOhlcvBar.id.desc())
            .first()
            if latest_fetched_at is not None
            else None
        )
    latest_fetched_at = latest.fetched_at if latest else None
    if instrument.root_folder == "commodity" and interval == "1d":
        return _commodity_health_entry(instrument=instrument, latest=latest,
                                       row_count=row_count, now=now, interval=interval)
    if is_fx:
        data_date = (
            fx_daily_data_date(latest.bar_time, latest.raw_payload_json)
            if latest and interval == "1d"
            else None
        )
        freshness = evaluate_fx_freshness(
            purpose="daily_trend" if interval == "1d" else "spot_quote",
            now=now,
            event_time=latest.bar_time if latest else None,
            fetched_at=latest.fetched_at if latest else None,
            data_date=data_date,
        )
        status, ok, data_quality, reason = _fx_health_status(
            freshness,
            provider_status=instrument.provider_status,
        )
        return ResourceSourceHealthEntry(
            resource="ohlcv",
            provider=instrument.provider,
            target=f"{instrument.symbol}:{interval}",
            status=status,
            ok=ok,
            row_count=row_count,
            latest_fetched_at=latest_fetched_at,
            latest_data_key=latest.bar_time.isoformat() if latest else interval,
            data_quality=data_quality,
            reason=reason,
            age_seconds=freshness.event_age_seconds,
            stale_seconds=(
                freshness.stale_after_seconds
                if freshness.stale_after_seconds is not None
                else stale_seconds
            ),
            session_status=freshness.session_status,
            freshness=freshness.as_payload(),
        )
    status, ok, data_quality, reason, age_seconds, stale_seconds = _status_for_latest(
        row_count=row_count,
        latest_fetched_at=latest_fetched_at,
        now=now,
        stale_seconds=stale_seconds,
        provider_status=instrument.provider_status,
        session_status=session_status,
    )
    return ResourceSourceHealthEntry(
        resource="ohlcv",
        provider=instrument.provider,
        target=f"{instrument.symbol}:{interval}",
        status=status,
        ok=ok,
        row_count=row_count,
        latest_fetched_at=latest_fetched_at,
        latest_data_key=latest.bar_time.isoformat() if latest else interval,
        data_quality=data_quality,
        reason=reason,
        age_seconds=age_seconds,
        stale_seconds=stale_seconds,
        session_status=session_status,
    )


def _entry_status(entry: dict[str, Any]) -> str:
    return str(entry.get("status") or "unknown")


def _summary(entries: list[dict[str, Any]]) -> dict[str, int]:
    return summarize_source_health(
        entries,
        counted_statuses=("empty", "stale", "delayed", "error", "disabled"),
        error_statuses=ERROR_STATUSES,
        count_recent_errors=True,
    )


def build_resource_source_health(
    db: Session,
    *,
    provider: str | None = None,
    symbols: str | None = None,
    group: str | None = None,
    intervals: str | None = None,
    include_events: bool = True,
    max_entries: int | None = None,
    daily_limit: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or _now()
    interval_values = _split_intervals(intervals)
    instruments = _matching_resource_instruments(symbols=symbols, group=group)
    if provider:
        instruments = [item for item in instruments if item.provider == provider.strip().lower()]

    entries: list[dict[str, Any]] = []
    for instrument in instruments:
        if instrument.provider != YAHOO_CHART_PROVIDER:
            entries.append(
                ResourceSourceHealthEntry(
                    resource="provider",
                    provider=instrument.provider,
                    target=instrument.symbol,
                    status="disabled",
                    ok=False,
                    row_count=0,
                    data_quality="unsupported_provider",
                    reason=f"Unsupported resource provider {instrument.provider}.",
                ).to_dict()
            )
            continue

        entries.append(_quote_entry(db, instrument=instrument, now=now).to_dict())
        for interval in interval_values:
            window = {} if daily_limit and interval == "1d" else None
            entry = _ohlcv_entry(
                db, instrument=instrument, interval=interval, now=now,
                coverage=window, daily_limit=daily_limit or 1,
            ).to_dict()
            if window:
                entry["daily_coverage"] = window
            entries.append(entry)

    if include_events and entries:
        entries = enrich_source_health_entries(db, market="resource", entries=entries)

    if max_entries is not None:
        entries = entries[: max(1, min(max_entries, 500))]

    return {
        "kind": "resource_source_health",
        "generated_at": now.isoformat(),
        "filters": {
            "provider": provider,
            "symbols": _split_symbols(symbols),
            "group": group,
            "intervals": interval_values,
            "include_events": include_events,
            "max_entries": max_entries,
        },
        "summary": _summary(entries),
        "entries": entries,
    }
