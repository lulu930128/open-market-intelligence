"""US batch acquisition port: paginated IO, canonical conversion, no DB writes."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from time import monotonic, sleep
import requests

from app.config import settings
from app.observability.provider_http import ProviderHttpError
from app.market_data.contracts import BarFinalization
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import AcquisitionSummary, AcquisitionStatus, AcquisitionResourceAttempt, RawFetchReceiptV1
from app.us_market.market_data.descriptors import ALPACA_BATCH_DAILY_RESOURCE_ID, ALPACA_ACTIONS_RESOURCE_ID
from app.us_market.providers.alpaca import fetch_alpaca_batch_page
from app.us_market.providers.canonical import canonical_alpaca_stock_bars_payload


@dataclass(frozen=True)
class HistoryPage:
    acquisition: BarAcquisitionResult
    events: tuple[dict, ...]
    next_page_token: str | None


def history_pages(requirement, plan, *, instruments, fetcher=None, page_token=None):
    """Yield committed-page candidates within one shared-planner call/time budget."""
    if plan.requirement != requirement or plan.unfillable or len(plan.routes) != 1:
        raise ValueError("US_HISTORY_PLAN_UNFILLABLE")
    route = plan.routes[0]
    if not route.fetch_allowed or not instruments or len(instruments) > route.max_symbols:
        raise ValueError("US_HISTORY_PLAN_BOUNDS_INVALID")
    actions = route.resource_id == ALPACA_ACTIONS_RESOURCE_ID
    if not actions and route.resource_id != ALPACA_BATCH_DAILY_RESOURCE_ID:
        raise ValueError("US_HISTORY_RESOURCE_UNSUPPORTED")
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE, us_session_close_time
    end_at = datetime.combine(requirement.to_date, us_session_close_time(requirement.to_date), US_MARKET_TIMEZONE)
    started, seen, calls, page_attempts = monotonic(), set(), 0, 0
    while calls < route.max_external_calls:
        remaining = route.timeout_seconds - (monotonic() - started)
        if remaining < 1:
            raise TimeoutError("US_HISTORY_PAGE_TIME_BUDGET")
        token_key = page_token or ""
        if token_key in seen:
            raise ValueError("ALPACA_REPEATED_PAGE_TOKEN")
        calls += 1
        page_attempts += 1
        try:
            payload, url = (fetcher or fetch_alpaca_batch_page)(
                symbols=tuple(instruments), start=requirement.from_date, end=requirement.to_date,
                api_key_id=settings.alpaca_api_key_id, api_secret_key=settings.alpaca_api_secret_key,
                resource="corporate_actions" if actions else "bars", timeout_seconds=min(25, int(remaining)),
                page_token=page_token, end_at=end_at)
        except (ProviderHttpError, requests.Timeout, requests.ConnectionError, TimeoutError) as exc:
            status = exc.failure.http_status_code if isinstance(exc, ProviderHttpError) else None
            retryable = status is None or status == 429 or status >= 500
            delay = (exc.failure.retry_after_seconds if isinstance(exc, ProviderHttpError) else None) or page_attempts
            if not retryable or page_attempts >= 3 or calls >= route.max_external_calls or delay > 60 or delay >= remaining - 1:
                raise
            sleep(max(0, min(float(delay), 60)))
            continue
        seen.add(token_key)
        fetched = datetime.now(timezone.utc)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        source = "alpaca.corporate_actions" if actions else "alpaca.sip.stock_bars.1d"
        receipt = RawFetchReceiptV1(provider="alpaca", source=source, resource_id=route.resource_id,
            fetched_at=fetched, method="GET", url=url, status_code=200, content_type="application/json",
            content_hash=digest, raw_text=raw, parser_version="alpaca.corporate_actions.v1" if actions else "alpaca.stock_bars.v2")
        bars, events = [], []
        if actions:
            for kind, rows in payload["corporate_actions"].items():
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ValueError("ALPACA_ACTION_ROWS_INVALID")
                for row in rows:
                    matched = set(instruments).intersection(str(row.get(key) or "").upper() for key in
                        ("symbol", "old_symbol", "new_symbol", "source_symbol", "acquiree_symbol", "acquirer_symbol"))
                    if not matched:
                        raise ValueError("ALPACA_ACTION_SYMBOL_NOT_IN_REQUEST")
                    events.extend({**row, "kind": kind, "requested_symbol": symbol} for symbol in sorted(matched))
        else:
            if set(payload["bars"]) - set(instruments):
                raise ValueError("ALPACA_BAR_SYMBOL_NOT_IN_REQUEST")
            for symbol, rows in payload["bars"].items():
                batch = canonical_alpaca_stock_bars_payload(instrument=instruments[symbol],
                    payload={"symbol": symbol, "bars": rows, "next_page_token": None}, fetched_at=fetched)
                if batch.skipped_bar_count:
                    raise ValueError("ALPACA_BATCH_INVALID_BARS")
                bars.extend(bar.model_copy(update={"lineage": bar.lineage.model_copy(update={"content_hash": digest})})
                    for bar in batch.bars if requirement.from_date <= bar.end_at.astimezone(US_MARKET_TIMEZONE).date()
                    <= requirement.to_date and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED})
        page_token = payload.get("next_page_token")
        if page_token is not None and (not isinstance(page_token, str) or not page_token):
            raise ValueError("ALPACA_PAGE_TOKEN_INVALID")
        yield HistoryPage(BarAcquisitionResult(observations=tuple(bars), receipts=(receipt,),
            summary=AcquisitionSummary(attempted=True, status=AcquisitionStatus.COMPLETED,
                external_calls=page_attempts, providers_attempted=("alpaca",),
                resource_attempts=(AcquisitionResourceAttempt(provider="alpaca", resource_id=route.resource_id),))),
            tuple(events), page_token)
        page_attempts = 0
        if page_token is None:
            return
    raise ValueError("US_HISTORY_PAGE_CALL_BUDGET")
