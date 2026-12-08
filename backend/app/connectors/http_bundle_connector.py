import json
import re
from urllib.parse import parse_qs, urlsplit

import requests

from app.connectors.base import BaseConnector, FetchResult, utc_now
from app.connectors.http_api_connector import _decode_response_text
from app.db.models import SourceRegistry
from app.http_client import get as http_get


TPEX_INSTITUTIONAL_SHARES_URL = (
    "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
    "?date={date}&type=Daily&sect=EW&response=json"
)


def _tpex_institutional_endpoints(endpoints: dict) -> dict:
    """Extend the original persisted six-ranking TPEx source on its requested date."""
    if "daily_trade_shares" in endpoints:
        return endpoints
    contracts = {"foreign": "qfiiStat", "investment_trust": "sitcStat", "dealer": "dealerStat"}
    if set(endpoints) != {f"{group}_{side}" for group in contracts for side in ("buy", "sell")}:
        return endpoints
    dates = set()
    for name, url in endpoints.items():
        if not isinstance(url, str):
            return endpoints
        group, side = name.rsplit("_", 1)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if (parts.scheme != "https" or parts.netloc != "www.tpex.org.tw"
                or parts.path != "/www/zh-tw/insti/" + contracts[group]
                or query.get("stype" if group == "dealer" else "searchType") != [side]
                or query.get("type") != ["Daily"] or len(query.get("date", [])) != 1):
            return endpoints
        dates.add(query["date"][0])
    if len(dates) != 1:
        return endpoints
    date = dates.pop()
    if not re.fullmatch(r"\d{3}/\d{2}/\d{2}", date):
        return endpoints
    return {**endpoints, "daily_trade_shares": TPEX_INSTITUTIONAL_SHARES_URL.format(date=date)}


class HttpBundleConnector(BaseConnector):
    connector_name = "http_bundle"

    def fetch(self, source: SourceRegistry) -> FetchResult:
        if not source.endpoint_url:
            return FetchResult(
                source_name=source.source_name,
                fetched_at=utc_now(),
                status="error",
                error_message="endpoint_url is required for HTTP bundle source.",
            )

        try:
            endpoints = json.loads(source.endpoint_url)
        except json.JSONDecodeError as exc:
            return FetchResult(
                source_name=source.source_name,
                fetched_at=utc_now(),
                status="error",
                error_message=f"endpoint_url should be a JSON object: {exc}",
            )

        if not isinstance(endpoints, dict) or not endpoints:
            return FetchResult(
                source_name=source.source_name,
                fetched_at=utc_now(),
                status="error",
                error_message="endpoint_url should be a non-empty JSON object.",
            )

        if getattr(source, "parser_type", None) == "tpex_institutional_trade":
            endpoints = _tpex_institutional_endpoints(endpoints)

        headers = {
            "User-Agent": "OpenMarketIntelligence/0.4 (+local development)",
            "Accept": "application/json,text/csv,text/plain,text/html,*/*",
        }

        bundle: dict[str, dict] = {}
        had_error = False
        error_messages: list[str] = []

        for name, endpoint_url in endpoints.items():
            if not isinstance(endpoint_url, str) or not endpoint_url:
                had_error = True
                error_messages.append(f"{name}: endpoint URL is empty.")
                continue

            try:
                response = http_get(endpoint_url, headers=headers, timeout=30)
                raw_text = _decode_response_text(response)

                bundle[name] = {
                    "url": endpoint_url,
                    "method": "GET",
                    "status_code": response.status_code,
                    "content_type": response.headers.get("content-type"),
                    "raw_text": raw_text,
                }

                if not response.ok:
                    had_error = True
                    error_messages.append(f"{name}: HTTP {response.status_code}")

            except requests.RequestException as exc:
                had_error = True
                error_messages.append(f"{name}: {exc}")
                bundle[name] = {
                    "url": endpoint_url,
                    "method": "GET",
                    "status_code": None,
                    "content_type": None,
                    "raw_text": None,
                    "error_message": str(exc),
                }

        raw_text = json.dumps(bundle, ensure_ascii=False, sort_keys=True)

        return FetchResult(
            source_name=source.source_name,
            fetched_at=utc_now(),
            status="error" if had_error else "success",
            url=json.dumps(endpoints, ensure_ascii=False) if "daily_trade_shares" in endpoints else source.endpoint_url,
            method="GET_BUNDLE",
            status_code=502 if had_error else 200,
            content_type="application/json",
            raw_text=raw_text,
            message="Bundle fetch completed." if not had_error else "Bundle fetch completed with errors.",
            error_message="; ".join(error_messages) if error_messages else None,
        )
