from __future__ import annotations

from datetime import datetime, time, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from ._http import get as provider_get


PROVIDER_NAME = "nasdaq_trader"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
NASDAQ_OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
NASDAQ_TRADE_HALTS_URL = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"


def fetch_trade_halts(*, timeout_seconds: int) -> str:
    response = provider_get(NASDAQ_TRADE_HALTS_URL, provider=PROVIDER_NAME, resource="trade_halts",
                            timeout_seconds=timeout_seconds)
    # Nasdaq serves UTF-8 RSS with a BOM and no HTTP charset. Preserve the
    # BOM for the receipt hash; the XML parser recognizes it as a signature.
    return response.content.decode("utf-8")


def parse_trade_halts(body: str) -> tuple[datetime, list[dict]]:
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE

    channel = ElementTree.fromstring(body).find("channel")
    ns = "{http://www.nasdaqtrader.com/}"
    if channel is None or channel.findtext("description") != "NASDAQ Trade Halts":
        raise ValueError("NASDAQ_HALT_CHANNEL_UNKNOWN")
    items = channel.findall("item")
    if len(items) != int(channel.findtext(ns + "numItems", "-1")):
        raise ValueError("NASDAQ_HALT_FEED_INCOMPLETE")
    try:
        published = parsedate_to_datetime(channel.findtext("pubDate", ""))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("NASDAQ_HALT_PUBLICATION_TIME_UNKNOWN") from exc
    if published.utcoffset() is None:
        raise ValueError("NASDAQ_HALT_PUBLICATION_TIME_UNKNOWN")

    def eastern(date_text, time_text):
        return datetime.combine(datetime.strptime(date_text, "%m/%d/%Y").date(),
                                time.fromisoformat(time_text), US_MARKET_TIMEZONE)

    records = []
    for item in items:
        def field(name):
            return (item.findtext(ns + name) or "").strip()
        start = eastern(field("HaltDate"), field("HaltTime"))
        resumption = None
        resumption_confirmed = True
        if field("ResumptionDate") or field("ResumptionTradeTime") or field("ResumptionQuoteTime"):
            if not field("ResumptionDate") or not field("ResumptionTradeTime"):
                resumption_confirmed = False
            else:
                resumption = eastern(field("ResumptionDate"), field("ResumptionTradeTime"))
        symbol, market, reason = field("IssueSymbol"), field("Market"), field("ReasonCode")
        if not (symbol and market and reason):
            raise ValueError("NASDAQ_HALT_RECORD_IDENTITY_UNKNOWN")
        records.append({"symbol": symbol, "venue": market, "reason_code": reason,
                        "halt_at": start, "resumption_trade_at": resumption,
                        "resumption_confirmed": resumption_confirmed})
    return published.astimezone(timezone.utc), records


def fetch_symbol_directory_payloads(
    *,
    timeout_seconds: int,
) -> tuple[str, str]:
    nasdaq_response = provider_get(
        NASDAQ_LISTED_URL,
        provider=PROVIDER_NAME,
        resource="symbol_master",
        timeout_seconds=timeout_seconds,
    )
    other_response = provider_get(
        NASDAQ_OTHER_LISTED_URL,
        provider=PROVIDER_NAME,
        resource="symbol_master",
        timeout_seconds=timeout_seconds,
    )
    return nasdaq_response.text, other_response.text
