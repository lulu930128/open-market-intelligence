from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta, timezone
from threading import RLock
from typing import Any

from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, load_only

from app.db.models import ProviderEvent, ResourceOhlcvBar, ResourceQuoteSnapshot, utc_now
from app.observability.provider_health import record_provider_event
from app.resource_market.contract import (
    YAHOO_CHART_PROVIDER,
    list_resource_instruments,
    normalize_resource_symbol,
    resource_provider_contract,
)
from app.resource_market.sources import (
    ResourceOhlcvRecord,
    ResourceQuoteRecord,
    fetch_yahoo_chart_payload_for_interval,
    normalize_resource_interval,
    parse_yahoo_ohlcv_records,
    parse_yahoo_quote_record,
)
from app.settings.market_data_subscription import (
    ALWAYS_ON_SUBSCRIPTION_MODES,
    MANUAL_REFRESH_SUBSCRIPTION_MODES,
    RESOURCE_QUOTE_INTERVALS,
    get_market_data_subscription_settings,
    market_data_subscription_skip_reason,
)


RESOURCE_DB_LOCK_RETRY_DELAYS_SECONDS = (0.15, 0.35, 0.75)
_RESOURCE_MARKET_WRITE_LOCK = RLock()


RESOURCE_QUOTE_READ_COLUMNS = (
    ResourceQuoteSnapshot.id,
    ResourceQuoteSnapshot.provider,
    ResourceQuoteSnapshot.exchange,
    ResourceQuoteSnapshot.symbol,
    ResourceQuoteSnapshot.provider_symbol,
    ResourceQuoteSnapshot.name,
    ResourceQuoteSnapshot.root_folder,
    ResourceQuoteSnapshot.group,
    ResourceQuoteSnapshot.asset_class,
    ResourceQuoteSnapshot.base_asset,
    ResourceQuoteSnapshot.quote_asset,
    ResourceQuoteSnapshot.instrument_type,
    ResourceQuoteSnapshot.contract_key,
    ResourceQuoteSnapshot.contract_month,
    ResourceQuoteSnapshot.last_price,
    ResourceQuoteSnapshot.bid_price,
    ResourceQuoteSnapshot.ask_price,
    ResourceQuoteSnapshot.open_price,
    ResourceQuoteSnapshot.high_price,
    ResourceQuoteSnapshot.low_price,
    ResourceQuoteSnapshot.previous_close,
    ResourceQuoteSnapshot.price_change,
    ResourceQuoteSnapshot.price_change_pct,
    ResourceQuoteSnapshot.volume,
    ResourceQuoteSnapshot.open_interest,
    ResourceQuoteSnapshot.event_time,
    ResourceQuoteSnapshot.source_url,
    ResourceQuoteSnapshot.fetched_at,
    ResourceQuoteSnapshot.created_at,
    ResourceQuoteSnapshot.updated_at,
)

RESOURCE_OHLCV_READ_COLUMNS = (
    ResourceOhlcvBar.id,
    ResourceOhlcvBar.provider,
    ResourceOhlcvBar.exchange,
    ResourceOhlcvBar.symbol,
    ResourceOhlcvBar.provider_symbol,
    ResourceOhlcvBar.name,
    ResourceOhlcvBar.root_folder,
    ResourceOhlcvBar.group,
    ResourceOhlcvBar.asset_class,
    ResourceOhlcvBar.base_asset,
    ResourceOhlcvBar.quote_asset,
    ResourceOhlcvBar.instrument_type,
    ResourceOhlcvBar.contract_key,
    ResourceOhlcvBar.contract_month,
    ResourceOhlcvBar.interval,
    ResourceOhlcvBar.bar_time,
    ResourceOhlcvBar.open_price,
    ResourceOhlcvBar.high_price,
    ResourceOhlcvBar.low_price,
    ResourceOhlcvBar.close_price,
    ResourceOhlcvBar.volume,
    ResourceOhlcvBar.open_interest,
    ResourceOhlcvBar.source_url,
    ResourceOhlcvBar.fetched_at,
    ResourceOhlcvBar.created_at,
    ResourceOhlcvBar.updated_at,
)


def get_resource_provider_contract() -> dict[str, Any]:
    return resource_provider_contract()


def list_supported_resource_instruments(
    *,
    root_folder: str | None = None,
    group: str | None = None,
    symbol: str | None = None,
) -> list[dict[str, Any]]:
    return [
        instrument.to_dict()
        for instrument in list_resource_instruments(
            root_folder=root_folder,
            group=group,
            symbol=symbol,
        )
    ]


def _split_symbols(symbols: str | None) -> list[str] | None:
    if not symbols:
        return None
    normalized: list[str] = []
    for symbol in symbols.split(","):
        item = normalize_resource_symbol(symbol)
        if item and item not in normalized:
            normalized.append(item)
    return normalized or None


def _supported_instrument_for_symbol(symbol: str | None):
    if not symbol:
        return None
    matches = list_resource_instruments(symbol=symbol)
    return matches[0] if len(matches) == 1 else None


def _apply_supported_instrument_scope(query, model, symbol_values: list[str] | None):
    if not symbol_values:
        return query

    query = query.filter(model.provider == YAHOO_CHART_PROVIDER)
    if len(symbol_values) == 1:
        instrument = _supported_instrument_for_symbol(symbol_values[0])
        if instrument is not None:
            query = query.filter(model.instrument_type == instrument.instrument_type)
            query = query.filter(model.contract_key == instrument.contract_type)
    return query


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _short_status_message(value: str | None, *, max_length: int = 260) -> str | None:
    if not value:
        return None
    normalized = " ".join(str(value).split())
    if "database is locked" in normalized.lower():
        return "database is locked"
    return normalized if len(normalized) <= max_length else f"{normalized[:max_length - 1]}…"


def _is_sqlite_locked_error(error: OperationalError) -> bool:
    return "database is locked" in str(error).lower()


def _write_with_retry(db: Session, action):
    last_error: OperationalError | None = None
    for attempt, delay_seconds in enumerate((*RESOURCE_DB_LOCK_RETRY_DELAYS_SECONDS, 0.0)):
        try:
            with _RESOURCE_MARKET_WRITE_LOCK:
                result = action()
                db.commit()
                return result
        except OperationalError as exc:
            db.rollback()
            if not _is_sqlite_locked_error(exc) or attempt >= len(RESOURCE_DB_LOCK_RETRY_DELAYS_SECONDS):
                raise
            last_error = exc
            time.sleep(delay_seconds)

    if last_error is not None:
        raise last_error
    return None


def resource_quote_to_public_dict(row: ResourceQuoteSnapshot) -> dict[str, Any]:
    return {column.key: getattr(row, column.key) for column in RESOURCE_QUOTE_READ_COLUMNS}


def resource_ohlcv_bar_to_public_dict(row: ResourceOhlcvBar) -> dict[str, Any]:
    result = {column.key: getattr(row, column.key) for column in RESOURCE_OHLCV_READ_COLUMNS}
    if row.interval == "1d":
        from .source_health import daily_bar_data_date
        label = daily_bar_data_date(row)
        result["data_date"] = label.isoformat() if label else None
    return result


def _refresh_status(
    *,
    requested_count: int,
    refreshed_count: int,
    error_count: int,
    skipped_count: int,
) -> str:
    if error_count > 0 and refreshed_count > 0:
        return "partial_success"
    if error_count > 0:
        return "error"
    if refreshed_count > 0:
        return "success"
    if skipped_count > 0 or requested_count == 0:
        return "empty"
    return "empty"


def _record_event(
    db: Session,
    *,
    resource: str,
    target: str,
    status: str,
    message: str | None = None,
    error_message: str | None = None,
    source_url: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        _write_with_retry(
            db,
            lambda: record_provider_event(
                db,
                market="resource",
                provider=YAHOO_CHART_PROVIDER,
                resource=resource,
                target=target,
                status=status,
                event_type="refresh",
                source_url=source_url,
                message=_short_status_message(message),
                error_message=_short_status_message(error_message),
                detail=detail,
                commit=False,
            ),
        )
    except Exception:
        db.rollback()


def _matching_resource_instruments(symbols: str | None) -> list:
    symbol_values = _split_symbols(symbols)
    if not symbol_values:
        return list_resource_instruments()

    instruments = []
    for symbol in symbol_values:
        matches = list_resource_instruments(symbol=symbol)
        instruments.extend(matches)
    return instruments


def _resource_insert(db: Session, table):
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql_insert(table)
    if dialect == "sqlite":
        return sqlite_insert(table)
    raise ValueError(f"Unsupported resource store {dialect}")


def _upsert_resource_quote(db: Session, record: ResourceQuoteRecord) -> None:
    from .source_health import _as_utc
    if record.last_price is None or not math.isfinite(record.last_price) or not record.event_time:
        raise ValueError("resource_quote_price_or_event_time_missing")
    if _as_utc(record.event_time) > _as_utc(utc_now()) + timedelta(minutes=5):
        raise ValueError("resource_quote_event_time_in_future")
    values = {
        "exchange": record.exchange,
        "provider_symbol": record.provider_symbol,
        "name": record.name,
        "root_folder": record.root_folder,
        "group": record.group,
        "asset_class": record.asset_class,
        "base_asset": record.base_asset,
        "quote_asset": record.quote_asset,
        "last_price": record.last_price,
        "bid_price": record.bid_price,
        "ask_price": record.ask_price,
        "open_price": record.open_price,
        "high_price": record.high_price,
        "low_price": record.low_price,
        "previous_close": record.previous_close,
        "price_change": record.price_change,
        "price_change_pct": record.price_change_pct,
        "volume": record.volume,
        "open_interest": record.open_interest,
        "event_time": record.event_time,
        "source_url": record.source_url,
        "raw_payload_json": _json_dumps(record.raw_payload),
        "fetched_at": record.fetched_at,
        "updated_at": utc_now(),
    }
    table = ResourceQuoteSnapshot.__table__
    stmt = _resource_insert(db, table).values(
        provider=record.provider, symbol=record.symbol, instrument_type=record.instrument_type,
        contract_key=record.contract_key, **values,
    )
    # Compare at conflict time, including concurrent writers in other processes.
    old, new = table.c, stmt.excluded
    stmt = stmt.on_conflict_do_update(
        index_elements=["provider", "symbol", "instrument_type", "contract_key"],
        set_={key: new[key] for key in values},
        where=(old.event_time.is_(None) | (new.event_time > old.event_time)
               | ((new.event_time == old.event_time) & (new.fetched_at >= old.fetched_at))),
    ).returning(old.id)
    if db.connection().execute(stmt).scalar_one_or_none() is None:
        raise ValueError("resource_quote_event_time_regressed")


def _resource_ohlcv_values(record: ResourceOhlcvRecord) -> dict[str, Any]:
    return {
        "provider": record.provider,
        "exchange": record.exchange,
        "symbol": record.symbol,
        "provider_symbol": record.provider_symbol,
        "name": record.name,
        "root_folder": record.root_folder,
        "group": record.group,
        "asset_class": record.asset_class,
        "base_asset": record.base_asset,
        "quote_asset": record.quote_asset,
        "instrument_type": record.instrument_type,
        "contract_key": record.contract_key,
        "interval": record.interval,
        "bar_time": record.bar_time,
        "open_price": record.open_price,
        "high_price": record.high_price,
        "low_price": record.low_price,
        "close_price": record.close_price,
        "volume": record.volume,
        "open_interest": record.open_interest,
        "source_url": record.source_url,
        "raw_payload_json": _json_dumps(record.raw_payload),
        "fetched_at": record.fetched_at,
        "updated_at": utc_now(),
    }


def _upsert_resource_ohlcv_many(db: Session, records: list[ResourceOhlcvRecord]) -> int:
    if not records:
        return 0
    # Deduplicate before PostgreSQL multi-row INSERT and lock in key order.
    identity = ("provider", "symbol", "instrument_type", "contract_key", "interval", "bar_time")
    unique = {}
    for record in records:
        values = _resource_ohlcv_values(record)
        key = tuple(values[name] for name in identity)
        if key not in unique or values["fetched_at"] >= unique[key]["fetched_at"]:
            unique[key] = values
    rows = [unique[key] for key in sorted(unique)]
    table = ResourceOhlcvBar.__table__
    stmt = _resource_insert(db, table)
    stmt = stmt.on_conflict_do_update(
        index_elements=identity,
        set_={key: stmt.excluded[key] for key in rows[0] if key not in identity},
        where=stmt.excluded.fetched_at >= table.c.fetched_at,
    ).returning(table.c.id)
    # SQLAlchemy pages executemany RETURNING within the driver's bind limit.
    return len(db.connection().execute(stmt, rows).all())


def list_latest_resource_quotes(
    db: Session,
    *,
    provider: str | None = None,
    symbols: str | None = None,
    group: str | None = None,
    limit: int = 100,
) -> list[ResourceQuoteSnapshot]:
    query = db.query(ResourceQuoteSnapshot).options(load_only(*RESOURCE_QUOTE_READ_COLUMNS))
    if provider:
        query = query.filter(ResourceQuoteSnapshot.provider == provider.strip().lower())
    symbol_values = _split_symbols(symbols)
    if symbol_values:
        query = query.filter(ResourceQuoteSnapshot.symbol.in_(symbol_values))
        if not provider:
            query = _apply_supported_instrument_scope(query, ResourceQuoteSnapshot, symbol_values)
    if group:
        query = query.filter(ResourceQuoteSnapshot.group == group.strip().lower())
    return (
        query.order_by(ResourceQuoteSnapshot.fetched_at.desc(), ResourceQuoteSnapshot.symbol.asc())
        .limit(limit)
        .all()
    )


def list_resource_ohlcv_bars(
    db: Session,
    *,
    provider: str | None = None,
    symbols: str | None = None,
    group: str | None = None,
    interval: str | None = None,
    limit: int = 500,
    coverage: dict | None = None,
) -> list[ResourceOhlcvBar]:
    query = db.query(ResourceOhlcvBar).options(load_only(*RESOURCE_OHLCV_READ_COLUMNS))
    if provider:
        query = query.filter(ResourceOhlcvBar.provider == provider.strip().lower())
    symbol_values = _split_symbols(symbols)
    if symbol_values:
        query = query.filter(ResourceOhlcvBar.symbol.in_(symbol_values))
        if not provider:
            query = _apply_supported_instrument_scope(query, ResourceOhlcvBar, symbol_values)
    if group:
        query = query.filter(ResourceOhlcvBar.group == group.strip().lower())
    if interval:
        query = query.filter(ResourceOhlcvBar.interval == interval.strip())
        if interval.strip() == "1d":
            from . import source_health
            # Only FX needs the provider's session timezone. Historical metal
            # payloads may repeat a whole chart on every bar.
            if not symbol_values or any(
                not (item := _supported_instrument_for_symbol(symbol)) or item.exchange == "FX"
                for symbol in symbol_values
            ):
                query = query.options(load_only(ResourceOhlcvBar.raw_payload_json))
            return source_health.completed_daily_bars(
                query, limit=limit, now=source_health._now(), coverage=coverage,
            )
    return (
        query.order_by(ResourceOhlcvBar.bar_time.desc(), ResourceOhlcvBar.symbol.asc())
        .limit(limit)
        .all()
    )


def list_fx_daily_closes(
    db: Session, *, symbol: str, limit: int = 21, coverage: dict | None = None,
) -> list[tuple[date, float]]:
    """Released FX closes only, newest first. Never use these as OHLC candles."""
    from .source_health import completed_fx_closes
    instrument = _supported_instrument_for_symbol(symbol)
    if not instrument or instrument.exchange != "FX" or not 1 <= limit <= 5000:
        raise ValueError("A registered FX pair and window of 1-5000 sessions are required.")
    query = db.query(ResourceOhlcvBar).filter_by(
        symbol=instrument.symbol, exchange="FX", interval="1d",
    )
    query = _apply_supported_instrument_scope(query, ResourceOhlcvBar, [instrument.symbol])
    return completed_fx_closes(query, limit=limit, now=utc_now(), coverage=coverage)


def _daily_range(limit: int) -> str:
    # The provider silently switches daily requests with range=max to monthly.
    # Reserve history for nulls and rejected prices, then count the actual rows.
    if limit <= 120:
        return "2y"
    if limit <= 500:
        return "5y"
    return "10y" if limit <= 1000 else "30y"


def _daily_window_records(records: list[ResourceOhlcvRecord], limit: int):
    from .source_health import daily_price_valid, released_daily_date
    dates = set()
    for index in range(len(records) - 1, -1, -1):
        row = records[index]
        label = released_daily_date(row)
        if label and daily_price_valid(row):
            dates.add(label)
            if len(dates) >= limit:
                return records[index:]
    return records


def _persist_resource_bars(db: Session, records: list[ResourceOhlcvRecord]) -> int:
    """Retain the original availability of unchanged, already released daily facts."""
    if not records or records[0].interval != "1d":
        return _upsert_resource_ohlcv_many(db, records)
    from .source_health import _as_utc, released_daily_date
    first = records[0]
    previous = db.query(ResourceOhlcvBar).populate_existing().filter_by(
        provider=first.provider, symbol=first.symbol, instrument_type=first.instrument_type,
        contract_key=first.contract_key, interval="1d",
    ).filter(ResourceOhlcvBar.bar_time.between(first.bar_time, records[-1].bar_time))
    if first.exchange != "FX":
        previous = previous.options(load_only(*RESOURCE_OHLCV_READ_COLUMNS))
    facts = ("open_price", "high_price", "low_price", "close_price", "volume", "open_interest")
    existing = {_as_utc(row.bar_time): row for row in previous}
    changes = []
    for row in records:
        prior = existing.get(row.bar_time)
        if prior is not None and all(getattr(prior, name) == getattr(row, name) for name in facts):
            label = released_daily_date(prior)
            if label and label == released_daily_date(row):
                continue
        changes.append(row)
    return _upsert_resource_ohlcv_many(db, changes)


def _refresh_resource_series(
    db: Session, *, symbols: str | None, interval: str, limit: int,
    quote: bool, bars: bool, timeout_seconds: int | None = None,
    allowed_modes: frozenset[str] = MANUAL_REFRESH_SUBSCRIPTION_MODES,
) -> dict[str, Any]:
    """One provider request per instrument, independent subscribed outputs."""
    interval = normalize_resource_interval(interval)
    instruments = _matching_resource_instruments(symbols)
    refreshed = skipped = attempts = writes = 0
    warnings = []
    errors = []
    events = []
    coverage = {}
    outputs = []
    for instrument in instruments:
        owns_read = not db.in_transaction()
        resources = []
        for resource, requested in (("quote", quote), ("ohlcv", bars)):
            if not requested:
                continue
            reason = market_data_subscription_skip_reason(
                db, key=instrument.key, resource=resource, allowed_modes=allowed_modes,
            )
            if instrument.provider != YAHOO_CHART_PROVIDER:
                reason = f"unsupported provider {instrument.provider}"
            if reason:
                warnings.append(f"{instrument.symbol} {resource}: {reason}")
            else:
                resources.append(resource)
        if owns_read and db.in_transaction():
            # Do not keep an implicit PostgreSQL policy read open over network I/O.
            db.rollback()
        if not resources:
            skipped += 1
            continue
        options = {}
        if interval == "1d":
            options["range_value"] = _daily_range(limit) if "ohlcv" in resources else "5d"
        if timeout_seconds is not None:
            options["timeout_seconds"] = timeout_seconds
        try:
            attempts += 1
            payload, source_url = fetch_yahoo_chart_payload_for_interval(
                instrument=instrument, interval=interval, **options,
            )
            failure = None
        except Exception as exc:
            failure = _short_status_message(str(exc)) or "Resource provider request failed."
        for resource in resources:
            target = instrument.symbol if resource == "quote" else f"{instrument.symbol}:{interval}"
            event = {"resource": resource, "target": target}
            detail = {"symbol": instrument.symbol, "provider_symbol": instrument.provider_symbol}
            try:
                if failure:
                    raise ValueError(failure)
                if resource == "quote":
                    record = parse_yahoo_quote_record(
                        payload, instrument=instrument, source_url=source_url,
                    )
                    _write_with_retry(db, lambda: _upsert_resource_quote(db, record))
                    count = 1
                    writes += 1
                    outputs.append("quote.snapshot")
                else:
                    records = parse_yahoo_ohlcv_records(
                        payload, instrument=instrument, interval=interval, source_url=source_url,
                        limit=None if interval == "1d" else limit,
                    )
                    if interval == "1d":
                        records = _daily_window_records(records, limit)
                    written = _write_with_retry(db, lambda: _persist_resource_bars(db, records))
                    writes += written
                    count = len(records)
                    detail.update(interval=interval, row_count=count, written_count=written)
                    if interval == "1d":
                        window = {}
                        list_resource_ohlcv_bars(db, symbols=instrument.symbol,
                                                 interval=interval, limit=limit, coverage=window)
                        coverage[instrument.symbol] = window
                        detail.update(window)
                        if window["coverage_status"] != "complete":
                            warnings.append(
                                f"{instrument.symbol}: qualified daily bars {window['qualified_bars']}/{limit}, "
                                f"invalid OHLC {window['invalid_ohlc_count']}, "
                                f"latest {window.get('latest_data_date')}, expected {window.get('expected_data_date')}"
                            )
                        if window["qualified_bars"]:
                            outputs.append("daily.ohlcv")
                    if not records:
                        kind = "daily bars" if interval == "1d" else "bars"
                        warnings.append(f"{instrument.symbol}: requested {kind} missing from provider response")
                refreshed += count
                events.append({**event, "status": "success" if count else "empty",
                               "source_url": source_url, "detail": detail})
            except Exception as exc:
                db.rollback()
                message = _short_status_message(str(exc)) or "Resource refresh failed."
                errors.append({"symbol": instrument.symbol, "resource": resource, "message": message})
                events.append({**event, "status": "error", "error_message": message, "detail": detail})

    for event in events:
        _record_event(db, **event)
    status = _refresh_status(
        requested_count=len(instruments), refreshed_count=refreshed,
        error_count=len(errors), skipped_count=skipped,
    )
    if status == "success" and (warnings or skipped):
        status = "partial_success"
    return {
        "status": status, "provider": YAHOO_CHART_PROVIDER,
        "resource": "quote" if quote else "ohlcv",
        "requested_count": len(instruments), "refreshed_count": refreshed,
        "written_count": writes,
        "error_count": len(errors), "skipped_count": skipped,
        "warnings": warnings, "errors": errors, "external_fetches": attempts,
        "produces": list(dict.fromkeys(outputs)), "daily_coverage": coverage,
        **({"interval": interval} if bars else {}),
        "message": "Yahoo chart resource refresh processed.",
    }


def refresh_due_resource_subscriptions(db: Session, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Scheduled only. Use existing provider receipts across restarts, including failed attempts."""
    from .source_health import SESSION_OPEN, build_resource_source_health

    if db.in_transaction():
        raise ValueError("Scheduled refresh requires an idle owner session.")
    now = now or utc_now()
    settings = get_market_data_subscription_settings(db=db)
    policies = {
        item.key: item for item in settings.items
        if item.market == "resource" and item.mode in ALWAYS_ON_SUBSCRIPTION_MODES
    }
    scheduled = []
    for instrument in list_resource_instruments():
        policy = policies.get(instrument.key)
        if not policy or instrument.provider != YAHOO_CHART_PROVIDER:
            continue
        symbol = instrument.symbol
        health = build_resource_source_health(db, symbols=symbol, intervals="1d", now=now, include_events=False)
        due = set()
        for entry in health["entries"]:
            resource = entry["resource"]
            if not policy.resources.get(resource) or resource not in {"quote", "ohlcv"}:
                continue
            if entry["ok"] and (resource == "ohlcv" or entry["session_status"] != SESSION_OPEN):
                continue
            key = "background_quote_seconds" if resource == "quote" else "ohlcv_seconds"
            interval = timedelta(seconds=policy.intervals.get(key, RESOURCE_QUOTE_INTERVALS[key]))
            last = db.query(ProviderEvent.event_time).filter_by(
                market="resource", provider=instrument.provider, resource=resource,
                target=entry["target"], event_type="refresh",
            ).order_by(ProviderEvent.event_time.desc(), ProviderEvent.id.desc()).limit(1).scalar()
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if last is None or last <= now - interval:
                due.add(resource)
        if due:
            scheduled.append((symbol, due))
    db.rollback()
    results = []
    for symbol, due in scheduled:
        daily = "ohlcv" in due
        results.append(_refresh_resource_series(
            db, symbols=symbol, interval="1d" if daily else "1m",
            limit=120, quote="quote" in due, bars=daily,
            allowed_modes=ALWAYS_ON_SUBSCRIPTION_MODES,
        ))
    return results


def refresh_resource_quotes(
    db: Session, *, symbols: str | None = None, answer_refresh: bool = False,
    include_daily: bool = False, timeout_seconds: int | None = None,
    required_bars: int = 120,
) -> dict[str, Any]:
    return _refresh_resource_series(
        db, symbols=symbols, interval="1d" if answer_refresh or include_daily else "1m",
        limit=required_bars, quote=True, bars=include_daily, timeout_seconds=timeout_seconds,
    )


def refresh_resource_ohlcv(
    db: Session, *, symbols: str | None = None, interval: str = "15m", limit: int = 120,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    return _refresh_resource_series(
        db, symbols=symbols, interval=interval, limit=limit, quote=False, bars=True,
        timeout_seconds=timeout_seconds,
    )


def refresh_resource_for_answer(
    db: Session, *, symbol: str, allow_external_fetch: bool,
    realtime_policy: str, before_answer: bool, budget: dict[str, int],
    requested_capabilities: tuple[str, ...],
    required_bars: int = 120, refresh_latest: bool = False,
) -> dict[str, Any]:
    """One explicit, authorized command; all ordinary resource readers stay pure."""
    from app.resource_market.source_health import build_resource_source_health

    receipt: dict[str, Any] = {"tool": "resource.refresh_quote_daily", "status": "skipped",
                               "external_fetches": 0, "writes_cache": False}
    def skip(reason):
        return {**receipt, "reason": reason}
    if not allow_external_fetch or realtime_policy not in {"prefer_live", "require_live"} or not before_answer:
        return skip("external_refresh_not_authorized")
    if any(budget.get(key, 0) <= 0 for key in ("max_calls", "max_external_fetches", "max_total_seconds")):
        return skip("tool_budget_exhausted")
    instruments = list_resource_instruments(symbol=symbol)
    if not symbol.strip() or len(instruments) != 1:
        return skip("unsupported_resource")
    instrument = instruments[0]
    if not {"quote.snapshot", "daily.ohlcv"}.intersection(requested_capabilities):
        return skip("no_quote_or_daily_capability_selected")
    selected = {"quote.snapshot": "quote", "daily.ohlcv": "ohlcv"}
    needed = {cap for cap, resource in selected.items()
              if cap in requested_capabilities
              and not market_data_subscription_skip_reason(db, key=instrument.key, resource=resource)}
    if not needed:
        return skip("selected_subscription_disabled")
    if not refresh_latest:
        health = build_resource_source_health(db, symbols=instrument.symbol, intervals="1d", include_events=False)
        entries = {entry["resource"]: entry for entry in health["entries"]}
        if entries.get("quote", {}).get("ok"):
            needed.discard("quote.snapshot")
        if "daily.ohlcv" in needed and entries.get("ohlcv", {}).get("ok"):
            coverage = {}
            list_resource_ohlcv_bars(db, symbols=instrument.symbol, interval="1d",
                                     limit=required_bars, coverage=coverage)
            if coverage.get("coverage_status") == "complete":
                needed.discard("daily.ohlcv")
    if not needed:
        return skip("selected_evidence_within_session_target")
    if "quote.snapshot" in needed:
        result = refresh_resource_quotes(
            db, symbols=instrument.symbol, answer_refresh=True,
            include_daily="daily.ohlcv" in needed, required_bars=required_bars,
            timeout_seconds=budget["max_total_seconds"],
        )
    else:
        result = refresh_resource_ohlcv(
            db, symbols=instrument.symbol, interval="1d", limit=required_bars,
            timeout_seconds=budget["max_total_seconds"],
        )
    after = build_resource_source_health(db, symbols=instrument.symbol, intervals="1d", include_events=False)
    return {**receipt, "status": result["status"], "external_fetches": result.get("external_fetches", 1),
            "writes_cache": result.get("written_count", result["refreshed_count"]) > 0, "result_summary": result,
            "freshness_after": after, "produces": result.get("produces", [])}


def refresh_resource_market_snapshot(
    db: Session,
    *,
    symbols: str | None = None,
    intervals: str | None = None,
    limit: int = 120,
) -> dict[str, Any]:
    interval_values = [
        normalize_resource_interval(value)
        for value in (intervals or "1m,15m").split(",")
        if value.strip()
    ]
    if not interval_values:
        interval_values = ["15m"]

    results = [refresh_resource_quotes(db, symbols=symbols)]
    for interval in dict.fromkeys(interval_values):
        results.append(
            refresh_resource_ohlcv(
                db,
                symbols=symbols,
                interval=interval,
                limit=limit,
            )
        )

    requested_count = sum(int(result["requested_count"]) for result in results)
    refreshed_count = sum(int(result["refreshed_count"]) for result in results)
    error_count = sum(int(result["error_count"]) for result in results)
    skipped_count = sum(int(result["skipped_count"]) for result in results)
    status = _refresh_status(
        requested_count=requested_count, refreshed_count=refreshed_count,
        error_count=error_count, skipped_count=skipped_count,
    )
    if status == "success" and any(item["status"] != "success" for item in results):
        status = "partial_success"
    return {
        "status": status,
        "provider": YAHOO_CHART_PROVIDER,
        "resource": "snapshot",
        "requested_count": requested_count,
        "refreshed_count": refreshed_count,
        "error_count": error_count,
        "skipped_count": skipped_count,
        "warnings": [
            warning
            for result in results
            for warning in result.get("warnings", [])
        ],
        "errors": [
            error
            for result in results
            for error in result.get("errors", [])
        ],
        "results": results,
        "message": "Resource market snapshot refreshed from Yahoo chart.",
    }
