from __future__ import annotations

from datetime import date
import re
from typing import Any

from app.us_market.errors import USMarketDataFetchError

from ._http import get as provider_get
from ._http import redact_url_params


PROVIDER_NAME = "fred"
FRED_SERIES_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"


def normalize_fred_series_id(value: str) -> str:
    normalized = value.strip().upper() if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Z0-9._-]{1,80}", normalized):
        raise ValueError("FRED series_id must be a valid series identifier.")
    return normalized


def fetch_fred_series_metadata(*, series_id: str, api_key: str, timeout_seconds: int) -> dict:
    series_id = normalize_fred_series_id(series_id)
    response = provider_get(
        "https://api.stlouisfed.org/fred/series", provider=PROVIDER_NAME, resource="series_metadata",
        target=series_id, params={"series_id": series_id, "api_key": api_key, "file_type": "json"},
        timeout_seconds=timeout_seconds,
    )
    rows = response.json().get("seriess")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("id") == series_id:
                return row
    raise USMarketDataFetchError("FRED metadata did not identify the requested series.")


def fetch_fred_series_observations_payload(
    *,
    series_id: str,
    api_key: str,
    timeout_seconds: int,
    observation_start: date | None = None,
    observation_end: date | None = None,
    latest_limit: int | None = None,
) -> tuple[dict[str, Any], str]:
    normalized_series_id = normalize_fred_series_id(series_id)
    params: dict[str, str] = {
        "series_id": normalized_series_id,
        "api_key": api_key,
        "file_type": "json",
    }
    if observation_start is not None:
        params["observation_start"] = observation_start.isoformat()
    if observation_end is not None:
        params["observation_end"] = observation_end.isoformat()
    if latest_limit is not None:
        params.update(limit=str(latest_limit), sort_order="desc")

    response = provider_get(
        FRED_SERIES_OBSERVATIONS_URL,
        provider=PROVIDER_NAME,
        resource="macro_series",
        target=normalized_series_id,
        params=params,
        timeout_seconds=timeout_seconds,
    )
    payload = response.json()

    if not isinstance(payload, dict):
        raise USMarketDataFetchError("FRED returned a non-object JSON payload.")
    if "error_code" in payload:
        raise USMarketDataFetchError(str(payload.get("error_message") or payload["error_code"]))

    return payload, redact_url_params(response.url)
