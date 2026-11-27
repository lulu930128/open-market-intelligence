from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

from bs4 import BeautifulSoup
from bs4.element import Tag

from app.market.providers._http import DEFAULT_HEADERS, get, get_json, post


TWSE_ETF_PROFILE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"
MOPS_ETF_NAV_URL = "https://mopsov.twse.com.tw/mops/web/ajax_t78sb35"


class TaiwanEtfProviderError(RuntimeError):
    pass


class EtfTradingUnitDateMismatch(TaiwanEtfProviderError):
    pass


ETF_PRODUCT_URLS = {
    "TWSE": "https://www.twse.com.tw/rwd/zh/ETF/list",
    "TPEX": "https://info.tpex.org.tw/api/etfFilter",
}
ETF_DUAL_URLS = {
    "TWSE": "https://www.twse.com.tw/rwd/zh/tradingSystem/TWTBDU",
    "TPEX": "https://www.tpex.org.tw/www/zh-tw/ETF/dualEtf",
}


@dataclass(frozen=True)
class TaiwanEtfListing:
    symbol: str
    name: str
    listed: date
    issuer: str | None
    trading_currency: str | None = None


@dataclass(frozen=True)
class EtfTurnoverReferences:
    units: dict[str, tuple[str, int]]
    listings: dict[str, TaiwanEtfListing]
    trade_date: date


@dataclass(frozen=True)
class EtfReferenceReceipt:
    url: str
    method: str
    raw_text: str
    fetched_at: datetime


def parse_etf_listings(venue: str, raw: str) -> dict[str, TaiwanEtfListing]:
    body = json.loads(raw)
    rows = body.get("data")
    if not rows or not isinstance(rows, list):
        raise TaiwanEtfProviderError("ETF_CATALOG_EMPTY")
    result = {}
    for row in rows:
        if venue == "TWSE":
            if body.get("stat") != "OK" or body.get("fields", [])[:4] != ["上市日期", "證券代號", "證券簡稱", "發行人"]:
                raise TaiwanEtfProviderError("ETF_CATALOG_FIELDS_INVALID")
            # Each currency listing has its own name, identifier and listing date.
            dates, codes, names = (re.split(r"<br\s*/?>", cell, flags=re.I) for cell in row[:3])
            issuer = row[3]
        elif venue == "TPEX" and body.get("status") == "success":
            dates, codes, names = [row["listingDate"]], [row["stockNo"]], [row["stockName"]]
            issuer = row.get("issuer")
        else:
            raise TaiwanEtfProviderError("ETF_CATALOG_VENUE_UNCONFIRMED")
        for value, code, name in zip(dates, codes, names, strict=True):
            annotations = [match[1] for cell in ((value, code, name) if venue == "TWSE" else (name,))
                           if (match := re.search(r"\((新臺幣|新台幣|美元|人民幣)\)$", cell.strip()))]
            currencies = {"新臺幣": "TWD", "新台幣": "TWD", "美元": "USD", "人民幣": "CNY"}
            currency_set = {currencies[label] for label in annotations}
            if len(currency_set) > 1:
                raise TaiwanEtfProviderError("ETF_CATALOG_CURRENCY_CONFLICT")
            currency = next(iter(currency_set)) if len(annotations) == (3 if venue == "TWSE" else 1) else None
            code = re.sub(r"\([^()]+\)$", "", code).strip()
            day = _roc_date(value.split("(", 1)[0])
            if not re.fullmatch(r"[0-9]{4,6}[A-Z]?", code) or code in result or not name.strip() or day is None:
                raise TaiwanEtfProviderError("ETF_CATALOG_IDENTITY_INVALID")
            result[code] = TaiwanEtfListing(code, name.strip(), day, issuer, currency)
    return result


def parse_etf_trading_units(raw: str, day: date) -> dict[str, tuple[str, int]]:
    body = json.loads(raw)
    tables = {table.get("title"): table for table in body.get("tables", [])}
    dual = tables.get("雙幣ETF代號對照及交易資訊", {})
    ymd = day.strftime("%Y%m%d")
    # The historical query date and the currency-rate table may both differ
    # from the date printed on the exchange's dual-security mapping.
    dates = [str(dual[key]).strip() for key in ("hints", "subtitle") if dual.get(key)]
    roc_year = day.year - 1911
    month = f"0?{day.month}" if day.month < 10 else str(day.month)
    dom = f"0?{day.day}" if day.day < 10 else str(day.day)
    printed_date = rf"{roc_year}(?:年{month}月{dom}日|/{month}/{dom})"
    if (str(body.get("stat")).lower() != "ok" or not dates
            or dual.get("fields") != ["代號", "簡稱", "幣別", "交易單位"] * 2):
        raise TaiwanEtfProviderError("ETF_TRADING_UNIT_SCOPE_UNCONFIRMED")
    if body.get("date", ymd) != ymd or any(not re.fullmatch(printed_date, value) for value in dates):
        raise EtfTradingUnitDateMismatch("ETF_TRADING_UNIT_DATE_MISMATCH")
    result = {}
    for row in dual["data"]:
        if len(row) != 8 or row[2].strip() != "TWD" or row[6].strip() == "TWD":
            raise TaiwanEtfProviderError("ETF_TRADING_UNIT_PAIR_INVALID")
        for offset in (0, 4):
            symbol = row[offset].strip()
            currency = row[offset + 2].strip()
            shares = int(row[offset + 3])
            if symbol in result or not re.fullmatch(r"[A-Z]{3}", currency) or shares < 1:
                raise TaiwanEtfProviderError("ETF_TRADING_UNIT_ROW_INVALID")
            result[symbol] = (currency, shares)
    return result


def daily_turnover_currency(kind: str, symbol: str, units=None, *, instrument_name=None) -> str | None:
    if kind != "etf":
        return "TWD"
    if isinstance(units, EtfTurnoverReferences):
        entry = units.listings.get(symbol)
        listed_currency = None
        if entry and entry.listed <= units.trade_date and entry.trading_currency and instrument_name:
            name = re.sub(r"\((新臺幣|新台幣|美元|人民幣)\)$", "", entry.name).strip()
            if instrument_name.strip() in (name, entry.name):
                listed_currency = entry.trading_currency
        pair = units.units.get(symbol)
        if pair and listed_currency and pair[0] != listed_currency:
            return None
        if pair or listed_currency:
            return pair[0] if pair else listed_currency
        units = None
    if units and symbol in units:
        return units[symbol][0]
    # TWSE securities coding principles, section I.13: the separate
    # foreign-currency ETF classes (e.g. K/C/V) need instrument evidence.
    return "TWD" if re.fullmatch(r"00(?:\d{2,4}|\d{3}[ABDLRTU])", symbol) else None


def fetch_etf_reference(venue: str, kind: str, day: date, *, timeout_seconds=None) -> EtfReferenceReceipt:
    if kind == "products":
        url = ETF_PRODUCT_URLS[venue]
        method = "POST" if venue == "TPEX" else "GET"
        params = {} if method == "POST" else {"response": "json"}
    elif kind == "trading_units":
        url = ETF_DUAL_URLS[venue]
        method = "GET"
        params = {"date": day.strftime("%Y%m%d" if venue == "TWSE" else "%Y/%m/%d"), "response": "json"}
    else:
        raise ValueError(f"Unknown ETF reference {kind}")
    request = post if method == "POST" else get
    response = request(url, provider=venue.lower(), resource=f"etf_{kind}", target=day.isoformat(),
                         params=params, headers=DEFAULT_HEADERS,
                         **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}))
    response.raise_for_status()
    return EtfReferenceReceipt(response.url, method, response.content.decode("utf-8-sig"), datetime.now(timezone.utc))


@dataclass(frozen=True)
class TaiwanEtfProfileRecord:
    stock_id: str
    report_date: date | None
    fund_short_name: str | None
    fund_name: str | None
    fund_name_en: str | None
    fund_type: str | None
    benchmark_name: str | None
    is_customized_index: bool | None
    investment_scope: str | None
    has_performance_benchmark: bool | None
    performance_benchmark_name: str | None
    has_foreign_components: bool | None
    tax_id: str | None
    established_date: date | None
    listed_date: date | None
    fund_manager: str | None
    issued_units: int | None
    custodian: str | None


@dataclass(frozen=True)
class TaiwanEtfNavRecord:
    stock_id: str
    nav_date: date
    issuer_name: str | None
    fund_name: str | None
    nav: Decimal | None
    previous_nav: Decimal | None
    nav_change: Decimal | None
    nav_change_pct: Decimal | None
    close_price: Decimal | None
    premium_discount_pct: Decimal | None
    benchmark_name: str | None = None
    benchmark_date: date | None = None
    benchmark_close: Decimal | None = None
    benchmark_previous_close: Decimal | None = None
    benchmark_change: Decimal | None = None
    benchmark_change_pct: Decimal | None = None


def _text(value: object) -> str | None:
    normalized = " ".join(str(value or "").replace("\u3000", " ").split()).strip()
    if not normalized or normalized in {"-", "--", "不適用"}:
        return None
    return normalized


def _roc_date(value: object) -> date | None:
    normalized = _text(value)
    if normalized is None:
        return None
    digits = re.sub(r"\D", "", normalized)
    try:
        if len(digits) == 7:
            return date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
        if len(digits) == 8:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError as exc:
        raise TaiwanEtfProviderError(f"Invalid ETF date value: {normalized!r}") from exc
    raise TaiwanEtfProviderError(f"Unsupported ETF date value: {normalized!r}")


def _decimal(value: object) -> Decimal | None:
    normalized = _text(value)
    if normalized is None:
        return None
    normalized = normalized.replace(",", "").replace("%", "")
    try:
        return Decimal(normalized)
    except InvalidOperation as exc:
        raise TaiwanEtfProviderError(f"Invalid ETF numeric value: {value!r}") from exc


def _integer(value: object) -> int | None:
    parsed = _decimal(value)
    return int(parsed) if parsed is not None else None


def _boolean(value: object) -> bool | None:
    normalized = _text(value)
    if normalized == "是":
        return True
    if normalized == "否":
        return False
    return None


def parse_twse_etf_profiles(payload: object) -> tuple[TaiwanEtfProfileRecord, ...]:
    if not isinstance(payload, list):
        raise TaiwanEtfProviderError("TWSE ETF profile payload must be a list.")

    records: list[TaiwanEtfProfileRecord] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        stock_id = _text(row.get("基金代號"))
        if stock_id is None:
            continue
        records.append(
            TaiwanEtfProfileRecord(
                stock_id=stock_id,
                report_date=_roc_date(row.get("出表日期")),
                fund_short_name=_text(row.get("基金簡稱")),
                fund_name=_text(row.get("基金中文名稱")),
                fund_name_en=_text(row.get("基金英文名稱")),
                fund_type=_text(row.get("基金類型")),
                benchmark_name=_text(row.get("標的指數/追蹤指數名稱")),
                is_customized_index=_boolean(
                    row.get("標的指數是否為客製化或需揭露相關資訊之指數")
                ),
                investment_scope=_text(row.get("股票及債券投資比例說明")),
                has_performance_benchmark=_boolean(row.get("是否設有績效指標")),
                performance_benchmark_name=_text(row.get("績效指標中文名稱"))
                or _text(row.get("績效指標英文名稱")),
                has_foreign_components=_boolean(row.get("是否包含國外成分股")),
                tax_id=_text(row.get("基金統一編號")),
                established_date=_roc_date(row.get("成立日期")),
                listed_date=_roc_date(row.get("上市日期")),
                fund_manager=_text(row.get("基金經理人")),
                issued_units=_integer(row.get("發行單位數/轉換數")),
                custodian=_text(row.get("保管機構")),
            )
        )

    if not records:
        raise TaiwanEtfProviderError("TWSE ETF profile payload contained no valid fund rows.")
    return tuple(records)


def fetch_twse_etf_profile(
    stock_id: str,
    *,
    fetch_json: Callable[..., Any] = get_json,
) -> TaiwanEtfProfileRecord:
    payload = fetch_json(
        TWSE_ETF_PROFILE_URL,
        provider="twse_openapi",
        resource="etf_profile",
        target=stock_id,
        timeout_seconds=20,
    )
    for record in parse_twse_etf_profiles(payload):
        if record.stock_id == stock_id:
            return record
    raise TaiwanEtfProviderError(f"TWSE ETF profile did not contain stock_id={stock_id}.")


def _row_values(row: Any) -> list[str]:
    return [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]


def _benchmark_from_rows(rows: list[Any], start: int) -> tuple[object, ...] | None:
    for candidate in rows[start : start + 3]:
        values = _row_values(candidate)
        if len(values) < 6 or any(re.fullmatch(r"\d{4,6}[A-Z]?", value) for value in values):
            continue
        for date_index, value in enumerate(values):
            if not re.fullmatch(r"(?:\d{3}|\d{4})[/.-]\d{1,2}[/.-]\d{1,2}", value):
                continue
            if date_index < 1 or len(values) < date_index + 5:
                continue
            return (
                _text(values[date_index - 1]),
                _roc_date(value),
                _decimal(values[date_index + 1]),
                _decimal(values[date_index + 2]),
                _decimal(values[date_index + 3]),
                _decimal(values[date_index + 4]),
            )
    return None


def _mops_fund_row(
    code_cell: Tag,
    *,
    next_code_cell: Tag | None,
) -> tuple[Tag, list[str], int] | None:
    parent = code_cell.parent
    if isinstance(parent, Tag) and parent.name == "tr":
        values = _row_values(parent)
        try:
            code_index = values.index(code_cell.get_text(" ", strip=True))
        except ValueError:
            code_index = -1
        data = values[code_index + 1 :] if code_index >= 0 else values
        date_index = next(
            (
                idx
                for idx, value in enumerate(data)
                if re.fullmatch(r"(?:\d{3}|\d{4})[/.-]\d{1,2}[/.-]\d{1,2}", value)
            ),
            None,
        )
        if date_index is not None and date_index >= 1 and len(data) >= date_index + 7:
            return parent, data, date_index

    for node in code_cell.next_elements:
        if node is next_code_cell:
            break
        if not isinstance(node, Tag) or node.name != "tr":
            continue
        values = _row_values(node)
        date_index = next(
            (
                idx
                for idx, value in enumerate(values)
                if re.fullmatch(r"(?:\d{3}|\d{4})[/.-]\d{1,2}[/.-]\d{1,2}", value)
            ),
            None,
        )
        if date_index is not None and date_index >= 1 and len(values) >= date_index + 7:
            return node, values, date_index
    return None


def parse_mops_etf_nav_html(html: str) -> tuple[TaiwanEtfNavRecord, ...]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("table.hasBorder")
    if table is None:
        if "查無資料" in soup.get_text(" ", strip=True):
            return ()
        raise TaiwanEtfProviderError("MOPS ETF NAV table was not found.")

    rows = table.find_all("tr")
    records: list[TaiwanEtfNavRecord] = []
    code_cells = [
        cell
        for cell in table.find_all("td")
        if re.fullmatch(r"\d{4,6}[A-Z]?", cell.get_text(" ", strip=True))
    ]
    current_issuer: str | None = None

    for code_position, code_cell in enumerate(code_cells):
        stock_id = code_cell.get_text(" ", strip=True)
        parent = code_cell.parent
        if isinstance(parent, Tag) and parent.name == "tr":
            preceding_values: list[str] = []
            for sibling in parent.find_all("td", recursive=False):
                if sibling is code_cell:
                    break
                value = sibling.get_text(" ", strip=True)
                if value and not re.fullmatch(r"\d{4,6}[A-Z]?", value):
                    preceding_values.append(value)
            if preceding_values:
                current_issuer = _text(preceding_values[-1]) or current_issuer

        next_code_cell = (
            code_cells[code_position + 1]
            if code_position + 1 < len(code_cells)
            else None
        )
        fund_row = _mops_fund_row(
            code_cell,
            next_code_cell=next_code_cell,
        )
        if fund_row is None:
            continue
        row, data, date_index = fund_row
        row_index = rows.index(row)
        benchmark = _benchmark_from_rows(rows, row_index + 1)
        records.append(
            TaiwanEtfNavRecord(
                stock_id=stock_id,
                issuer_name=current_issuer,
                fund_name=_text(data[date_index - 1]),
                nav_date=_roc_date(data[date_index]),
                nav=_decimal(data[date_index + 1]),
                previous_nav=_decimal(data[date_index + 2]),
                nav_change=_decimal(data[date_index + 3]),
                nav_change_pct=_decimal(data[date_index + 4]),
                close_price=_decimal(data[date_index + 5]),
                premium_discount_pct=_decimal(data[date_index + 6]),
                benchmark_name=benchmark[0] if benchmark else None,
                benchmark_date=benchmark[1] if benchmark else None,
                benchmark_close=benchmark[2] if benchmark else None,
                benchmark_previous_close=benchmark[3] if benchmark else None,
                benchmark_change=benchmark[4] if benchmark else None,
                benchmark_change_pct=benchmark[5] if benchmark else None,
            )
        )

    if not records:
        text = soup.get_text(" ", strip=True)
        if "查無資料" in text or "無資料" in text:
            return ()
        raise TaiwanEtfProviderError("MOPS ETF NAV table contained no valid fund rows.")
    return tuple(records)


def _decode_html(content: bytes) -> str:
    for encoding in ("utf-8-sig", "big5"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise TaiwanEtfProviderError("MOPS ETF NAV response encoding was not recognized.")


def fetch_mops_etf_nav_daily(
    target_date: date,
    *,
    request_post: Callable[..., Any] = post,
) -> tuple[TaiwanEtfNavRecord, ...]:
    if target_date.year <= 1911:
        raise ValueError("MOPS ETF NAV target date must use the Gregorian calendar.")
    response = request_post(
        MOPS_ETF_NAV_URL,
        provider="mops",
        resource="etf_daily_nav",
        target=target_date.isoformat(),
        timeout_seconds=20,
        headers={
            **DEFAULT_HEADERS,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://mopsov.twse.com.tw/mops/web/t78sb35",
        },
        data={
            "step": "1",
            "step00": "0",
            "firstin": "1",
            "off": "1",
            "TYPEK": "all",
            "year": str(target_date.year - 1911),
            "month": f"{target_date.month:02d}",
            "day": f"{target_date.day:02d}",
        },
    )
    response.raise_for_status()
    records = parse_mops_etf_nav_html(_decode_html(response.content))
    return tuple(record for record in records if record.nav_date == target_date)


def find_etf_nav_record(
    records: Iterable[TaiwanEtfNavRecord],
    stock_id: str,
) -> TaiwanEtfNavRecord:
    for record in records:
        if record.stock_id == stock_id:
            return record
    raise TaiwanEtfProviderError(f"MOPS ETF NAV did not contain stock_id={stock_id}.")
