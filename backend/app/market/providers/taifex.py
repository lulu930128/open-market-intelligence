from __future__ import annotations

import csv
from datetime import date, datetime
import hashlib
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

from ._http import get, json_from_response, post


PROVIDER = "taifex"
FUTURES_DAILY_RESOURCE = "futures_daily_report"
FUTURES_DOWNLOAD_URL = "https://www.taifex.com.tw/cht/3/futDataDown"
OPENAPI_BASE_URL = "https://openapi.taifex.com.tw/v1"
OPENAPI_DATASETS = {
    "DailyMarketReportFut": FUTURES_DAILY_RESOURCE,
    "DailyMarketReportOpt": "options_daily_report",
    "DailyOptionsDelta": "options_daily_delta",
    "OpenInterestOfLargeTradersFutures": "futures_large_traders",
    "OpenInterestOfLargeTradersOptions": "options_large_traders",
}
REPORTS_URL = "https://www.taifex.com.tw/cht/3/"
DELTA_ARCHIVE = "https://www.taifex.com.tw/file/taifex/Dailydownload/delta/chinese/"

# Use the same English fields as the exchange JSON. CSV column order is not a
# contract. A dated post-close Delta file describes the next session's series.
_PRICE_FIELDS = {
    "交易日期": "Date", "契約": "Contract", "到期月份(週別)": "ContractMonth(Week)",
    "成交量": "Volume", "結算價": "SettlementPrice", "未沖銷契約數": "OpenInterest",
    "交易時段": "TradingSession",
}
_LARGE_FIELDS = {
    "日期": "Date", "商品(契約)": "Contract", "商品名稱(契約名稱)": "ContractName",
    "到期月份(週別)": "SettlementMonth", "交易人類別": "TypeOfTraders",
    "前五大交易人買方": "Top5Buy", "前五大交易人賣方": "Top5Sell",
    "前十大交易人買方": "Top10Buy", "前十大交易人賣方": "Top10Sell", "全市場未沖銷部位數": "OIOfMarket",
}
_DOWNLOADS = {
    "DailyMarketReportFut": ("TX", "futDailyMarketView", "futDataDown", {**_PRICE_FIELDS, "收盤價": "Last"}),
    "DailyMarketReportOpt": ("TXO", "optDailyMarketView", "dlOptDataDown", {
        **_PRICE_FIELDS, "履約價": "StrikePrice", "買賣權": "CallPut", "開盤價": "Open", "最高價": "High",
        "最低價": "Low", "收盤價": "Close", "最後最佳買價": "BestBid", "最後最佳賣價": "BestAsk",
        "歷史最高價": "HistoricalHigh", "歷史最低價": "HistoricalLow", "契約到期日": "ContractSettlementDay",
    }),
    "OpenInterestOfLargeTradersFutures": ("TX", "largeTraderFutView", "largeTraderFutDown", _LARGE_FIELDS),
    "OpenInterestOfLargeTradersOptions": ("TXO", "largeTraderOptView", "largeTraderOptDown",
                                         {**_LARGE_FIELDS, "買賣權": "CallPut"}),
    "DailyOptionsDelta": ("TXO", "optDailyDelta", None, {
        "商品": "Contract", "買賣權": "CallPut", "到期月份(週別)": "ContractMonth(Week)",
        "履約價格": "StrikePrice", "Delta值": "Delta", "契約到期日": "ContractSettlementDay",
    }),
}


def _parse_daily_file(dataset: str, body: bytes, trade_date: date, url: str) -> list[dict[str, str]]:
    code, _, _, fields = _DOWNLOADS[dataset]
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("cp950")
    reader = csv.reader(StringIO(text), strict=True)
    headers = [v.strip() for v in next(reader, [])]
    extra = {"_url": url, "_sha256": hashlib.sha256(body).hexdigest()}
    if dataset == "DailyOptionsDelta":
        if len(headers) != 5 or headers[3] != "公布日期時間":
            raise ValueError("TAIFEX_DELTA_PUBLICATION_MISSING")
        published = datetime.strptime(headers[4], "%Y/%m/%d %I:%M:%S %p").replace(tzinfo=ZoneInfo("Asia/Taipei"))
        if published.date() != trade_date:
            raise ValueError("TAIFEX_DELTA_PUBLICATION_MISMATCH")
        extra.update(Date=trade_date.isoformat(), _published_at=published.isoformat())
        headers = [v.strip() for v in next(reader, [])]
    if any(headers.count(name) != 1 for name in fields):
        raise ValueError("TAIFEX_DAILY_SCHEMA_MISMATCH")
    positions = {key: headers.index(name) for name, key in fields.items()}
    required = max(positions.values())
    records = []
    for values in reader:
        if not values or not any(v.strip() for v in values):
            continue
        if (dataset.startswith("OpenInterestOfLargeTraders") and len(values) == 1
                and values[0].strip().startswith(("月份類別格式", "交易人類別格式", "-表當日", "備註"))):
            continue
        if len(values) <= required:
            raise ValueError("TAIFEX_DAILY_TRUNCATED_ROW")
        if values[positions["Contract"]].strip() != code:
            continue
        row = {key: values[i].strip() for key, i in positions.items()}
        if "Date" in row and datetime.strptime(row["Date"], "%Y/%m/%d").date() != trade_date:
            raise ValueError("TAIFEX_DAILY_DATE_MISMATCH")
        records.append({**row, **extra})
    if not records:
        raise ValueError("TAIFEX_DAILY_TARGET_MISSING")
    return records


def fetch_derivatives_rows(dataset: str, *, trade_date: date) -> list[dict[str, str]]:
    """Fetch the requested publication, never a moving latest snapshot for a past session."""
    if dataset not in _DOWNLOADS:
        raise ValueError("TAIFEX_DAILY_DATASET_UNSUPPORTED")
    code, view, endpoint, _ = _DOWNLOADS[dataset]
    params = dict(provider=PROVIDER, resource=OPENAPI_DATASETS[dataset], target=code,
                  headers={"Referer": REPORTS_URL + view})
    if dataset == "DailyOptionsDelta":
        url = DELTA_ARCHIVE + trade_date.strftime("Delta_%Y%m%d.csv")
        response = get(url, **params)
    elif dataset == "DailyMarketReportFut":
        url = FUTURES_DOWNLOAD_URL
        response = download_daily_market(code=code, start=trade_date, end=trade_date)
    else:
        url = REPORTS_URL + endpoint
        day = trade_date.strftime("%Y/%m/%d")
        form = {"queryStartDate": day, "queryEndDate": day}
        if dataset == "DailyMarketReportOpt":
            form.update(down_type="1", commodity_id=code, commodity_id2="", commodity_idt=code, commodity_id2t="")
        else:
            form.update(menuid1="")
        response = post(url, data=form, **params)
    response.raise_for_status()
    return _parse_daily_file(dataset, response.content, trade_date, url)


def daily_market_response(url: str, *, code: str, timeout_seconds: float, headers: dict):
    return get(url, provider=PROVIDER, resource=FUTURES_DAILY_RESOURCE, target=code,
               timeout_seconds=timeout_seconds, headers=headers)


def download_daily_market(*, code: str, start: date, end: date):
    """The daily market download form accepts one month per request."""
    if start > end or (start.year, start.month) != (end.year, end.month):
        raise ValueError("TAIFEX daily download requires a single calendar month")
    return post(
        FUTURES_DOWNLOAD_URL, provider=PROVIDER, resource=FUTURES_DAILY_RESOURCE, target=code,
        headers={"Referer": "https://www.taifex.com.tw/cht/3/futDailyMarketView"},
        data={"down_type": "1", "commodity_id": code, "commodity_id2": "",
              "commodity_idt": code, "commodity_id2t": "",
              "queryStartDate": start.strftime("%Y/%m/%d"), "queryEndDate": end.strftime("%Y/%m/%d")},
    )


def get_response(
    url: str,
    *,
    timeout_seconds: int = 20,
    **kwargs: Any,
):
    params = kwargs.get("params") if isinstance(kwargs.get("params"), dict) else {}
    target = str(params.get("queryDate") or params.get("dateaddcnt") or "TXF")
    return get(
        url,
        provider=PROVIDER,
        resource="futures_institutional_contracts",
        target=target,
        timeout_seconds=timeout_seconds,
        **kwargs,
    )


def post_response(
    url: str,
    *,
    timeout_seconds: int = 20,
    **kwargs: Any,
):
    data = kwargs.get("data") if isinstance(kwargs.get("data"), dict) else {}
    target = str(data.get("queryStartDate") or data.get("queryEndDate") or "TXO")
    return post(
        url,
        provider=PROVIDER,
        resource="options_put_call_ratio",
        target=target,
        timeout_seconds=timeout_seconds,
        **kwargs,
    )


def fetch_openapi_rows(
    dataset: str,
    *,
    target: str,
    timeout_seconds: int = 20,
) -> list[dict[str, Any]]:
    resource = OPENAPI_DATASETS.get(dataset)
    if resource is None:
        raise ValueError(f"Unsupported TAIFEX OpenAPI dataset: {dataset}")

    response = get(
        f"{OPENAPI_BASE_URL}/{dataset}",
        provider=PROVIDER,
        resource=resource,
        target=target,
        timeout_seconds=timeout_seconds,
        headers={
            "User-Agent": "OpenMarketIntelligence/1.1 (+local development)",
            "Accept": "application/json",
        },
    )
    payload = json_from_response(response)
    if not isinstance(payload, list):
        raise ValueError(f"TAIFEX OpenAPI {dataset} returned a non-list payload.")

    rows: list[dict[str, Any]] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(
                f"TAIFEX OpenAPI {dataset} row {index} is not an object."
            )
        rows.append(item)
    return rows


__all__ = [
    "OPENAPI_BASE_URL",
    "OPENAPI_DATASETS",
    "PROVIDER",
    "fetch_openapi_rows",
    "fetch_derivatives_rows",
    "get_response",
    "post_response",
]
