from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import hashlib
import json
import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from app.observability.provider_http import provider_http_failure

from ._http import DEFAULT_HEADERS, get, get_json, post


TWSE_PROVIDER = "twse_openapi"
TPEX_PROVIDER = "tpex_openapi"
MOPS_PROVIDER = "mops"
RESOURCE = "tw_corporate_events"
TWSE_DELISTING_URL = "https://www.twse.com.tw/rwd/zh/company/suspendListing"
TPEX_DELISTING_URL = "https://www.tpex.org.tw/www/zh-tw/company/deListed"

TWSE_EX_DIVIDEND_URL = (
    "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"
)
TPEX_EX_DIVIDEND_URL = (
    "https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost"
)
TWSE_EX_DIVIDEND_HISTORY_URL = (
    "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
)
TWSE_EX_DIVIDEND_HISTORY_START = date(2003, 5, 5)
TPEX_EX_DIVIDEND_HISTORY_URL = (
    "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"
)
MOPS_REDIRECT_URL = "https://mops.twse.com.tw/mops/api/redirectToOld"
MOPS_CONFERENCE_URL = "https://mops.twse.com.tw/mops/#/web/t100sb02_1"
MOPS_RESULT_REFERER = "https://mops.twse.com.tw/mops/"

_DATE_TOKEN = re.compile(r"(?<!\d)(\d{3}/\d{1,2}/\d{1,2}|\d{4}/\d{1,2}/\d{1,2}|\d{7}|\d{8})(?!\d)")
_FINANCIAL_TOPIC = re.compile(r"財務報告|財報|財務暨營運報告|營運成果|業績")
_FINANCIAL_PUBLICATION = re.compile(
    r"(?:公布|發布).{0,18}(?:財務報告|財報|財務暨營運報告|營運成果|業績)"
    r"|(?:財務報告|財報|財務暨營運報告|營運成果|業績).{0,18}(?:公布|發布)"
)


@dataclass(frozen=True)
class MopsConferenceWindowFailure:
    provider: str
    market: str
    window: str
    stage: str
    status: str
    exception_type: str
    attempt_count: int
    retryable: bool
    message: str
    http_status_code: int | None = None
    rate_limited: bool = False
    retry_after_seconds: int | None = None

    def summary(self) -> str:
        return (
            f"{self.provider.upper()}/{self.market}/{self.window}/{self.stage}："
            f"{self.exception_type}（{self.status}），"
            f"嘗試 {self.attempt_count} 次後仍失敗：{self.message}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "market": self.market,
            "window": self.window,
            "stage": self.stage,
            "status": self.status,
            "exception_type": self.exception_type,
            "attempt_count": self.attempt_count,
            "retryable": self.retryable,
            "message": self.message,
            "http_status_code": self.http_status_code,
            "rate_limited": self.rate_limited,
            "retry_after_seconds": self.retry_after_seconds,
        }


class MopsConferenceStageError(RuntimeError):
    def __init__(self, message: str, *, stage: str, exception_type: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.exception_type = exception_type


class MopsConferenceResponseError(ValueError):
    def __init__(self, message: str, *, classification: str) -> None:
        super().__init__(message)
        self.classification = classification


@dataclass(frozen=True)
class MopsConferenceBatch:
    entries: list[dict[str, Any]]
    request_count: int
    errors: list[str]
    coverage_start: date
    coverage_end: date
    failures: list[MopsConferenceWindowFailure] = field(default_factory=list)
    successful_windows: list[str] = field(default_factory=list)
    recovered_windows: list[str] = field(default_factory=list)
    retry_count: int = 0


def _parse_market_date(value: Any) -> date | None:
    text = (
        str(value or "")
        .strip()
        .replace("年", "/")
        .replace("月", "/")
        .replace("日", "")
        .replace("-", "/")
    )
    try:
        if "/" in text:
            parts = [int(part) for part in text.split("/")]
            if len(parts) != 3:
                return None
            year, month, day = parts
            if year < 1911:
                year += 1911
            return date(year, month, day)
        if text.isdigit() and len(text) == 7:
            return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
        if text.isdigit() and len(text) == 8:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None
    return None


def _parse_date_range(value: Any) -> tuple[date | None, date | None]:
    tokens = _DATE_TOKEN.findall(str(value or ""))
    parsed = [item for token in tokens if (item := _parse_market_date(token))]
    if not parsed:
        return None, None
    return parsed[0], parsed[-1]


def _decimal(value: Any) -> float | None:
    text = str(value or "").strip().replace(",", "")
    if not text or text in {"-", "--", "N/A"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _event_id(*parts: Any) -> str:
    raw = "|".join(str(part or "").strip() for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _ex_dividend_entry(
    *,
    provider: str,
    market: str,
    source_url: str,
    stock_id: Any,
    stock_name: Any,
    event_date: Any,
    event_label: Any,
    cash_dividend: Any,
    stock_dividend_ratio: Any,
    timing_status: str = "scheduled",
    source_name: str | None = None,
) -> dict[str, Any] | None:
    normalized_stock_id = str(stock_id or "").strip()
    normalized_date = _parse_market_date(event_date)
    if not normalized_stock_id or normalized_date is None:
        return None
    normalized_name = str(stock_name or "").strip() or None
    label = str(event_label or "").strip() or "除權息"
    cash_value = _decimal(cash_dividend)
    stock_ratio = _decimal(stock_dividend_ratio)
    return {
        "event_id": _event_id(provider, "ex_dividend", normalized_stock_id, normalized_date, label),
        "event_type": "ex_dividend",
        "timing_status": timing_status,
        "provider": provider,
        "market": market,
        "source_name": source_name
        or (
            "TWSE 上市股票除權除息預告表"
            if market == "TWSE"
            else "TPEx 上櫃股票除權除息預告表"
        ),
        "source_url": source_url,
        "stock_id": normalized_stock_id,
        "stock_name": normalized_name,
        "start_date": normalized_date,
        "end_date": normalized_date,
        "start_time": None,
        "title": label,
        "summary": None,
        "location": None,
        "cash_dividend": cash_value,
        "stock_dividend_ratio": stock_ratio,
        "financial_report_related": False,
        "related_event_id": None,
        "company_url": None,
        "video_url": None,
    }


def parse_twse_ex_dividends(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise ValueError("TWSE ex-dividend API returned a non-list JSON payload.")
    entries: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        entry = _ex_dividend_entry(
            provider=TWSE_PROVIDER,
            market="TWSE",
            source_url=TWSE_EX_DIVIDEND_URL,
            stock_id=row.get("Code"),
            stock_name=row.get("Name"),
            event_date=row.get("Date"),
            event_label=row.get("Exdividend"),
            cash_dividend=row.get("CashDividend"),
            stock_dividend_ratio=row.get("StockDividendRatio"),
        )
        if entry is not None:
            entries.append(entry)
    if payload and not entries:
        raise ValueError("TWSE ex-dividend API returned no usable rows.")
    return entries


def parse_tpex_ex_dividends(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise ValueError("TPEx ex-dividend API returned a non-list JSON payload.")
    entries: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        entry = _ex_dividend_entry(
            provider=TPEX_PROVIDER,
            market="TPEX",
            source_url=TPEX_EX_DIVIDEND_URL,
            stock_id=row.get("SecuritiesCompanyCode"),
            stock_name=row.get("CompanyName"),
            event_date=row.get("ExRrightsExDividendDate"),
            event_label=row.get("ExRrightsExDividend"),
            cash_dividend=row.get("CashDividend"),
            stock_dividend_ratio=row.get("StockDividendRatio"),
        )
        if entry is not None:
            entries.append(entry)
    if payload and not entries:
        raise ValueError("TPEx ex-dividend API returned no usable rows.")
    return entries


def _history_event_label(value: Any) -> str:
    label = str(value or "").strip()
    if not label:
        return "除權息"
    if label.startswith("除"):
        return label
    return f"除{label}"


def _reported_adjustment_inputs(table, row, identity_fields):
    fields = table.get("fields")
    expected = [*identity_fields, "除權息前收盤價", "除權息參考價"]
    if not isinstance(fields, list) or fields[:5] != expected:
        return {}
    values = {}
    for key, raw in zip(("preclose", "reference_price"), row[3:5]):
        try:
            price = Decimal(str(raw).replace(",", ""))
            if price.is_finite() and price > 0:
                values[key] = str(price)
        except InvalidOperation:
            continue
    return {"adjustment_inputs": values} if values else {}


def parse_twse_ex_dividend_history(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or str(payload.get("stat") or "").upper() != "OK":
        raise ValueError("TWSE historical ex-dividend API returned an invalid payload.")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ValueError("TWSE historical ex-dividend API returned no data array.")

    entries: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        label = _history_event_label(row[6])
        entry = _ex_dividend_entry(
            provider=TWSE_PROVIDER,
            market="TWSE",
            source_url=TWSE_EX_DIVIDEND_HISTORY_URL,
            stock_id=row[1],
            stock_name=row[2],
            event_date=row[0],
            event_label=label,
            cash_dividend=row[5] if label == "除息" else None,
            stock_dividend_ratio=None,
            timing_status="actual",
            source_name="TWSE 除權除息計算結果表",
        )
        if entry is not None:
            entry.update(_reported_adjustment_inputs(payload, row, ("資料日期", "股票代號", "股票名稱")))
            entries.append(entry)
    if rows and not entries:
        raise ValueError("TWSE historical ex-dividend API returned no usable rows.")
    return entries


def parse_tpex_ex_dividend_history(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or str(payload.get("stat") or "").lower() != "ok":
        raise ValueError("TPEx historical ex-dividend API returned an invalid payload.")
    tables = payload.get("tables")
    rows = tables[0].get("data") if isinstance(tables, list) and tables else None
    if not isinstance(rows, list):
        raise ValueError("TPEx historical ex-dividend API returned no data array.")

    entries: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 15:
            continue
        stock_ratio_per_thousand = _decimal(row[14])
        entry = _ex_dividend_entry(
            provider=TPEX_PROVIDER,
            market="TPEX",
            source_url=TPEX_EX_DIVIDEND_HISTORY_URL,
            stock_id=row[1],
            stock_name=row[2],
            event_date=row[0],
            event_label=_history_event_label(row[8]),
            cash_dividend=row[13],
            stock_dividend_ratio=(
                stock_ratio_per_thousand / 1000
                if stock_ratio_per_thousand is not None
                else None
            ),
            timing_status="actual",
            source_name="TPEx 除權除息計算結果表",
        )
        if entry is not None:
            entry.update(_reported_adjustment_inputs(tables[0], row, ("除權息日期", "代號", "名稱")))
            entries.append(entry)
    if rows and not entries:
        raise ValueError("TPEx historical ex-dividend API returned no usable rows.")
    return entries


def _first_link(cell: Any) -> str | None:
    if cell is None:
        return None
    link = cell.find("a", href=True)
    if link is None:
        return None
    href = str(link.get("href") or "").strip()
    return href if href.startswith(("http://", "https://")) else None


_MOPS_MAINTENANCE_MARKERS = (
    "系統維護",
    "暫停服務",
    "服務暫停",
    "maintenance",
)
_MOPS_INVALID_RESPONSE_MARKERS = (
    "access denied",
    "captcha",
    "cloudflare",
    "robot check",
    "驗證碼",
    "存取遭拒",
)
_MOPS_EMPTY_MARKERS = ("查無資料", "無符合條件", "尚無資料", "no data")
_MOPS_HEADER_ALIASES = {
    "stock_id": ("公司代號", "公司代碼", "股票代號", "證券代號"),
    "stock_name": ("公司名稱", "股票名稱", "證券名稱"),
    "date_range": ("日期", "召開日期", "法人說明會日期", "活動日期"),
    "start_time": ("時間", "召開時間", "活動時間"),
    "location": ("地點", "召開地點", "活動地點"),
    "summary": ("說明", "摘要", "內容", "活動內容"),
    "company_url": ("公司網站", "公司網址"),
    "video_url": ("影音連結", "影音網址", "影音"),
}


def _normalized_mops_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip().lower()


def _mops_header_indexes(table: Any) -> dict[str, int]:
    header_row = table.find("tr")
    if header_row is None:
        return {}
    header_cells = header_row.find_all(["th", "td"], recursive=False)
    indexes: dict[str, int] = {}
    for index, cell in enumerate(header_cells):
        header = _normalized_mops_text(cell.get_text(" ", strip=True))
        for field, aliases in _MOPS_HEADER_ALIASES.items():
            if any(_normalized_mops_text(alias) == header for alias in aliases):
                indexes.setdefault(field, index)
                break
    return indexes


def _inspect_mops_conference_response(
    html: str,
) -> tuple[str, Any | None, list[Any], dict[str, int]]:
    raw_html = str(html or "")
    normalized = raw_html.lower()
    if any(marker in normalized for marker in _MOPS_MAINTENANCE_MARKERS):
        return "maintenance_page", None, [], {}
    if any(marker in normalized for marker in _MOPS_INVALID_RESPONSE_MARKERS):
        return "anti_bot_or_invalid_response", None, [], {}

    soup = BeautifulSoup(raw_html, "lxml")
    legacy_table = soup.select_one("table#myTable")
    if legacy_table is not None:
        rows = list(legacy_table.select("tr[data-type='body']"))
        if not rows:
            table_text = _normalized_mops_text(legacy_table.get_text(" ", strip=True))
            if not table_text or any(
                _normalized_mops_text(marker) in table_text
                for marker in _MOPS_EMPTY_MARKERS
            ):
                return "valid_empty", legacy_table, [], {}
            return "html_schema_changed", legacy_table, [], {}
        if any(len(row.find_all("td", recursive=False)) < 6 for row in rows):
            return "html_schema_changed", legacy_table, rows, {}
        return "valid_data", legacy_table, rows, {}

    for table in soup.find_all("table"):
        indexes = _mops_header_indexes(table)
        if not {"stock_id", "date_range", "summary"}.issubset(indexes):
            continue
        rows = [
            row
            for row in table.find_all("tr")
            if row.find_all("td", recursive=False)
            and row is not table.find("tr")
        ]
        if rows:
            return "html_schema_changed", table, rows, indexes
        return "valid_empty", table, [], indexes

    page_text = _normalized_mops_text(soup.get_text(" ", strip=True))
    if any(_normalized_mops_text(marker) in page_text for marker in _MOPS_EMPTY_MARKERS):
        return "valid_empty", None, [], {}
    if soup.find("table") is not None:
        return "html_schema_changed", None, [], {}
    return "anti_bot_or_invalid_response", None, [], {}


def classify_mops_conference_response(html: str) -> str:
    """Classify MOPS HTML without treating schema drift as an empty result."""

    classification, _table, _rows, _indexes = _inspect_mops_conference_response(
        html
    )
    return classification


def parse_mops_conferences(
    html: str,
    *,
    market: str,
) -> list[dict[str, Any]]:
    classification, _table, rows, header_indexes = (
        _inspect_mops_conference_response(html)
    )
    if classification == "valid_empty":
        return []
    if classification in {"maintenance_page", "anti_bot_or_invalid_response"}:
        raise MopsConferenceResponseError(
            f"MOPS investor-conference response classified as {classification}.",
            classification=classification,
        )
    if not rows:
        raise MopsConferenceResponseError(
            "MOPS investor-conference response schema changed and no usable table was found.",
            classification="html_schema_changed",
        )

    legacy_indexes = {
        "stock_id": 0,
        "stock_name": 1,
        "date_range": 2,
        "start_time": 3,
        "location": 4,
        "summary": 5,
        "company_url": 8,
        "video_url": 9,
    }
    indexes = header_indexes or legacy_indexes

    def cell_at(cells: list[Any], field: str) -> Any | None:
        index = indexes.get(field)
        return cells[index] if index is not None and index < len(cells) else None

    entries: list[dict[str, Any]] = []
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if len(cells) < 3:
            continue
        stock_id_cell = cell_at(cells, "stock_id")
        date_cell = cell_at(cells, "date_range")
        summary_cell = cell_at(cells, "summary")
        stock_id = (
            stock_id_cell.get_text(" ", strip=True) if stock_id_cell is not None else ""
        )
        stock_name_cell = cell_at(cells, "stock_name")
        stock_name = (
            stock_name_cell.get_text(" ", strip=True) or None
            if stock_name_cell is not None
            else None
        )
        start_date, end_date = _parse_date_range(
            date_cell.get_text(" ", strip=True) if date_cell is not None else ""
        )
        if not stock_id or start_date is None or end_date is None:
            continue
        start_time_cell = cell_at(cells, "start_time")
        location_cell = cell_at(cells, "location")
        start_time = (
            start_time_cell.get_text(" ", strip=True) or None
            if start_time_cell is not None
            else None
        )
        location = (
            location_cell.get_text(" ", strip=True) or None
            if location_cell is not None
            else None
        )
        summary = (
            summary_cell.get_text(" ", strip=True) or None
            if summary_cell is not None
            else None
        )
        company_url = _first_link(cell_at(cells, "company_url"))
        video_url = _first_link(cell_at(cells, "video_url"))
        conference_id = _event_id(
            MOPS_PROVIDER,
            "investor_conference",
            stock_id,
            start_date,
            end_date,
            start_time,
            summary,
        )
        financial_related = bool(_FINANCIAL_TOPIC.search(summary or ""))
        entries.append(
            {
                "event_id": conference_id,
                "event_type": "investor_conference",
                "timing_status": "scheduled",
                "provider": MOPS_PROVIDER,
                "market": market,
                "source_name": "MOPS 法人說明會一覽表",
                "source_url": MOPS_CONFERENCE_URL,
                "stock_id": stock_id,
                "stock_name": stock_name,
                "start_date": start_date,
                "end_date": end_date,
                "start_time": start_time,
                "title": "法人說明會",
                "summary": summary,
                "location": location,
                "cash_dividend": None,
                "stock_dividend_ratio": None,
                "financial_report_related": financial_related,
                "related_event_id": None,
                "company_url": company_url,
                "video_url": video_url,
            }
        )
        if _FINANCIAL_PUBLICATION.search(summary or ""):
            entries.append(
                {
                    **entries[-1],
                    "event_id": _event_id(
                        MOPS_PROVIDER,
                        "financial_report",
                        stock_id,
                        start_date,
                        start_time,
                        summary,
                    ),
                    "event_type": "financial_report",
                    "title": "財務報告公布",
                    "related_event_id": conference_id,
                }
            )
    if not entries:
        raise MopsConferenceResponseError(
            "MOPS investor-conference response contained rows but no usable events.",
            classification="html_schema_changed",
        )
    return entries


def _delisting_page(venue, url, params, timeout_seconds):
    response = get(url, provider=TWSE_PROVIDER if venue == "TWSE" else TPEX_PROVIDER,
        resource=RESOURCE, target=f"{venue}:delistings", timeout_seconds=timeout_seconds, params=params)
    response.raise_for_status()
    response.encoding = "utf-8"
    raw = response.text
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    receipt_id = f"{venue}.delisting:{digest}"
    fetched_at = datetime.now(timezone.utc).isoformat()
    return json.loads(raw), dict(receipt_id=receipt_id, fetched_at=fetched_at, content_hash=digest,
                                 url=response.url, raw_text=raw)


def fetch_venue_delistings(*, venue: str, year: int, timeout_seconds: float):
    is_twse = venue == "TWSE"
    url = TWSE_DELISTING_URL if is_twse else TPEX_DELISTING_URL
    params = {"response": "json"} if is_twse else {"response": "json", "date": str(year)}
    report, receipt = _delisting_page(venue, url, params, timeout_seconds)
    if is_twse:
        if report.get("title") != "終止上市公司" or not report.get("data"):
            raise ValueError("TWSE_DELISTING_REPORT_MISSING")
        table = report
        cols = [table["fields"].index(f) for f in ("上市編號", "公司名稱", "終止上市日期")]
        total = len(table["data"])
    else:
        if report.get("stat") != "ok" or report.get("date") != str(year) or len(report.get("tables", [])) != 1:
            raise ValueError("TPEX_DELISTING_REPORT_MISMATCH")
        table = report["tables"][0]
        cols = [table["fields"].index(f) for f in ("股票代號", "公司名稱", "終止上櫃日期")]
        total = int(table["totalCount"])
    receipts = []
    entries = []
    while True:
        receipts.append(receipt)
        lineage = dict(provider=TWSE_PROVIDER if is_twse else TPEX_PROVIDER, source=f"{venue.lower()}_official_delisting",
            authority="exchange", fetched_at=receipt["fetched_at"], raw_receipt_id=receipt["receipt_id"],
            content_hash=receipt["content_hash"])
        for row in table["data"]:
            code, name, effective = (row[i].strip() for i in cols)
            day = _parse_market_date(effective)
            if not day or not code or not name or (not is_twse and day.year != year):
                raise ValueError("DELISTING_REPORT_ROW_INVALID")
            entries.append(dict(event_id=f"{venue}:{code}:delisting:{day}", stock_id=code, stock_name=name,
                market=venue, event_type="delisting", start_date=day.isoformat(), end_date=day.isoformat(),
                lineage=lineage, source_url=receipt["url"]))
        if len(entries) == total:
            break
        if is_twse or not table["data"] or len(entries) > total:
            raise ValueError("DELISTING_REPORT_INCOMPLETE")
        paging = {"paging-table": 0, "paging-size": len(table["data"]), "paging-offset": len(entries)}
        table, receipt = _delisting_page(venue, url, {**params, **paging}, timeout_seconds)
        if table.get("stat") != "ok" or table.get("date") != str(year) or table.get("totalCount") != total:
            raise ValueError("DELISTING_REPORT_CHANGED_DURING_PAGING")
    if len({entry["event_id"] for entry in entries}) != total:
        raise ValueError("DELISTING_REPORT_DUPLICATE")
    return dict(entries=entries, request_count=len(receipts), raw_receipts=receipts)


PRICE_REFERENCE_REPORTS = {
    ("TWSE", "capital_reduction"): ("https://www.twse.com.tw/rwd/zh/reducation/TWTAUU", date(2011, 1, 1)),
    ("TWSE", "par_change"): ("https://www.twse.com.tw/rwd/zh/change/TWTB8U", date(2019, 1, 1)),
    ("TWSE", "etf_split_or_reverse"): ("https://www.twse.com.tw/rwd/zh/split/TWTCAU", date(2024, 1, 1)),
    ("TPEX", "capital_reduction"): ("https://www.tpex.org.tw/www/zh-tw/bulletin/revivt", date(2013, 1, 1)),
    ("TPEX", "par_change"): ("https://www.tpex.org.tw/www/zh-tw/bulletin/pvChgRslt", date(2019, 9, 9)),
    ("TPEX", "etf_split"): ("https://www.tpex.org.tw/www/zh-tw/bulletin/etfSplitRslt", date(2021, 6, 1)),
    ("TPEX", "etf_reverse_split"): ("https://www.tpex.org.tw/www/zh-tw/bulletin/etfRvsRslt", date(2021, 6, 1)),
}


# These two start dates are published by the report owners. The other dates
# in PRICE_REFERENCE_REPORTS describe the previously checked adapter range.
PRICE_REFERENCE_PUBLISHED_START = {
    ("TWSE", "capital_reduction"): date(2011, 1, 1),
    ("TPEX", "capital_reduction"): date(2013, 1, 1),
}


def fetch_price_reference_history(*, venue: str, family: str, date_from: date, date_to: date, timeout_seconds: float):
    """Exchange resumption price report. Keep the exact requested interval and receipt."""
    url, _ = PRICE_REFERENCE_REPORTS[venue, family]
    if date_from > date_to:
        raise ValueError("PRICE_REFERENCE_INVALID_RANGE")
    if date_from < PRICE_REFERENCE_PUBLISHED_START.get((venue, family), date.min):
        raise ValueError("PRICE_REFERENCE_BEFORE_PUBLISHED_ARCHIVE")
    fmt = "%Y%m%d" if venue == "TWSE" else "%Y/%m/%d"
    response = get(url, provider=TWSE_PROVIDER if venue == "TWSE" else TPEX_PROVIDER,
        resource=RESOURCE, target=f"{venue}:{family}:{date_from}:{date_to}",
        params={"startDate": date_from.strftime(fmt), "endDate": date_to.strftime(fmt), "response": "json"},
        timeout_seconds=timeout_seconds)
    response.raise_for_status()
    response.encoding = "utf-8"
    return parse_price_reference_history(venue=venue, family=family, date_from=date_from, date_to=date_to,
        raw=response.text, url=response.url, fetched_at=datetime.now(timezone.utc))


def parse_price_reference_history(*, venue, family, date_from, date_to, raw, url, fetched_at):
    """Replay the exact exchange report under its original scope and evidence time."""
    expected_url, _ = PRICE_REFERENCE_REPORTS[venue, family]
    if url.partition("?")[0] != expected_url or date_from > date_to:
        raise ValueError("PRICE_REFERENCE_ARCHIVE_SCOPE_MISMATCH")
    result = json.loads(raw)
    start, end = date_from.strftime("%Y%m%d"), date_to.strftime("%Y%m%d")
    if str(result.get("stat", "")).lower() != "ok":
        raise ValueError("PRICE_REFERENCE_ARCHIVE_UNCONFIRMED")
    if venue == "TWSE":
        table = result
        echo = (result.get("params") or {}) if family == "par_change" else result
        scope_matches = (echo.get("strDate" if family == "capital_reduction" else "startDate"),
                         echo.get("endDate")) == (start, end)
        price_fields = ("停止買賣前收盤價格", "恢復買賣參考價")
        code_field = "ETF代號" if family.startswith("etf_") else "股票代號"
    else:
        tables = result.get("tables") or []
        table = tables[0] if len(tables) == 1 else {}
        scope_matches = (result.get("date") == f"{start}~{end}" and isinstance(table.get("data"), list)
                         and table.get("totalCount") == len(table["data"]))
        price_fields = ("最後交易日之收盤價格", "減資恢復買賣開始日參考價格" if family == "capital_reduction" else "恢復買賣開始參考價")
        code_field = "股票代號" if family == "capital_reduction" else "證券代號"
    if not scope_matches or not isinstance(table.get("data"), list):
        raise ValueError("PRICE_REFERENCE_ARCHIVE_SCOPE_MISMATCH")
    columns = [table["fields"].index(name) for name in ("恢復買賣日期", code_field, *price_fields)]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    fetched = fetched_at.isoformat()
    receipt_id = f"tw.{family}:{venue}:{start}:{end}:{digest}"
    lineage = dict(provider=TWSE_PROVIDER if venue == "TWSE" else TPEX_PROVIDER,
        source=f"official_{family}_reference", authority="exchange", fetched_at=fetched,
        raw_receipt_id=receipt_id, content_hash=digest)
    entries = []
    identities = set()
    for row in table["data"]:
        effective, code, prior, reference = [row[i] for i in columns]
        day = _parse_market_date(effective)
        if not day or not date_from <= day <= date_to or not isinstance(code, str) or not code.strip():
            raise ValueError("PRICE_REFERENCE_ARCHIVE_ROW_INVALID")
        code = code.strip()
        identity = (code, day)
        if identity in identities:
            raise ValueError("PRICE_REFERENCE_DUPLICATE_EVENT")
        identities.add(identity)
        entries.append(dict(event_id=f"{venue}:{family}:{code}:{day}",
            event_type="capital_reduction" if family == "capital_reduction" else "price_basis_change", subtype=family,
            start_date=day.isoformat(), end_date=day.isoformat(), stock_id=code.strip(), market=venue,
            source_url=url, lineage=lineage, adjustment_inputs={
                "preclose": str(prior).replace(",", ""), "reference_price": str(reference).replace(",", "")}))
    window = dict(window_id=f"{venue}:{family}:{start}:{end}", event_types=[family],
        scope="venue_etfs" if family.startswith("etf_") else "venue_ordinary_stocks",
        market=venue, start_date=date_from.isoformat(), end_date=date_to.isoformat(),
        complete=True, lineage=lineage)
    return dict(entries=entries, evidence_windows=[window], request_count=1,
        raw_receipts=[dict(receipt_id=receipt_id, url=url, fetched_at=fetched, raw_text=raw, content_hash=digest)])


def fetch_twse_ex_dividends(*, timeout_seconds: int = 20) -> list[dict[str, Any]]:
    payload = get_json(
        TWSE_EX_DIVIDEND_URL,
        provider=TWSE_PROVIDER,
        resource=RESOURCE,
        target="TWSE",
        timeout_seconds=timeout_seconds,
    )
    return parse_twse_ex_dividends(payload)


def fetch_tpex_ex_dividends(*, timeout_seconds: int = 20) -> list[dict[str, Any]]:
    payload = get_json(
        TPEX_EX_DIVIDEND_URL,
        provider=TPEX_PROVIDER,
        resource=RESOURCE,
        target="TPEX",
        timeout_seconds=timeout_seconds,
    )
    return parse_tpex_ex_dividends(payload)


def twse_empty_ex_dividend_report(report, *, first, last, url, fetched_at):
    """TWT49U omits the date echo for its specific no-results response."""
    if (not isinstance(report, dict) or report.get("stat") != "很抱歉，沒有符合條件的資料!"
            or set(report) - {"stat", "data", "date", "total"} or report.get("data") not in (None, [])
            or not (report.get("total") is None or type(report["total"]) is int and report["total"] == 0)
            or not isinstance(url, str) or url.partition("?")[0] != TWSE_EX_DIVIDEND_HISTORY_URL
            or fetched_at is None or fetched_at.utcoffset() is None
            or not TWSE_EX_DIVIDEND_HISTORY_START <= first <= last < fetched_at.astimezone(ZoneInfo("Asia/Taipei")).date()):
        return False
    request = urlsplit(url)
    return not request.fragment and parse_qs(request.query, keep_blank_values=True) == {
        "startDate": [first.strftime("%Y%m%d")], "endDate": [last.strftime("%Y%m%d")], "response": ["json"]}


def ex_dividend_report_complete(report, venue, first, last, row_count):
    start, end = first.strftime("%Y%m%d"), last.strftime("%Y%m%d")
    if venue == "TWSE":
        return ((report.get("strDate"), report.get("endDate")) == (start, end)
                and (report.get("fields") or [])[:3] == ["資料日期", "股票代號", "股票名稱"]
                and str(report.get("title", "")).endswith("除權除息計算結果表")
                and isinstance(report.get("data"), list) and len(report["data"]) == row_count)
    table = (report.get("tables") or [{}])[0]
    return (report.get("date") == f"{start}~{end}" and (table.get("fields") or [])[:3] == ["除權息日期", "代號", "名稱"]
            and isinstance(table.get("data"), list) and len(table["data"]) == table.get("totalCount") == row_count)


class _ExDividendRows(list):
    """List-compatible history result retaining the single underlying venue report."""

    def __init__(self, entries, response, *, venue, first, last, fetched_at=None):
        raw = response.text
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        fetched_at = fetched_at or datetime.now(timezone.utc)
        fetched = fetched_at.isoformat()
        ref = f"{venue}:ex_dividend:{first}:{last}:{digest}"
        report = response.json()
        verified_empty = (venue == "TWSE" and not entries and twse_empty_ex_dividend_report(
            report, first=first, last=last, url=response.url, fetched_at=fetched_at))
        complete = verified_empty or ex_dividend_report_complete(report, venue, first, last, len(entries))
        self.raw_receipt = dict(receipt_id=ref, url=response.url, content_hash=digest, market=venue,
                                date_from=first.isoformat(), date_to=last.isoformat(),
                                complete=complete, fetched_at=fetched, raw_text=raw)
        if verified_empty:
            self.raw_receipt["scope_proof"] = "twse_empty_request"
        source = f"{venue.lower()}_ex_dividend_history"
        for entry in entries:
            if entry["market"] != venue or not first <= entry["start_date"] <= last:
                raise ValueError("EX_DIVIDEND_REPORT_SCOPE_CONFLICT")
            entry["lineage"] = dict(provider=entry["provider"], source=source, authority="exchange",
                                    raw_receipt_id=ref, content_hash=digest, fetched_at=fetched)
        super().__init__(entries)


def fetch_twse_ex_dividend_history(
    *,
    date_from: date,
    date_to: date,
    timeout_seconds: int = 20,
) -> list[dict[str, Any]]:
    response = get(
        TWSE_EX_DIVIDEND_HISTORY_URL,
        provider=TWSE_PROVIDER,
        resource=RESOURCE,
        target=f"TWSE:{date_from.isoformat()}:{date_to.isoformat()}",
        timeout_seconds=timeout_seconds,
        params={
            "startDate": date_from.strftime("%Y%m%d"),
            "endDate": date_to.strftime("%Y%m%d"),
            "response": "json",
        },
    )
    response.raise_for_status()
    response.encoding = "utf-8"
    fetched_at = datetime.now(timezone.utc)
    payload = response.json()
    if twse_empty_ex_dividend_report(payload, first=date_from, last=date_to, url=response.url, fetched_at=fetched_at):
        rows = []
    else:
        rows = parse_twse_ex_dividend_history(payload)
    return _ExDividendRows(rows, response, venue="TWSE", first=date_from, last=date_to, fetched_at=fetched_at)


def fetch_tpex_ex_dividend_history(
    *,
    date_from: date,
    date_to: date,
    timeout_seconds: int = 20,
) -> list[dict[str, Any]]:
    response = post(
        TPEX_EX_DIVIDEND_HISTORY_URL,
        provider=TPEX_PROVIDER,
        resource=RESOURCE,
        target=f"TPEX:{date_from.isoformat()}:{date_to.isoformat()}",
        timeout_seconds=timeout_seconds,
        headers={
            **DEFAULT_HEADERS,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://www.tpex.org.tw/zh-tw/announce/market/ex/cal.html",
        },
        data={
            "startDate": date_from.strftime("%Y/%m/%d"),
            "endDate": date_to.strftime("%Y/%m/%d"),
            "response": "json",
        },
    )
    response.raise_for_status()
    response.encoding = "utf-8"
    return _ExDividendRows(parse_tpex_ex_dividend_history(response.json()), response,
                           venue="TPEX", first=date_from, last=date_to)


def _month_windows(as_of: date, count: int) -> list[tuple[int, int]]:
    windows: list[tuple[int, int]] = []
    year = as_of.year
    month = as_of.month
    for offset in range(max(1, count)):
        zero_based = month - 1 + offset
        windows.append((year + zero_based // 12, zero_based % 12 + 1))
    return windows


def _mops_window_label(year: int, month: int | None) -> str:
    return f"{year}-{month:02d}" if month is not None else str(year)


def _mops_failure_from_exception(
    exc: BaseException,
    *,
    market: str,
    year: int,
    month: int | None,
    attempt_count: int,
) -> MopsConferenceWindowFailure:
    failure = provider_http_failure(exc)
    if failure is not None:
        target_parts = failure.context.target.rsplit(":", 1)
        stage = target_parts[-1] if len(target_parts) == 2 else "request"
        status = failure.status
        exception_type = failure.exception_type or type(exc).__name__
        message = failure.error_message or str(exc).strip() or exception_type
        retryable = status in {"error", "timeout"} or (
            failure.http_status_code is not None
            and failure.http_status_code >= 500
        )
        return MopsConferenceWindowFailure(
            provider=MOPS_PROVIDER,
            market=market,
            window=_mops_window_label(year, month),
            stage=stage,
            status=status,
            exception_type=exception_type,
            attempt_count=attempt_count,
            retryable=retryable,
            message=message,
            http_status_code=failure.http_status_code,
            rate_limited=failure.rate_limited,
            retry_after_seconds=failure.retry_after_seconds,
        )

    stage = str(getattr(exc, "stage", "parse") or "parse")
    exception_type = str(
        getattr(exc, "exception_type", type(exc).__name__)
        or type(exc).__name__
    )
    return MopsConferenceWindowFailure(
        provider=MOPS_PROVIDER,
        market=market,
        window=_mops_window_label(year, month),
        stage=stage,
        status="invalid_response",
        exception_type=exception_type,
        attempt_count=attempt_count,
        retryable=False,
        message=str(exc).strip() or exception_type,
    )


def _fetch_mops_conference_window(
    *,
    market_kind: str,
    market: str,
    year: int,
    month: int | None,
    timeout_seconds: int,
    checkpoint: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    month_text = f"{month:02d}" if month is not None else ""
    target_window = f"{year}-{month_text}" if month_text else str(year)
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "Referer": MOPS_RESULT_REFERER,
    }
    redirect_response = post(
        MOPS_REDIRECT_URL,
        provider=MOPS_PROVIDER,
        resource=RESOURCE,
        target=f"{market}:{target_window}:redirect",
        timeout_seconds=timeout_seconds,
        headers=headers,
        json={
            "apiName": "ajax_t100sb02_1",
            "parameters": {
                "TYPEK": market_kind,
                "year": str(year - 1911),
                "month": month_text,
                "co_id": "",
                "encodeURIComponent": 1,
                "step": 1,
                "firstin": 1,
                "off": 1,
            },
        },
    )
    redirect_response.raise_for_status()
    redirect_response.encoding = "utf-8"
    try:
        redirect_payload = redirect_response.json()
    except Exception as exc:
        raise MopsConferenceStageError(
            str(exc).strip() or "MOPS redirect response was not valid JSON.",
            stage="redirect_payload",
            exception_type=type(exc).__name__,
        ) from exc
    result_url = str(
        ((redirect_payload.get("result") or {}).get("url")) or ""
    ).strip()
    if redirect_payload.get("code") != 200 or not result_url.startswith("https://"):
        raise MopsConferenceStageError(
            "MOPS did not return a usable signed result URL.",
            stage="redirect_payload",
            exception_type="InvalidRedirectPayload",
        )

    if checkpoint is not None:
        checkpoint()
    result_response = get(
        result_url,
        provider=MOPS_PROVIDER,
        resource=RESOURCE,
        target=f"{market}:{target_window}:result",
        timeout_seconds=timeout_seconds,
        headers={
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
            "Accept": "text/html,*/*",
            "Referer": MOPS_RESULT_REFERER,
        },
    )
    result_response.raise_for_status()
    result_response.encoding = "utf-8"
    try:
        return parse_mops_conferences(result_response.text, market=market)
    except Exception as exc:
        raise MopsConferenceStageError(
            str(exc).strip() or "MOPS result page could not be parsed.",
            stage="parse",
            exception_type=type(exc).__name__,
        ) from exc


def _fetch_mops_window_with_retries(
    *,
    market_kind: str,
    market: str,
    year: int,
    month: int | None,
    timeout_seconds: int,
    max_attempts: int,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[
    list[dict[str, Any]],
    int,
    MopsConferenceWindowFailure | None,
    int,
]:
    bounded_attempts = max(1, min(int(max_attempts), 3))
    for attempt in range(1, bounded_attempts + 1):
        if checkpoint is not None:
            checkpoint()
        try:
            entries = _fetch_mops_conference_window(
                market_kind=market_kind,
                market=market,
                year=year,
                month=month,
                timeout_seconds=timeout_seconds,
                **({"checkpoint": checkpoint} if checkpoint is not None else {}),
            )
            return entries, attempt * 2, None, attempt - 1
        except Exception as exc:
            if checkpoint is not None:
                checkpoint()
            failure = _mops_failure_from_exception(
                exc,
                market=market,
                year=year,
                month=month,
                attempt_count=attempt,
            )
            if failure.retryable and attempt < bounded_attempts:
                continue
            return [], attempt * 2, failure, attempt - 1

    raise AssertionError("Bounded MOPS retry loop exited unexpectedly.")


def fetch_mops_conferences(
    *,
    as_of: date,
    month_count: int = 2,
    timeout_seconds: int = 20,
    max_attempts: int = 2,
    checkpoint: Callable[[], None] | None = None,
) -> MopsConferenceBatch:
    windows = _month_windows(as_of, month_count)
    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    failures: list[MopsConferenceWindowFailure] = []
    successful_windows: list[str] = []
    recovered_windows: list[str] = []
    request_count = 0
    retry_count = 0
    for market_kind, market in (("sii", "TWSE"), ("otc", "TPEX")):
        for year, month in windows:
            fetched, requests_used, failure, retries_used = _fetch_mops_window_with_retries(
                market_kind=market_kind,
                market=market,
                year=year,
                month=month,
                timeout_seconds=timeout_seconds,
                max_attempts=max_attempts,
                **({"checkpoint": checkpoint} if checkpoint is not None else {}),
            )
            request_count += requests_used
            retry_count += retries_used
            window_key = f"{market}:{_mops_window_label(year, month)}"
            if failure is not None:
                failures.append(failure)
                errors.append(failure.summary())
                continue
            entries.extend(fetched)
            successful_windows.append(window_key)
            if retries_used:
                recovered_windows.append(window_key)

    deduped = {entry["event_id"]: entry for entry in entries}
    coverage_start = date(windows[0][0], windows[0][1], 1)
    last_year, last_month = windows[-1]
    coverage_end = date(last_year, last_month, monthrange(last_year, last_month)[1])
    return MopsConferenceBatch(
        entries=sorted(
            deduped.values(),
            key=lambda item: (
                item["start_date"],
                item.get("start_time") or "",
                item["stock_id"],
                item["event_type"],
            ),
        ),
        request_count=request_count,
        errors=errors,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        failures=failures,
        successful_windows=successful_windows,
        recovered_windows=recovered_windows,
        retry_count=retry_count,
    )


def fetch_mops_conference_history(
    *,
    year: int,
    as_of: date,
    timeout_seconds: int = 20,
    max_attempts: int = 2,
) -> MopsConferenceBatch:
    coverage_start = date(year, 1, 1)
    coverage_end = min(date(year, 12, 31), as_of - timedelta(days=1))
    if coverage_end < coverage_start:
        return MopsConferenceBatch(
            entries=[],
            request_count=0,
            errors=[],
            coverage_start=coverage_start,
            coverage_end=coverage_start,
        )

    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    failures: list[MopsConferenceWindowFailure] = []
    successful_windows: list[str] = []
    recovered_windows: list[str] = []
    request_count = 0
    retry_count = 0
    for market_kind, market in (("sii", "TWSE"), ("otc", "TPEX")):
        fetched, requests_used, failure, retries_used = _fetch_mops_window_with_retries(
            market_kind=market_kind,
            market=market,
            year=year,
            month=None,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
        )
        request_count += requests_used
        retry_count += retries_used
        window_key = f"{market}:{year}"
        if failure is not None:
            failures.append(failure)
            errors.append(failure.summary())
            continue
        entries.extend(
            entry
            for entry in fetched
            if coverage_start <= entry["start_date"] <= coverage_end
        )
        successful_windows.append(window_key)
        if retries_used:
            recovered_windows.append(window_key)

    deduped = {entry["event_id"]: entry for entry in entries}
    return MopsConferenceBatch(
        entries=sorted(
            deduped.values(),
            key=lambda item: (
                item["start_date"],
                item.get("start_time") or "",
                item["stock_id"],
                item["event_type"],
            ),
        ),
        request_count=request_count,
        errors=errors,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        failures=failures,
        successful_windows=successful_windows,
        recovered_windows=recovered_windows,
        retry_count=retry_count,
    )


__all__ = [
    "MOPS_CONFERENCE_URL",
    "MOPS_PROVIDER",
    "MopsConferenceBatch",
    "MopsConferenceWindowFailure",
    "TPEX_EX_DIVIDEND_URL",
    "TPEX_EX_DIVIDEND_HISTORY_URL",
    "TPEX_PROVIDER",
    "TWSE_EX_DIVIDEND_URL",
    "TWSE_EX_DIVIDEND_HISTORY_URL",
    "TWSE_PROVIDER",
    "fetch_mops_conference_history",
    "fetch_mops_conferences",
    "fetch_tpex_ex_dividend_history",
    "fetch_tpex_ex_dividends",
    "fetch_twse_ex_dividend_history",
    "fetch_twse_ex_dividends",
    "parse_mops_conferences",
    "parse_tpex_ex_dividend_history",
    "parse_tpex_ex_dividends",
    "parse_twse_ex_dividend_history",
    "parse_twse_ex_dividends",
]
