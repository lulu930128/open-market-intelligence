"""Validate provider settings for explicit US acquisition operations."""
from __future__ import annotations

from app.config import settings
from app.observability.provider_http import translate_provider_http_errors
from app.us_market.errors import USMarketConfigurationError, USMarketDataFetchError

_translate_us_provider_errors = translate_provider_http_errors(USMarketDataFetchError)


def _clean_setting(value: str | None) -> str:
    return (value or "").strip().strip('"').strip("'")


def _require_alphavantage_api_key() -> str:
    api_key = _clean_setting(settings.alphavantage_api_key)
    if not api_key:
        raise USMarketConfigurationError("ALPHAVANTAGE_API_KEY is not configured.")

    return api_key


def _require_fred_api_key() -> str:
    api_key = _clean_setting(settings.fred_api_key)
    if not api_key:
        raise USMarketConfigurationError("FRED_API_KEY is not configured.")

    return api_key


def _require_sec_user_agent() -> str:
    user_agent = _clean_setting(settings.us_sec_user_agent)
    if not user_agent or "set US_SEC_USER_AGENT" in user_agent:
        raise USMarketConfigurationError(
            "US_SEC_USER_AGENT is not configured. Set a descriptive User-Agent before calling SEC EDGAR APIs."
        )

    return user_agent
