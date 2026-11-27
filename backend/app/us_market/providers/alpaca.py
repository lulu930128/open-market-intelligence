"""Bounded Alpaca historical stock-bars client."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import quote

from app.us_market.symbols import normalize_us_symbol

from ._http import get as provider_get
from .errors import USProviderDataError


PROVIDER_NAME = "alpaca"
ALPACA_BAR_PAGE_SIZE = 10_000
ALPACA_STOCK_BARS_URL = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"


def _rfc3339(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Alpaca request timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _payload_or_raise(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise USProviderDataError(
            provider=PROVIDER_NAME,
            code="ALPACA_NON_OBJECT_PAYLOAD",
            category="schema",
            message="Alpaca returned a non-object JSON payload.",
        )
    message = str(payload.get("message") or "").strip()
    if message and "bars" not in payload:
        lowered = message.lower()
        category = (
            "entitlement"
            if "subscription" in lowered or "permit" in lowered
            else "invalid_symbol"
            if "symbol" in lowered
            else "provider_error"
        )
        code = (
            "ALPACA_PLAN_RESTRICTED"
            if category == "entitlement"
            else "ALPACA_INVALID_SYMBOL"
            if category == "invalid_symbol"
            else "ALPACA_PROVIDER_ERROR"
        )
        raise USProviderDataError(
            provider=PROVIDER_NAME,
            code=code,
            category=category,
            message=f"Alpaca rejected the historical bars request: {code}.",
        )
    return payload


def fetch_alpaca_stock_bars_payload(
    *,
    symbol: str,
    api_key_id: str,
    api_secret_key: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    limit: int,
    feed: str,
    adjustment: str,
    sort: str,
    timeout_seconds: int,
    page_token: str | None = None,
) -> tuple[dict[str, Any], str]:
    normalized_symbol = normalize_us_symbol(symbol)
    if not api_key_id.strip() or not api_secret_key.strip():
        raise USProviderDataError(
            provider=PROVIDER_NAME,
            code="ALPACA_CREDENTIALS_NOT_CONFIGURED",
            category="configuration",
            message="Alpaca credentials are not configured.",
        )
    if limit < 1 or limit > ALPACA_BAR_PAGE_SIZE:
        raise ValueError("Alpaca bars limit must be between 1 and 10000")
    if feed not in {"sip", "iex"}:
        raise ValueError("Alpaca stock bars feed must be sip or iex")
    if adjustment != "raw":
        raise ValueError("OMI Alpaca stock bars require adjustment=raw")
    if sort not in {"asc", "desc"}:
        raise ValueError("Alpaca stock bars sort must be asc or desc")
    params = {
        "timeframe": timeframe,
        "start": _rfc3339(start),
        "end": _rfc3339(end),
        "limit": str(limit),
        "feed": feed,
        "adjustment": adjustment,
        "sort": sort,
    }
    if page_token:
        params["page_token"] = page_token
    response = provider_get(
        ALPACA_STOCK_BARS_URL.format(symbol=quote(normalized_symbol, safe="")),
        provider=PROVIDER_NAME,
        resource="sip_historical_bars",
        target=normalized_symbol,
        params=params,
        headers={
            "APCA-API-KEY-ID": api_key_id,
            "APCA-API-SECRET-KEY": api_secret_key,
            "Accept": "application/json",
        },
        timeout_seconds=timeout_seconds,
    )
    return _payload_or_raise(response.json()), response.url


__all__ = ["fetch_alpaca_stock_bars_payload"]


def alpaca_batch_request(*, symbols, start, end, resource, page_token=None, end_at=None, start_at=None):
    symbols = tuple(dict.fromkeys(normalize_us_symbol(s) for s in symbols))
    if not symbols or start > end or (end - start).days >= 3650:
        raise ValueError("ALPACA_BATCH_BOUNDS_INVALID")
    params = {"symbols": ",".join(symbols), "start": start.isoformat(),
              "end": end.isoformat(), "sort": "asc"}
    if resource == "bars":
        url = "https://data.alpaca.markets/v2/stocks/bars"
        # Explicit session end, not midnight at the start of the requested day.
        if end_at is None:
            raise ValueError("ALPACA_BATCH_SESSION_END_REQUIRED")
        params.update(timeframe="1Day", feed="sip", adjustment="raw", limit=str(ALPACA_BAR_PAGE_SIZE),
                      asof=end.isoformat(),
                      end=_rfc3339(end_at))
        if start_at is not None:
            if start_at > end_at:
                raise ValueError("ALPACA_MINUTE_WINDOW_INVALID")
            params.update(start=_rfc3339(start_at), timeframe="1Min")
    elif resource == "corporate_actions":
        url = "https://data.alpaca.markets/v1/corporate-actions"
        params.update(limit="1000", data_quality="all")
    else:
        raise ValueError("ALPACA_BATCH_RESOURCE_UNSUPPORTED")
    if page_token:
        params["page_token"] = page_token
    return url, params


def fetch_alpaca_batch_page(*, symbols: tuple[str, ...], start: date, end: date,
                            api_key_id: str, api_secret_key: str, resource: str,
                            timeout_seconds: int = 25, page_token: str | None = None,
                            end_at: datetime | None = None, start_at: datetime | None = None):
    """One page only. The acquisition owner owns pagination and its budget."""
    if not api_key_id.strip() or not api_secret_key.strip():
        raise USProviderDataError(provider=PROVIDER_NAME, code="ALPACA_CREDENTIALS_NOT_CONFIGURED",
                                  category="configuration", message="Alpaca credentials are not configured.")
    url, params = alpaca_batch_request(symbols=symbols, start=start, end=end, resource=resource,
                                       page_token=page_token, end_at=end_at, start_at=start_at)
    response = provider_get(url, provider=PROVIDER_NAME, resource=resource,
        target=",".join(symbols), params=params, timeout_seconds=timeout_seconds,
        headers={"APCA-API-KEY-ID": api_key_id, "APCA-API-SECRET-KEY": api_secret_key,
                 "Accept": "application/json"})
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get(resource), dict):
        raise USProviderDataError(provider=PROVIDER_NAME, code="ALPACA_BATCH_SCHEMA_INVALID",
                                  category="schema", message="Expected a keyed batch response.")
    token = payload.get("next_page_token")
    if token is not None and (not isinstance(token, str) or not token):
        raise ValueError("ALPACA_PAGE_TOKEN_INVALID")
    return payload, response.url
