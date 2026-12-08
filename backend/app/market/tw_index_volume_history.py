"""Fugle historical index turnover, reconstructed from consecutive TWD minute amounts."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from urllib.parse import parse_qs, urlsplit
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.db.models import RawFetchResult, SourceRegistry
from app.market.providers import fugle_http
from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day
from app.market.tw_current_market_capabilities import (
    FUGLE_INDEX_TURNOVER_HISTORY_SOURCE, FUGLE_INDEX_TURNOVER_INTRADAY_SOURCE, current_source_binding,
)
from app.market_data.contracts import MarketTradeValueObservation, SourceLineage
from app.market.tw_current_market_transaction import TaiwanCurrentMarketTransaction
from app.market_data.integration_contracts import RawFetchReceiptV1


_VENUES = {"TWSE": ("IX0001", "TWSE", "TSE"), "TPEX": ("IX0043", "TPEx", "OTC")}
_BINDING = current_source_binding(provider="fugle_marketdata", source=FUGLE_INDEX_TURNOVER_HISTORY_SOURCE)
_LIVE_BINDING = current_source_binding(provider="fugle_marketdata", source=FUGLE_INDEX_TURNOVER_INTRADAY_SOURCE)
_URL = fugle_http.BASE_URL.rsplit("/", 1)[0] + "/historical/candles/"


def _daily_prefixes(body: str, venue: str, days: set[date], minute: time, *, rejected_signatures=None) -> tuple[dict, dict]:
    """Index volume is per-minute TWD. Missing or conflicting buckets have no cumulative value."""
    payload = json.loads(body)
    symbol, exchange, market = _VENUES[venue]
    if not isinstance(payload, dict) or (payload.get("symbol"), payload.get("exchange"), payload.get("timeframe")) != (symbol, exchange, "1"):
        raise ValueError("FUGLE_HISTORICAL_INDEX_IDENTITY_MISMATCH")
    if payload.get("type", "INDEX") != "INDEX" or payload.get("market", market) != market or not isinstance(payload.get("data"), list):
        raise ValueError("FUGLE_HISTORICAL_INDEX_SCOPE_MISMATCH")
    buckets = {day: {} for day in days}
    reasons = {}
    for row in payload["data"]:
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            raise ValueError("FUGLE_INDEX_MINUTE_INVALID_CLOCK")
        stamp = datetime.fromisoformat(row["date"])
        if stamp.utcoffset() != timedelta(hours=8):
            raise ValueError("FUGLE_INDEX_MINUTE_INVALID_CLOCK")
        day, clock = stamp.date(), stamp.time()
        if day not in days or clock > minute:
            continue
        if stamp.second or stamp.microsecond or clock < time(9) or clock > time(13,30):
            reasons[day] = "FUGLE_INDEX_MINUTE_OUTSIDE_REGULAR_BUCKET"
        value = row.get("volume")
        if type(value) is not int or value < 0:
            reasons[day] = "FUGLE_INDEX_MINUTE_TURNOVER_INVALID"
        elif clock in buckets[day]:
            reasons[day] = "FUGLE_INDEX_MINUTE_DUPLICATE"
        else:
            buckets[day][clock] = value
    expected = (minute.hour - 9) * 60 + minute.minute + 1
    totals = {}
    for day, values in buckets.items():
        if len(values) != expected:
            reasons.setdefault(day, "FUGLE_INDEX_MINUTE_PREFIX_INCOMPLETE")
        if day not in reasons:
            totals[day] = sum(values.values())
        elif rejected_signatures is not None and reasons[day] == "FUGLE_INDEX_MINUTE_PREFIX_INCOMPLETE":
            observations = [(bucket.isoformat(), value) for bucket, value in sorted(values.items())]
            rejected_signatures[day] = sha256(json.dumps(observations).encode()).hexdigest()
    return totals, reasons


def _closed_minute(as_of: datetime) -> datetime | None:
    local = as_of.astimezone(TAIWAN_TZ)
    if not is_taiwan_trading_day(local.date()) or not time(9, 1) <= local.time() < time(13, 30):
        return None
    return local.replace(second=0, microsecond=0) - timedelta(minutes=1)


def _intraday_prefix(body: str, venue: str, minute: datetime) -> int:
    payload = json.loads(body)
    if payload.get("date") != minute.date().isoformat() or payload.get("type") != "INDEX":
        raise ValueError("FUGLE_INDEX_CURRENT_SESSION_MISMATCH")
    # A later source bucket witnesses the end of the compared bucket.
    end = minute + timedelta(minutes=1)
    if not any(datetime.fromisoformat(row["date"]) == end for row in payload["data"]):
        raise ValueError("FUGLE_INDEX_MINUTE_NOT_CLOSED")
    totals, gaps = _daily_prefixes(body, venue, {minute.date()}, minute.time())
    if gaps:
        raise ValueError(gaps[minute.date()])
    return totals[minute.date()]


def read_intraday_index_amounts(db: Session, as_of: datetime, *, rejected: dict | None = None) -> dict[str, MarketTradeValueObservation]:
    minute = _closed_minute(as_of)
    if minute is None:
        return {}
    result = {}
    for venue, (symbol, _, _) in _VENUES.items():
        url = f"{fugle_http.BASE_URL}/candles/{symbol}?timeframe=1&sort=asc"
        rows = (db.query(RawFetchResult).join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
               .filter(SourceRegistry.source_name == _LIVE_BINDING.source,
                       RawFetchResult.parser_version == _LIVE_BINDING.parser_version, RawFetchResult.url == url,
                       RawFetchResult.status_code == 200, RawFetchResult.method == "GET",
                       RawFetchResult.fetched_at >= (minute + timedelta(minutes=1)).astimezone(timezone.utc),
                       RawFetchResult.fetched_at <= as_of.astimezone(timezone.utc))
               .order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).yield_per(1))
        for raw in rows:
            reason = None
            if not raw.raw_text or sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash:
                reason = "FUGLE_INDEX_MINUTE_RECEIPT_DIGEST_MISMATCH"
            else:
                try:
                    total = _intraday_prefix(raw.raw_text, venue, minute)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    reason = str(exc)
            if reason:
                if rejected is not None:
                    rejected.setdefault(venue, {"raw_result_id": raw.id, "reason": reason})
                continue
            result[venue] = MarketTradeValueObservation(market="TW", venue=venue, trade_date=minute.date(), value=total,
                currency="TWD", scope=_LIVE_BINDING.trade_value_scope, semantics=_LIVE_BINDING.trade_value_semantics,
                lineage=SourceLineage(provider="fugle_marketdata", source=_LIVE_BINDING.source, authority="vendor",
                    raw_contract_version=_LIVE_BINDING.parser_version, raw_receipt_id=f"raw_fetch_result:{raw.id}",
                    fetched_at=raw.fetched_at.replace(tzinfo=timezone.utc), event_at=minute, content_hash=raw.content_hash))
            break
    return result


def refresh_intraday_index_amounts(db: Session, *, as_of: datetime) -> dict:
    minute = _closed_minute(as_of)
    if minute is None:
        return {"status": "not_applicable", "external_call_count": 0}
    existing = read_intraday_index_amounts(db, as_of)
    db.rollback()
    calls, refs, issues = 0, {}, {}
    for venue, (symbol, _, _) in _VENUES.items():
        if venue in existing:
            refs[venue] = existing[venue].lineage.raw_receipt_id
            continue
        response = fugle_http.read_fugle_http("candles", symbol, timeout_seconds=5)
        calls += response.external_calls
        received = datetime.now(timezone.utc)
        issue = response.error
        if not issue:
            try:
                _intraday_prefix(response.raw_text, venue, minute)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                issue = str(exc)
        if issue:
            issues[venue] = issue
        if response.external_calls:
            body = response.raw_text or ""
            rid = TaiwanCurrentMarketTransaction(db).retain_index_history_receipt(RawFetchReceiptV1(
                provider="fugle_marketdata", source=_LIVE_BINDING.source, resource_id=_LIVE_BINDING.descriptor.resource_id,
                parser_version=_LIVE_BINDING.parser_version, fetched_at=received, method="GET", status_code=response.status_code,
                url=f"{fugle_http.BASE_URL}/candles/{symbol}?timeframe=1&sort=asc", content_type="application/json",
                raw_text=body, content_hash=sha256(body.encode()).hexdigest(), error_message=issue))
            refs[venue] = f"raw_fetch_result:{rid}"
    return {"status": "partial" if issues else "completed", "comparison_minute": minute.isoformat(),
            "component_receipts": refs, "issues": issues, "external_call_count": calls}


def _next_history_check(day: date, received: datetime, retry_after_seconds: int = 0) -> datetime:
    from app.market.indices import TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
    publication = datetime.combine(day, time(16, 30), tzinfo=TAIWAN_TZ)
    due = publication if received < publication else received + timedelta(seconds=TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS)
    return max(due, received + timedelta(seconds=retry_after_seconds))


def history_acquisition_due(item: dict, visible_at: datetime) -> bool:
    if not item:
        return True
    return bool(item.get("amount") is None and item.get("retry_at") and datetime.fromisoformat(item["retry_at"]) <= visible_at)


def read_index_volume_history(db: Session, *, days: set[date], minute: time, visible_at: datetime) -> dict:
    """Read only receipts covering these sessions and visible at the evidence cutoff."""
    evidence = {venue: {} for venue in _VENUES}
    if not days:
        return evidence
    source_id = db.query(SourceRegistry.id).filter_by(source_name=FUGLE_INDEX_TURNOVER_HISTORY_SOURCE).scalar()
    if source_id is None:
        return evidence
    manifests = (db.query(RawFetchResult.id, RawFetchResult.url, RawFetchResult.fetched_at, RawFetchResult.content_hash,
                          RawFetchResult.status_code)
        .filter(RawFetchResult.source_id == source_id, RawFetchResult.parser_version == _BINDING.parser_version,
                RawFetchResult.fetched_at <= visible_at.astimezone(timezone.utc), RawFetchResult.status_code.in_([200,404]),
                RawFetchResult.method == "GET")
        .order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).all())
    earlier_source_revision = set()
    for rid, url, fetched, digest, status in manifests:
        for venue, (symbol, _, _) in _VENUES.items():
            if not url or not url.startswith(f"{_URL}{symbol}?"):
                continue
            params = parse_qs(urlsplit(url).query)
            if params.get("timeframe") != ["1"] or params.get("fields") != ["volume"]:
                continue
            try:
                first, last = date.fromisoformat(params["from"][0]), date.fromisoformat(params["to"][0])
            except (KeyError, IndexError, ValueError):
                continue
            needed = {day for day in days if first <= day <= last and evidence[venue].get(day, {}).get("amount") is None}
            if not needed:
                continue
            raw = db.get(RawFetchResult, rid)
            retry_after = 0
            # This receipt owner records provider retry metadata in its error details.
            if raw.error_message and raw.error_message.startswith('{"retry_after_seconds":'):
                try:
                    delay = json.loads(raw.error_message)["retry_after_seconds"]
                    if type(delay) is int and delay > 0:
                        retry_after = delay
                except (ValueError, KeyError, TypeError):
                    pass
            signatures = {}
            try:
                if status == 404:
                    raise ValueError("FUGLE_HISTORICAL_NO_DATA_FOR_RANGE")
                if not raw.raw_text or sha256(raw.raw_text.encode()).hexdigest() != digest:
                    raise ValueError("FUGLE_INDEX_MINUTE_RECEIPT_DIGEST_MISMATCH")
                totals, reasons = _daily_prefixes(raw.raw_text, venue, needed, minute, rejected_signatures=signatures)
            except (ValueError, TypeError) as exc:
                totals, reasons = {}, {day: str(exc) for day in needed}
            for day in needed:
                previous = evidence[venue].get(day)
                received = fetched.replace(tzinfo=timezone.utc)
                signature = "404" if status == 404 else signatures.get(day)
                if previous and day not in totals:
                    if signature != previous.get("rejected_signature"):
                        earlier_source_revision.add((venue, day))
                    if ((venue, day) not in earlier_source_revision and signature and previous.get("retry_at")
                            and datetime.fromisoformat(previous["fetched_at"]) >= _next_history_check(day, received, retry_after)):
                        # The recheck covered the same date, venue and prefix after the eligible retry time.
                        previous.update(retry_status="awaiting_changed_source_evidence", previous_raw_result_id=rid)
                        previous.pop("retry_at")
                    continue
                item = {"raw_result_id": rid, "source": FUGLE_INDEX_TURNOVER_HISTORY_SOURCE,
                    "fetched_at": received.isoformat(),
                    "amount": totals.get(day), "reason": reasons.get(day)}
                if previous:
                    item["latest_rejected_receipt"] = {k:previous[k] for k in ("raw_result_id","fetched_at","reason")}
                if reasons.get(day) in {"FUGLE_HISTORICAL_NO_DATA_FOR_RANGE","FUGLE_INDEX_MINUTE_PREFIX_INCOMPLETE"}:
                    item.update(retry_at=_next_history_check(day, received, retry_after).isoformat(),
                                rejected_signature=signature, retry_status="waiting_to_recheck")
                    if retry_after:
                        item["provider_retry_after_seconds"] = retry_after
                evidence[venue][day] = item
        if all(all(observations.get(day, {}).get("amount") is not None for day in days) for observations in evidence.values()):
            break
    return evidence


def refresh_taiwan_index_volume_history(db: Session, *, trade_dates: list[date], comparison_minute: str,
                                        after_venue: Callable[[str, int], None] | None = None) -> dict:
    """Fetch each missing venue once for the requested historical sessions; verify durable receipt readback."""
    now = datetime.now(timezone.utc)
    days = set(trade_dates)
    minute = time.fromisoformat(comparison_minute)
    if (not days or not time(9) <= minute <= time(13,30) or minute.second or minute.microsecond
            or any(not is_taiwan_trading_day(day) or day >= now.astimezone(TAIWAN_TZ).date() for day in days)):
        raise ValueError("Fugle historical volume needs past Taiwan sessions and a regular comparison minute")
    before = read_index_volume_history(db, days=days, minute=minute, visible_at=now)
    db.rollback()  # No DB read transaction crosses provider I/O.
    calls, refs, failures, attempted = 0, [], {}, set()
    retryable_venues, retry_delays = [], []
    for venue, (symbol, _, _) in _VENUES.items():
        missing = {day for day in days if history_acquisition_due(before[venue].get(day, {}), now)}
        if not missing:
            continue
        start, stop = min(missing), max(missing)
        attempted.update(missing)
        fetched = fugle_http.read_fugle_http("historical_index_candles", symbol, timeout_seconds=5,
                                            from_date=start, to_date=stop)
        calls += fetched.external_calls
        if (fetched.status_code in {408,429} or (fetched.status_code or 0) >= 500
                or (fetched.status_code is None and fetched.error and (
                    fetched.error.startswith("FUGLE_TRANSPORT") or fetched.error in {
                        "FUGLE_TIMEOUT", "FUGLE_PREVIOUS_TRANSPORT_IN_FLIGHT", "FUGLE_RATE_LIMITED"}))):
            retryable_venues.append(venue)
            cooldown = max(fetched.retry_after_seconds or 0, fugle_http.http_admission_status(historical=True)["cooldown_seconds"])
            if cooldown:
                retry_delays.append(cooldown)
        if not fetched.external_calls:
            failures[venue] = fetched.error
            if after_venue:
                after_venue(venue, fetched.external_calls)
            continue
        body = fetched.raw_text or ""
        issue = fetched.error
        if not issue:
            try:
                _, gaps = _daily_prefixes(body, venue, missing, minute)
                if gaps:
                    issue = "FUGLE_HISTORICAL_PARTIAL_WINDOW"
            except (ValueError, TypeError) as exc:
                issue = str(exc)
        receipt = RawFetchReceiptV1(provider="fugle_marketdata", source=FUGLE_INDEX_TURNOVER_HISTORY_SOURCE,
            resource_id=_BINDING.descriptor.resource_id, parser_version=_BINDING.parser_version,
            fetched_at=datetime.now(timezone.utc), method="GET", status_code=fetched.status_code,
            url=f"{_URL}{symbol}?timeframe=1&from={start}&to={stop}&fields=volume&sort=asc",
            content_type="application/json", raw_text=body, content_hash=sha256(body.encode()).hexdigest(),
            error_message=(json.dumps({"retry_after_seconds": fetched.retry_after_seconds, "code": issue})
                           if issue and fetched.retry_after_seconds and fetched.status_code in {200, 404} else issue))
        rid = TaiwanCurrentMarketTransaction(db).retain_index_history_receipt(receipt)
        refs.append(rid)
        if issue:
            failures[venue] = issue
        if after_venue:
            after_venue(venue, fetched.external_calls)
    after = read_index_volume_history(db, days=days, minute=minute, visible_at=datetime.now(timezone.utc))
    remaining = sorted(day for day in days if any(after[v].get(day, {}).get("amount") is None for v in _VENUES))
    timed_retries = [datetime.fromisoformat(item["retry_at"]) for venue in _VENUES for day in remaining
                     if (item := after[venue].get(day, {})).get("retry_at")]
    for venue in _VENUES:
        if venue not in retryable_venues and any(after[venue].get(day, {}).get("retry_at") for day in remaining):
            retryable_venues.append(venue)
    due = min(timed_retries) if timed_retries else None
    if retry_delays:
        provider_due = datetime.now(timezone.utc) + timedelta(seconds=max(retry_delays))
        due = max(due, provider_due) if due else provider_due
    existing_refs = {item["raw_result_id"] for venue in after.values() for item in venue.values()}
    return {"status": "partial" if remaining else "completed", "requested_dates": sorted(day.isoformat() for day in days),
        "attempted_dates": sorted(day.isoformat() for day in attempted), "remaining_dates": [x.isoformat() for x in remaining],
        "qualified_date_count": len(days)-len(remaining), "comparison_minute": comparison_minute,
        "external_call_count": calls, "raw_result_ids": sorted(existing_refs | set(refs)), "failures": failures,
        "retryable": bool(retryable_venues), "retryable_venues": retryable_venues,
        "next_retry_at": due.isoformat() if due else None,
        "date_limitations": {day.isoformat(): {v: after[v].get(day, {}).get("reason") or failures.get(v)
            for v in _VENUES if after[v].get(day, {}).get("amount") is None} for day in remaining}}
