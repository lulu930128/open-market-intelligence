"""US batch acquisition port: paginated IO, canonical conversion, no DB writes."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from time import monotonic, sleep
import requests

from app.config import settings
from app.observability.provider_http import ProviderHttpError
from app.market_data.contracts import BarFinalization
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import AcquisitionSummary, AcquisitionStatus, AcquisitionResourceAttempt, RawFetchReceiptV1
from app.us_market.market_data.descriptors import ALPACA_BATCH_DAILY_RESOURCE_ID, ALPACA_ACTIONS_RESOURCE_ID, ALPACA_MINUTE_RESOURCE_ID, ALPACA_BATCH_MINUTE_DESCRIPTOR
from app.us_market.providers.alpaca import fetch_alpaca_batch_page
from app.us_market.providers.canonical import canonical_alpaca_stock_bars_payload


@dataclass(frozen=True)
class HistoryPage:
    acquisition: BarAcquisitionResult
    events: tuple[dict, ...]
    next_page_token: str | None
    parse_seconds: float = 0.0


def daily_symbol_batches(symbols, *, day, max_symbols, minute_window=None):
    """Partition the dated demand by the admitted source capacity."""
    if max_symbols < 1:
        raise ValueError("US_HISTORY_BATCH_CAPACITY_INVALID")
    batch = []
    for symbol in symbols:
        if len(batch) == max_symbols:
            yield batch
            batch = []
        batch.append(symbol)
    if batch:
        yield batch


def history_pages(requirement, plan, *, instruments, fetcher=None, page_token=None, read_cached_page=None, minute_window=None):
    """Yield committed-page candidates within one shared-planner call/time budget."""
    if plan.requirement != requirement or plan.unfillable or len(plan.routes) != 1:
        raise ValueError("US_HISTORY_PLAN_UNFILLABLE")
    route = plan.routes[0]
    if not route.fetch_allowed or not instruments or len(instruments) > route.max_symbols:
        raise ValueError("US_HISTORY_PLAN_BOUNDS_INVALID")
    actions = route.resource_id == ALPACA_ACTIONS_RESOURCE_ID
    minutes = route.resource_id == ALPACA_BATCH_MINUTE_DESCRIPTOR.resource_id
    if bool(minute_window) != minutes or not (actions or minutes or route.resource_id == ALPACA_BATCH_DAILY_RESOURCE_ID):
        raise ValueError("US_HISTORY_RESOURCE_UNSUPPORTED")
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE, us_session_close_time
    end_at = datetime.combine(requirement.to_date, us_session_close_time(requirement.to_date), US_MARKET_TIMEZONE)
    started, seen, calls, page_attempts = monotonic(), set(), 0, 0
    page_io_seconds = 0.
    while True:
        remaining = route.timeout_seconds - (monotonic() - started)
        if remaining < 1:
            raise TimeoutError("US_HISTORY_PAGE_TIME_BUDGET")
        token_key = page_token or ""
        if token_key in seen:
            raise ValueError("ALPACA_REPEATED_PAGE_TOKEN")
        arguments = dict(symbols=tuple(instruments), start=requirement.from_date, end=requirement.to_date,
                         resource="corporate_actions" if actions else "bars", page_token=page_token, end_at=end_at)
        if minutes:
            first, stop = minute_window
            if (first >= stop or stop > requirement.requested_at - timedelta(minutes=15)
                    or first.astimezone(US_MARKET_TIMEZONE).date() != requirement.from_date
                    or stop.astimezone(US_MARKET_TIMEZONE).date() != requirement.to_date):
                raise ValueError("ALPACA_MINUTE_WINDOW_UNRELEASED_OR_OUT_OF_SCOPE")
            arguments.update(start_at=first, end_at=stop - timedelta(microseconds=1))
        cached = read_cached_page(**arguments) if read_cached_page is not None else None
        try:
            if cached is not None:
                payload, url, fetched = cached
            else:
                if calls >= route.max_external_calls:
                    raise ValueError("US_HISTORY_PAGE_CALL_BUDGET")
                calls += 1
                page_attempts += 1
                io_started = monotonic()
                try:
                    payload, url = (fetcher or fetch_alpaca_batch_page)(**arguments,
                        api_key_id=settings.alpaca_api_key_id, api_secret_key=settings.alpaca_api_secret_key,
                        timeout_seconds=min(25, int(remaining)))
                finally:
                    page_io_seconds += monotonic() - io_started
                fetched = datetime.now(timezone.utc)
        except (ProviderHttpError, requests.Timeout, requests.ConnectionError, TimeoutError) as exc:
            status = exc.failure.http_status_code if isinstance(exc, ProviderHttpError) else None
            retryable = status is None or status == 429 or status >= 500
            delay = (exc.failure.retry_after_seconds if isinstance(exc, ProviderHttpError) else None) or page_attempts
            if not retryable or page_attempts >= 3 or calls >= route.max_external_calls or delay > 60 or delay >= remaining - 1:
                raise
            sleep(max(0, min(float(delay), 60)))
            continue
        parsed_from = monotonic()
        seen.add(token_key)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        source = "alpaca.corporate_actions" if actions else ALPACA_MINUTE_RESOURCE_ID if minutes else "alpaca.sip.stock_bars.1d"
        receipt = RawFetchReceiptV1(provider="alpaca", source=source, resource_id=route.resource_id,
            fetched_at=fetched, method="GET", url=url, status_code=200, content_type="application/json",
            content_hash=digest, raw_text=raw, parser_version="alpaca.corporate_actions.v1" if actions else "alpaca.stock_bars.v2",
            provider_timeframe="delayed" if minutes else None)
        bars, events = [], []
        if actions:
            requested_symbols = set(instruments)
            for kind, rows in payload["corporate_actions"].items():
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ValueError("ALPACA_ACTION_ROWS_INVALID")
                for row in rows:
                    matched = requested_symbols.intersection(str(row.get(key) or "").upper() for key in
                        ("symbol", "old_symbol", "new_symbol", "source_symbol", "acquiree_symbol", "acquirer_symbol"))
                    if kind == "reorganizations":
                        movements = row.get("stock_movements", [])
                        if not isinstance(movements, list) or any(not isinstance(leg, dict) for leg in movements):
                            raise ValueError("ALPACA_REORGANIZATION_LEGS_INVALID")
                        matched.update(requested_symbols.intersection(str(leg.get("symbol") or "").upper()
                                                                   for leg in movements))
                    if not matched:
                        raise ValueError("ALPACA_ACTION_SYMBOL_NOT_IN_REQUEST")
                    events.extend({**row, "kind": kind, "requested_symbol": symbol} for symbol in sorted(matched))
        else:
            if set(payload["bars"]) - set(instruments):
                raise ValueError("ALPACA_BAR_SYMBOL_NOT_IN_REQUEST")
            for symbol, rows in payload["bars"].items():
                batch = canonical_alpaca_stock_bars_payload(instrument=instruments[symbol],
                    payload={"symbol": symbol, "bars": rows, "next_page_token": None}, fetched_at=fetched,
                    interval="1m" if minutes else "1d")
                if batch.skipped_bar_count:
                    raise ValueError("ALPACA_BATCH_INVALID_BARS")
                if minutes and any(bar.start_at < first or bar.end_at > stop for bar in batch.bars):
                    raise ValueError("ALPACA_MINUTE_OUTSIDE_REQUEST")
                bars.extend(bar.model_copy(update={"lineage": bar.lineage.model_copy(update={"content_hash": digest})})
                    for bar in batch.bars if requirement.from_date <= bar.end_at.astimezone(US_MARKET_TIMEZONE).date()
                    <= requirement.to_date and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED})
        page_token = payload.get("next_page_token")
        if page_token is not None and (not isinstance(page_token, str) or not page_token):
            raise ValueError("ALPACA_PAGE_TOKEN_INVALID")
        handed_off = monotonic()
        yield HistoryPage(BarAcquisitionResult(observations=tuple(bars), receipts=(receipt,),
            summary=AcquisitionSummary(attempted=True, status=AcquisitionStatus.COMPLETED,
                external_calls=page_attempts, elapsed_ms=round(page_io_seconds * 1000), providers_attempted=("alpaca",),
                resource_attempts=(AcquisitionResourceAttempt(provider="alpaca", resource_id=route.resource_id),))),
            tuple(events), page_token, handed_off - parsed_from)
        # The caller can spend substantial time writing a full page. Its
        # SQLite transaction does not consume the provider's IO deadline.
        started += monotonic() - handed_off
        page_attempts = 0
        page_io_seconds = 0.
        if page_token is None:
            return
