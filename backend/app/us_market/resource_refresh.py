"""Explicit company, corporate action, short volume and macro refresh operations."""
from __future__ import annotations

from datetime import date

import requests
from app.config import settings
from app.us_market.errors import USMarketDataFetchError
from app.us_market.fundamentals_store import (
    upsert_macro_series_observation_records,
    upsert_us_company_profile_records,
    upsert_us_corporate_action_records,
    upsert_us_short_volume_records,
)
from app.us_market.provider_settings import (
    _require_alphavantage_api_key,
    _require_fred_api_key,
    _translate_us_provider_errors,
)
from app.us_market.providers.alphavantage import (
    fetch_alphavantage_dividends_payload,
    fetch_alphavantage_overview_payload,
    fetch_alphavantage_splits_payload,
)
from app.us_market.providers.finra import fetch_finra_short_volume_payload
from app.us_market.providers.fred import (
    fetch_fred_series_metadata,
    fetch_fred_series_observations_payload,
)
from app.us_market.sources import (
    normalize_us_symbol,
    parse_alphavantage_company_profile,
    parse_alphavantage_dividends,
    parse_alphavantage_splits,
    parse_finra_short_volume,
    parse_fred_series_observations,
)
from sqlalchemy.orm import Session


@_translate_us_provider_errors
def refresh_us_company_profile_from_alphavantage(
    db: Session,
    *,
    symbol: str,
) -> dict:
    api_key = _require_alphavantage_api_key()
    normalized_symbol = normalize_us_symbol(symbol)
    payload, source_url = fetch_alphavantage_overview_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    record = parse_alphavantage_company_profile(
        payload,
        symbol=normalized_symbol,
        source_url=source_url,
    )
    result = upsert_us_company_profile_records(db, [record])

    return {
        "status": "success",
        "provider": "alphavantage",
        "symbol": record.symbol,
        "fetched_count": 1,
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US company profile refreshed from Alpha Vantage overview.",
    }


@_translate_us_provider_errors
def refresh_us_corporate_actions_from_alphavantage(
    db: Session,
    *,
    symbol: str,
) -> dict:
    api_key = _require_alphavantage_api_key()
    normalized_symbol = normalize_us_symbol(symbol)

    dividend_payload, dividend_source_url = fetch_alphavantage_dividends_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    split_payload, split_source_url = fetch_alphavantage_splits_payload(
        symbol=normalized_symbol,
        api_key=api_key,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )

    records = [
        *parse_alphavantage_dividends(
            dividend_payload,
            symbol=normalized_symbol,
            source_url=dividend_source_url,
        ),
        *parse_alphavantage_splits(
            split_payload,
            symbol=normalized_symbol,
            source_url=split_source_url,
        ),
    ]
    result = upsert_us_corporate_action_records(db, records)

    return {
        "status": "success",
        "provider": "alphavantage",
        "symbol": normalized_symbol,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US corporate actions refreshed from Alpha Vantage.",
    }


@_translate_us_provider_errors
def refresh_us_short_volume_from_finra(
    db: Session,
    *,
    trade_date: date,
) -> dict:
    text, source_url = fetch_finra_short_volume_payload(
        trade_date=trade_date,
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    records = parse_finra_short_volume(
        text,
        trade_date=trade_date,
        source_url=source_url,
    )
    result = upsert_us_short_volume_records(db, records, reconcile_legacy_symbols=True)

    return {
        "status": "success",
        "provider": "finra",
        "trade_date": trade_date,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": "US short volume refreshed from FINRA daily short sale volume.",
        "raw_payload_hash": records[0].raw_payload_hash,
        "source_url": source_url,
        "reconciled_symbol_count": result["reconciled_symbol_count"],
    }


@_translate_us_provider_errors
def refresh_fred_macro_series(
    db: Session,
    *,
    series_id: str,
    observation_start: date | None = None,
    observation_end: date | None = None,
    latest_limit: int | None = None,
) -> dict:
    api_key = _require_fred_api_key()
    normalized_series_id = series_id.strip().upper()
    payload, source_url = fetch_fred_series_observations_payload(
        series_id=normalized_series_id,
        api_key=api_key,
        observation_start=observation_start,
        observation_end=observation_end,
        timeout_seconds=settings.us_market_http_timeout_seconds,
        **({"latest_limit": latest_limit} if latest_limit is not None else {}),
    )
    try:
        metadata = fetch_fred_series_metadata(series_id=normalized_series_id, api_key=api_key,
                                              timeout_seconds=settings.us_market_http_timeout_seconds)
    except (requests.RequestException, ValueError, USMarketDataFetchError):
        metadata = {}
    records = parse_fred_series_observations(
        payload,
        series_id=normalized_series_id,
        source_url=source_url,
        series_name=metadata.get("title"), unit=metadata.get("units"), frequency=metadata.get("frequency"),
    )
    # An observations request can cover an arbitrary historical slice. The
    # series endpoint independently identifies the latest period at check time.
    latest_period = str(metadata.get("observation_end") or "")
    matched = next((row for row in records if row.observation_date.isoformat() == latest_period
                    and row.value is not None), None)
    latest_receipt = ({"series_id": normalized_series_id, "latest_period": latest_period,
                       "series_updated_at": metadata["last_updated"],
                       "latest_value_hash": matched.raw_payload_hash if matched else None}
                      if latest_period and metadata.get("id") == normalized_series_id and metadata.get("last_updated") else None)
    result = upsert_macro_series_observation_records(db, records, latest_receipt=latest_receipt)

    return {
        "status": "success" if metadata and records else "partial",
        "provider": "fred",
        "series_id": normalized_series_id,
        "external_call_count": 2,
        "fetched_count": len(records),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "message": ("Macro series observations and metadata refreshed from FRED." if metadata
                    else "Macro observations refreshed. FRED series metadata could not be verified."),
    }
