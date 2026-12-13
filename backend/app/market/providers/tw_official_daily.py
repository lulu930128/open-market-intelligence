"""TWSE/TPEx official daily OHLCV parsing and provider descriptors.

The module is market-owned and storage-neutral. It accepts raw response text,
normalizes provider payloads, and produces canonical observations; it never
opens a database transaction or chooses cross-provider fallback.
"""

from __future__ import annotations

import json
import hashlib
import re
from urllib.parse import urlencode
from collections import Counter
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    CanonicalModel,
    InstrumentKey,
    InstrumentType,
    Market,
    Quantity,
    QuantityUnit,
    SourceLineage,
)
from app.market_data.provider_catalog import (
    AcquisitionMode,
    DescriptorTargetKind,
    ProviderCapabilityDescriptorV2,
)
from app.market.tw_issued_shares import (
    OfficialIssuedSharesRecord,
    parse_tpex_issued_shares_payload,
)
from app.market.taiwan_rules import (
    TAIWAN_DAILY_REGULAR_LIMITATIONS,
    TAIWAN_DAILY_REGULAR_SCOPE,
    taiwan_daily_price_release_at,
    taiwan_daily_regular_research_at,
)
from app.sources.defaults import (
    TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
    TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TPEX_MARKET_HIGHLIGHT_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
    TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
)

from . import tpex, twse


TAIWAN_TZ = ZoneInfo("Asia/Taipei")
TW_DAILY_DATASET_ID = "tw.daily.ohlcv"
TW_FULL_MARKET_DAILY_DATASET_ID = "tw.daily.ohlcv.full_market"
TW_BREADTH_DATASET_ID = "tw.market_breadth.daily"
TWSE_DAILY_RESOURCE_ID = "STOCK_DAY_ALL"
TWSE_RWD_DAILY_RESOURCE_ID = "MI_INDEX_ALLBUT0999"
TPEX_DAILY_RESOURCE_ID = "tpex_mainboard_quotes"
TPEX_DAILY_CLOSE_RESOURCE_ID = "tpex_mainboard_daily_close_quotes"
TPEX_DATED_DAILY_RESOURCE_ID = "tpex_dated_daily_quotes"
TPEX_HIGHLIGHT_RESOURCE_ID = "tpex_after_trading_highlight"
TPEX_HIGHLIGHT_PARSER_VERSION = "tpex_published_breadth.v1"
TWSE_DAILY_PARSER_VERSION = "twse_stock_day_all.v2"
TWSE_RWD_DAILY_PARSER_VERSION = "twse_mi_index_allbut0999.v2"
TPEX_DAILY_PARSER_VERSION = "tpex_mainboard_quotes.v2"
TPEX_DAILY_CLOSE_PARSER_VERSION = "tpex_mainboard_daily_close_quotes.v1"
TPEX_DATED_DAILY_PARSER_VERSION = "tpex_dated_daily_quotes.v1"
# Source identity alone is insufficient: the monthly backfill shares registry
# entries with snapshots but its TPEx volume is rounded to whole lots.
FULL_SHARE_CONTRACTS = {
    TWSE_RWD_DAILY_TRADING_SOURCE_NAME: (TWSE_RWD_DAILY_PARSER_VERSION,),
    TWSE_DAILY_TRADING_SOURCE_NAME: (TWSE_DAILY_PARSER_VERSION, "twse_stock_day_v1"),
    TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME: (TPEX_DAILY_CLOSE_PARSER_VERSION,),
    TPEX_DATED_DAILY_QUOTES_SOURCE_NAME: (TPEX_DATED_DAILY_PARSER_VERSION,),
}
TPEX_MAINBOARD_SCOPE = "tpex_mainboard_reported"

def satisfies_daily_volume_request(bar: BarObservation) -> bool:
    return bar.volume is not None and (
        "OFFICIAL_FINAL_PENDING" in bar.limitations
        or (bar.derivation_kind is None and bar.lineage.raw_contract_version
            in FULL_SHARE_CONTRACTS.get(bar.lineage.source, ()))
    )

_EMPTY_VALUES = {"", "-", "--", "nan", "null", "none"}


class OfficialDailyRecord(CanonicalModel):
    venue: str = Field(pattern=r"^(TWSE|TPEX)$")
    trade_date: date
    symbol: str = Field(min_length=1, max_length=20)
    instrument_name: str | None = Field(default=None, max_length=120)
    open_price: Decimal = Field(gt=0)
    high_price: Decimal = Field(gt=0)
    low_price: Decimal = Field(gt=0)
    close_price: Decimal = Field(gt=0)
    trade_volume: int = Field(ge=0)
    trade_value: int | None = Field(default=None, ge=0)
    transaction_count: int | None = Field(default=None, ge=0)
    price_change: Decimal | None = None
    trading_scope: Literal["regular_session"] | None = None

    @model_validator(mode="after")
    def _validate_ohlc(self) -> OfficialDailyRecord:
        if self.high_price < max(
            self.open_price,
            self.low_price,
            self.close_price,
        ):
            raise ValueError("official daily high price is inconsistent")
        if self.low_price > min(
            self.open_price,
            self.high_price,
            self.close_price,
        ):
            raise ValueError("official daily low price is inconsistent")
        return self


class OfficialDailyParseIssue(CanonicalModel):
    reason_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    count: int = Field(ge=1)


class OfficialDailyRejectedRow(CanonicalModel):
    symbol: str
    trade_date: date | None = None
    reason_code: str
    activity: tuple[int, int, int] | None = None  # shares, turnover, number of trades


class OfficialDailyParseResult(CanonicalModel):
    venue: str = Field(pattern=r"^(TWSE|TPEX)$")
    input_row_count: int = Field(ge=0)
    matched_row_count: int = Field(ge=0)
    records: tuple[OfficialDailyRecord, ...] = Field(default=(), max_length=20_000)
    issues: tuple[OfficialDailyParseIssue, ...] = Field(default=(), max_length=32)
    rejected_rows: tuple[OfficialDailyRejectedRow, ...] = Field(default=(), max_length=20_000)


TWSE_OFFICIAL_DAILY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=twse.OPENAPI_PROVIDER,
    market=Market.TW,
    capability_id="daily.ohlcv",
    resource_id=TWSE_DAILY_RESOURCE_ID,
    authority=AuthorityClass.EXCHANGE,
    target_kinds=(DescriptorTargetKind.INSTRUMENT, DescriptorTargetKind.DATASET),
    dataset_ids=(TW_DAILY_DATASET_ID, TW_FULL_MARKET_DAILY_DATASET_ID),
    dataset_scope_keys=("TWSE",),
    venue_scope=("TWSE",),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1d",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=20,
    can_produce_final=True,
    max_timeout_seconds=30,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=5_000,
    max_range_days=1,
    allow_unknown_health=True,
    limitations=("OFFICIAL_COMPLETED_SESSION_ONLY",),
)

TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=twse.RWD_PROVIDER,
    market=Market.TW,
    capability_id="daily.ohlcv",
    resource_id=TWSE_RWD_DAILY_RESOURCE_ID,
    authority=AuthorityClass.EXCHANGE,
    target_kinds=(DescriptorTargetKind.INSTRUMENT, DescriptorTargetKind.DATASET),
    dataset_ids=(TW_DAILY_DATASET_ID, TW_FULL_MARKET_DAILY_DATASET_ID),
    dataset_scope_keys=("TWSE",),
    venue_scope=("TWSE",),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1d",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=5,
    can_produce_final=True,
    max_timeout_seconds=30,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=5_000,
    max_range_days=1,
    allow_unknown_health=True,
    limitations=("OFFICIAL_COMPLETED_SESSION_ONLY",),
)

TPEX_OFFICIAL_DAILY_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=tpex.PROVIDER,
    market=Market.TW,
    capability_id="daily.ohlcv",
    resource_id=TPEX_DAILY_RESOURCE_ID,
    authority=AuthorityClass.EXCHANGE,
    target_kinds=(DescriptorTargetKind.INSTRUMENT, DescriptorTargetKind.DATASET),
    dataset_ids=(TW_DAILY_DATASET_ID, TW_FULL_MARKET_DAILY_DATASET_ID),
    dataset_scope_keys=("TPEX",),
    venue_scope=("TPEX",),
    instrument_types=(InstrumentType.STOCK, InstrumentType.ETF),
    intervals=("1d",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=10,
    can_produce_final=True,
    max_timeout_seconds=30,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=5_000,
    max_range_days=1,
    allow_unknown_health=True,
    limitations=("OFFICIAL_COMPLETED_SESSION_ONLY",),
)

# Verified against the official Swagger and byte-preserved 2026-11-02 response.
# Same OHLC/share fields, broader securities scope and different daily totals:
# keep independent source/receipt identity rather than rewriting mainboard_quotes.
TPEX_DAILY_CLOSE_DESCRIPTOR = TPEX_OFFICIAL_DAILY_DESCRIPTOR.model_copy(update={
    "resource_id": TPEX_DAILY_CLOSE_RESOURCE_ID,
    "priority": 20,
})

# The dated website can publish today's OHLCV before the two OpenAPI snapshots.
# Keep a distinct receipt identity and the existing per-invocation call budget.
TPEX_DATED_DAILY_DESCRIPTOR = TPEX_OFFICIAL_DAILY_DESCRIPTOR.model_copy(update={
    "resource_id": TPEX_DATED_DAILY_RESOURCE_ID,
    # Historical reports have taken 80 seconds. Interactive requests still
    # bind this ceiling to their own (usually much shorter) route budget.
    "max_timeout_seconds": 120,
    "priority": 30,
})

TW_OFFICIAL_DAILY_DESCRIPTORS = (
    TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR,
    TWSE_OFFICIAL_DAILY_DESCRIPTOR,
    TPEX_OFFICIAL_DAILY_DESCRIPTOR,
    TPEX_DAILY_CLOSE_DESCRIPTOR,
    TPEX_DATED_DAILY_DESCRIPTOR,
)

# These venue reports publish full-share activity even for a row with no OHLC.
FULL_SHARE_ACTIVITY_DESCRIPTORS = {item.resource_id: item for item in (
    TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR, TPEX_DAILY_CLOSE_DESCRIPTOR, TPEX_DATED_DAILY_DESCRIPTOR)}

TWSE_OFFICIAL_BREADTH_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=twse.OPENAPI_PROVIDER,
    market=Market.TW,
    capability_id="market.breadth",
    resource_id=TWSE_DAILY_RESOURCE_ID,
    authority=AuthorityClass.EXCHANGE,
    target_kinds=(DescriptorTargetKind.DATASET,),
    dataset_ids=(TW_BREADTH_DATASET_ID,),
    dataset_scope_keys=("TWSE",),
    venue_scope=("TWSE",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=10,
    can_produce_final=True,
    max_timeout_seconds=30,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=1,
    allow_unknown_health=True,
    limitations=("OFFICIAL_COMPLETED_SESSION_ONLY",),
)

TPEX_OFFICIAL_BREADTH_DESCRIPTOR = ProviderCapabilityDescriptorV2(
    provider_key=tpex.PROVIDER,
    market=Market.TW,
    capability_id="market.breadth",
    resource_id=TPEX_HIGHLIGHT_RESOURCE_ID,
    authority=AuthorityClass.EXCHANGE,
    target_kinds=(DescriptorTargetKind.DATASET,),
    dataset_ids=(TW_BREADTH_DATASET_ID,),
    dataset_scope_keys=("TPEX",),
    venue_scope=("TPEX",),
    acquisition_modes=(AcquisitionMode.FETCH,),
    priority=10,
    can_produce_final=True,
    max_timeout_seconds=30,
    max_external_calls_per_attempt=1,
    max_symbols_per_call=1,
    max_range_days=1,
    allow_unknown_health=True,
    limitations=("OFFICIAL_COMPLETED_SESSION_ONLY",),
)

TW_OFFICIAL_BREADTH_DESCRIPTORS = (
    TWSE_OFFICIAL_BREADTH_DESCRIPTOR,
    TPEX_OFFICIAL_BREADTH_DESCRIPTOR,
)


def _repair_text(value: str | None) -> str:
    if value is None:
        return ""
    if value.isascii() or re.search(r"[\u4e00-\u9fff]", value):
        return value
    try:
        return value.encode("latin1").decode("utf-8-sig")
    except UnicodeError:
        return value


def _text(value: Any) -> str | None:
    if value is None:
        return None
    normalized = _repair_text(str(value)).replace("\ufeff", "").strip()
    return None if normalized.lower() in _EMPTY_VALUES else normalized


def _integer(value: Any) -> int | None:
    normalized = _text(value)
    if normalized is None:
        return None
    match = re.fullmatch(r"-?\d+", normalized.replace(",", "").strip())
    return int(match.group()) if match else None


def _decimal(value: Any) -> Decimal | None:
    normalized = _text(value)
    if normalized is None:
        return None
    match = re.search(
        r"-?\d+(?:\.\d+)?",
        normalized.replace(",", "").replace("+", "").replace(" ", ""),
    )
    if match is None:
        return None
    try:
        return Decimal(match.group())
    except InvalidOperation:
        return None


def _date(value: Any) -> date | None:
    normalized = _text(value)
    if normalized is None:
        return None
    digits = re.sub(r"\D", "", normalized)
    try:
        if len(digits) == 8:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        if len(digits) == 7:
            return date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
    except ValueError:
        return None
    return None


def _issues(counter: Counter[str]) -> tuple[OfficialDailyParseIssue, ...]:
    return tuple(
        OfficialDailyParseIssue(reason_code=code, count=count)
        for code, count in sorted(counter.items())
    )


def _record(
    *,
    venue: str,
    trade_date: date | None,
    symbol: str | None,
    instrument_name: str | None,
    open_price: Decimal | None,
    high_price: Decimal | None,
    low_price: Decimal | None,
    close_price: Decimal | None,
    trade_volume: int | None,
    trade_value: int | None,
    transaction_count: int | None,
    price_change: Decimal | None,
) -> tuple[OfficialDailyRecord | None, str | None]:
    if not symbol:
        return None, "SYMBOL_MISSING"
    if trade_date is None:
        return None, "TRADE_DATE_MISSING"
    if any(value is None for value in (open_price, high_price, low_price, close_price)):
        return None, "REQUIRED_OHLC_MISSING"
    if trade_volume is None:
        return None, "TRADE_VOLUME_MISSING"
    try:
        return (
            OfficialDailyRecord(
                venue=venue,
                trade_date=trade_date,
                symbol=symbol,
                instrument_name=instrument_name,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                trade_volume=trade_volume,
                trade_value=trade_value,
                transaction_count=transaction_count,
                price_change=price_change,
            ),
            None,
        )
    except ValueError:
        return None, "CANONICAL_OHLC_INVALID"


def parse_twse_official_daily_payload(
    raw_text: str,
    *,
    target_symbols: frozenset[str] | None = None,
) -> OfficialDailyParseResult:
    payload = json.loads(_repair_text(raw_text).lstrip("\ufeff").strip())
    if not isinstance(payload, list):
        raise ValueError("TWSE official daily payload must be a JSON list")
    issues: Counter[str] = Counter()
    rejected_rows: list[OfficialDailyRejectedRow] = []
    records: list[OfficialDailyRecord] = []
    matched = 0
    seen: set[tuple[str, date]] = set()
    for row in payload:
        if not isinstance(row, dict):
            issues["ROW_NOT_OBJECT"] += 1
            continue
        if any(primary not in row and alias not in row for primary, alias in (
                ("OpeningPrice", "open_price"), ("HighestPrice", "high_price"),
                ("LowestPrice", "low_price"), ("ClosingPrice", "close_price"),
                ("TradeVolume", "trade_volume"))):
            issues["ROW_INVALID_SHAPE"] += 1
            continue
        symbol = _text(row.get("Code") or row.get("code") or row.get("證券代號"))
        if target_symbols is not None and symbol not in target_symbols:
            continue
        matched += 1
        record, issue = _record(
            venue="TWSE",
            trade_date=_date(
                row.get("Date")
                or row.get("date")
                or row.get("TradeDate")
                or row.get("交易日期")
            ),
            symbol=symbol,
            instrument_name=_text(row.get("Name") or row.get("name") or row.get("證券名稱")),
            open_price=_decimal(row.get("OpeningPrice") or row.get("open_price")),
            high_price=_decimal(row.get("HighestPrice") or row.get("high_price")),
            low_price=_decimal(row.get("LowestPrice") or row.get("low_price")),
            close_price=_decimal(row.get("ClosingPrice") or row.get("close_price")),
            trade_volume=_integer(row.get("TradeVolume") or row.get("trade_volume")),
            trade_value=_integer(row.get("TradeValue") or row.get("trade_value")),
            transaction_count=_integer(row.get("Transaction") or row.get("transaction_count")),
            price_change=_decimal(row.get("Change") or row.get("price_change")),
        )
        if issue is not None:
            if symbol:
                rejected_rows.append(OfficialDailyRejectedRow(
                    symbol=symbol, trade_date=_date(row.get("Date") or row.get("date") or row.get("TradeDate") or row.get("交易日期")), reason_code=issue,
                ))
            issues[issue] += 1
            continue
        assert record is not None
        key = (record.symbol, record.trade_date)
        if key in seen:
            issues["DUPLICATE_SYMBOL_DATE"] += 1
            continue
        seen.add(key)
        records.append(record)
    if target_symbols is not None:
        missing_targets = target_symbols - {record.symbol for record in records}
        if missing_targets:
            issues["TARGET_SYMBOL_NOT_FOUND"] += len(missing_targets)
    return OfficialDailyParseResult(
        venue="TWSE",
        input_row_count=len(payload),
        matched_row_count=matched,
        records=tuple(records),
        issues=_issues(issues),
        rejected_rows=tuple(rejected_rows),
    )


_TWSE_RWD_DAILY_REQUIRED_FIELDS = {
    "證券代號",
    "證券名稱",
    "成交股數",
    "成交筆數",
    "成交金額",
    "開盤價",
    "最高價",
    "最低價",
    "收盤價",
    "漲跌(+/-)",
    "漲跌價差",
}


def _twse_rwd_daily_table(payload: dict[str, Any]) -> tuple[list[str], list[Any]]:
    tables = payload.get("tables")
    if not isinstance(tables, list):
        raise ValueError("TWSE RWD official daily payload has no tables")
    for table in tables:
        if not isinstance(table, dict):
            continue
        fields = table.get("fields")
        rows = table.get("data")
        if not isinstance(fields, list) or not isinstance(rows, list):
            continue
        normalized_fields = [str(value or "").strip() for value in fields]
        if _TWSE_RWD_DAILY_REQUIRED_FIELDS <= set(normalized_fields):
            return normalized_fields, rows
    raise ValueError("TWSE RWD official daily table was not found")


def _twse_rwd_signed_change(sign: Any, change: Any) -> Decimal | None:
    value = _decimal(change)
    if value is None:
        return None
    sign_text = str(sign or "")
    if re.search(r"(?:>|^)\s*-\s*(?:<|$)", sign_text):
        return -abs(value)
    if re.search(r"(?:>|^)\s*\+\s*(?:<|$)", sign_text):
        return abs(value)
    return value


def parse_twse_rwd_official_daily_payload(
    raw_text: str,
    *,
    target_symbols: frozenset[str] | None = None,
) -> OfficialDailyParseResult:
    payload = json.loads(_repair_text(raw_text).lstrip("\ufeff").strip())
    if not isinstance(payload, dict):
        raise ValueError("TWSE RWD official daily payload must be a JSON object")
    if str(payload.get("stat") or "").strip().upper() != "OK":
        raise ValueError("TWSE RWD official daily payload status is not OK")
    payload_date = _date(payload.get("date"))
    fields, rows = _twse_rwd_daily_table(payload)
    # Scope belongs to this exact OHLCV table, not another table's market totals.
    regular_only = any(
        isinstance(table, dict)
        and table.get("fields") == fields
        and "本統計資訊僅含一般交易，不含零股、盤後定價、鉅額、拍賣、標購。"
        in (table.get("notes") or [])
        for table in payload.get("tables", [])
    )
    field_index = {name: index for index, name in enumerate(fields)}
    last_ohlcv_column = max(field_index[name] for name in ("開盤價", "最高價", "最低價", "收盤價", "成交股數"))
    issues: Counter[str] = Counter()
    rejected_rows: list[OfficialDailyRejectedRow] = []
    records: list[OfficialDailyRecord] = []
    matched = 0
    seen: set[tuple[str, date]] = set()

    def value(row: list[Any], field: str) -> Any:
        index = field_index[field]
        return row[index] if index < len(row) else None

    for row in rows:
        if not isinstance(row, list) or len(row) <= last_ohlcv_column:
            issues["ROW_INVALID_SHAPE"] += 1
            continue
        symbol = _text(value(row, "證券代號"))
        if target_symbols is not None and symbol not in target_symbols:
            continue
        matched += 1
        record, issue = _record(
            venue="TWSE",
            trade_date=payload_date,
            symbol=symbol,
            instrument_name=_text(value(row, "證券名稱")),
            open_price=_decimal(value(row, "開盤價")),
            high_price=_decimal(value(row, "最高價")),
            low_price=_decimal(value(row, "最低價")),
            close_price=_decimal(value(row, "收盤價")),
            trade_volume=_integer(value(row, "成交股數")),
            trade_value=_integer(value(row, "成交金額")),
            transaction_count=_integer(value(row, "成交筆數")),
            price_change=_twse_rwd_signed_change(
                value(row, "漲跌(+/-)"),
                value(row, "漲跌價差"),
            ),
        )
        if issue is not None:
            if symbol:
                prices = [value(row, key) for key in ("開盤價", "最高價", "最低價", "收盤價")]
                counts = tuple(_integer(value(row, key)) for key in ("成交股數", "成交金額", "成交筆數"))
                activity = counts if (issue == "REQUIRED_OHLC_MISSING"
                    and all(str(price).strip() in {"-", "--", "---", "----"} for price in prices)
                    and all(count is not None and count >= 0 for count in counts)) else None
                rejected_rows.append(OfficialDailyRejectedRow(
                    symbol=symbol, trade_date=payload_date, reason_code=issue, activity=activity,
                ))
            issues[issue] += 1
            continue
        assert record is not None
        key = (record.symbol, record.trade_date)
        if key in seen:
            issues["DUPLICATE_SYMBOL_DATE"] += 1
            continue
        seen.add(key)
        records.append(record.model_copy(update={"trading_scope": "regular_session"}) if regular_only else record)
    if target_symbols is not None:
        missing_targets = target_symbols - {record.symbol for record in records}
        if missing_targets:
            issues["TARGET_SYMBOL_NOT_FOUND"] += len(missing_targets)
    return OfficialDailyParseResult(
        venue="TWSE",
        input_row_count=len(rows),
        matched_row_count=matched,
        records=tuple(records),
        issues=_issues(issues),
        rejected_rows=tuple(rejected_rows),
    )


def _first_tpex_table(payload: dict[str, Any]) -> list[Any]:
    tables = payload.get("tables") or payload.get("Tables") or []
    if isinstance(tables, list):
        for table in tables:
            if isinstance(table, dict) and isinstance(table.get("data"), list):
                return table["data"]
    data = payload.get("data")
    if isinstance(data, list):
        return data
    raise ValueError("TPEx official daily payload has no data table")


def parse_tpex_dated_daily_payload(
    raw_text: str, *, target_symbols: frozenset[str] | None = None, expected_date: date | None = None,
) -> OfficialDailyParseResult:
    """Qualify the dated website's table before the existing OHLCV conversion."""
    payload = json.loads(_repair_text(raw_text).lstrip("\ufeff").strip())
    if not isinstance(payload, dict) or str(payload.get("stat", "")).lower() != "ok":
        raise ValueError("TPEx dated daily payload status is not OK")
    tables = payload.get("tables", [])
    expected_fields = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數"]
    table = tables[0] if isinstance(tables, list) and tables and isinstance(tables[0], dict) else {}
    fields = table.get("fields")
    payload_date = _date(payload.get("date"))
    if (not isinstance(fields, list) or fields[:11] != expected_fields or payload_date is None
            or _date(table.get("date")) != payload_date or not isinstance(table.get("data"), list)):
        raise ValueError("TPEx dated daily schema/date mismatch")
    if expected_date is not None and payload_date != expected_date:
        raise ValueError("TPEx dated daily report did not match requested session")
    return _parse_tpex_daily_rows(table["data"], payload_date, target_symbols)


def parse_tpex_official_daily_payload(
    raw_text: str,
    *,
    target_symbols: frozenset[str] | None = None,
) -> OfficialDailyParseResult:
    payload = json.loads(_repair_text(raw_text).lstrip("\ufeff").strip())
    if not isinstance(payload, (dict, list)):
        raise ValueError("TPEx official daily payload must be a JSON object or list")
    rows = payload if isinstance(payload, list) else _first_tpex_table(payload)
    payload_date = None if isinstance(payload, list) else _date(payload.get("date"))
    return _parse_tpex_daily_rows(rows, payload_date, target_symbols)


def _parse_tpex_daily_rows(rows, payload_date, target_symbols) -> OfficialDailyParseResult:
    issues: Counter[str] = Counter()
    rejected_rows: list[OfficialDailyRejectedRow] = []
    records: list[OfficialDailyRecord] = []
    matched = 0
    seen: set[tuple[str, date]] = set()
    for row in rows:
        if isinstance(row, dict):
            if not {"Open", "High", "Low", "Close", "TradingShares"}.issubset(row):
                issues["ROW_INVALID_SHAPE"] += 1
                continue
            symbol = _text(row.get("SecuritiesCompanyCode"))
            if target_symbols is not None and symbol not in target_symbols:
                continue
            values = {
                "trade_date": _date(row.get("Date")) or payload_date,
                "instrument_name": _text(row.get("CompanyName")),
                "open_price": _decimal(row.get("Open")),
                "high_price": _decimal(row.get("High")),
                "low_price": _decimal(row.get("Low")),
                "close_price": _decimal(row.get("Close")),
                "trade_volume": _integer(row.get("TradingShares")),
                "trade_value": _integer(row.get("TransactionAmount")),
                "transaction_count": _integer(row.get("TransactionNumber")),
                "price_change": _decimal(row.get("Change")),
            }
        elif isinstance(row, list):
            if len(row) < 9:
                issues["ROW_INVALID_SHAPE"] += 1
                continue
            def value(index: int) -> Any:
                return row[index] if index < len(row) else None

            symbol = _text(value(0))
            if target_symbols is not None and symbol not in target_symbols:
                continue
            values = {
                "trade_date": payload_date,
                "instrument_name": _text(value(1)),
                "close_price": _decimal(value(2)),
                "open_price": _decimal(value(4)),
                "high_price": _decimal(value(5)),
                "low_price": _decimal(value(6)),
                "trade_volume": _integer(value(8)),
                "trade_value": _integer(value(9)),
                "transaction_count": _integer(value(10)),
                "price_change": _decimal(value(3)),
            }
        else:
            issues["ROW_INVALID_SHAPE"] += 1
            continue
        matched += 1
        record, issue = _record(venue="TPEX", symbol=symbol, **values)
        if issue is not None:
            if symbol:
                raw_prices = ([row.get(k) for k in ("Open", "High", "Low", "Close")]
                              if isinstance(row, dict) else [row[i] for i in (4, 5, 6, 2)])
                counts = tuple(values[k] for k in ("trade_volume", "trade_value", "transaction_count"))
                activity = counts if (issue == "REQUIRED_OHLC_MISSING"
                    and all(str(value).strip() in {"-", "--", "---", "----"} for value in raw_prices)
                    and all(value is not None and value >= 0 for value in counts)) else None
                rejected_rows.append(OfficialDailyRejectedRow(
                    symbol=symbol, trade_date=values["trade_date"], reason_code=issue, activity=activity,
                ))
            issues[issue] += 1
            continue
        assert record is not None
        key = (record.symbol, record.trade_date)
        if key in seen:
            issues["DUPLICATE_SYMBOL_DATE"] += 1
            continue
        seen.add(key)
        records.append(record)
    if target_symbols is not None:
        missing_targets = target_symbols - {record.symbol for record in records}
        if missing_targets:
            issues["TARGET_SYMBOL_NOT_FOUND"] += len(missing_targets)
    return OfficialDailyParseResult(
        venue="TPEX",
        input_row_count=len(rows),
        matched_row_count=matched,
        records=tuple(records),
        issues=_issues(issues),
        rejected_rows=tuple(rejected_rows),
    )


TPEX_REGULAR_ACTIVITY_SOURCE = "TPEX regular session close (excluding fixed-price)"
TPEX_REGULAR_ACTIVITY_PARSER = "tpex_otc_regular_activity.v1"


def tpex_regular_activity_url(day: date) -> str:
    return "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?" + urlencode({
        "date": day.strftime("%Y/%m/%d"), "response": "json", "type": "EW",
    })


def parse_tpex_regular_activity(raw: str, day: date, *, symbol: str | None = None):
    """Independent regular-lot corroboration, never consolidated EOD volume."""
    body = json.loads(raw)
    if (not isinstance(body, dict) or body.get("date") != day.strftime("%Y%m%d")
            or body.get("stat") != "ok" or not isinstance(body.get("tables"), list)
            or len(body["tables"]) != 1):
        raise ValueError("TPEX_REGULAR_DATE_OR_SCOPE_MISMATCH")
    table = body["tables"][0]
    if not isinstance(table, dict) or not isinstance(table.get("fields"), list):
        raise ValueError("TPEX_REGULAR_SCHEMA_MISMATCH")
    fields = [str(value).strip() for value in table["fields"]]
    rows = table.get("data")
    if (table.get("date") != f"{day.year - 1911}/{day:%m/%d}"
            or table.get("title") != "上櫃股票每日收盤行情(不含定價)"
            or table.get("category") != "所有證券(不含權證、牛熊證)"
            or fields[:10] != ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低",
                               "成交股數", "成交金額(元)", "成交筆數"]
            or not isinstance(rows, list) or not rows or table.get("totalCount") != len(rows)):
        raise ValueError("TPEX_REGULAR_SCHEMA_MISMATCH")
    seen = set()
    activity = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != len(fields) or not isinstance(row[0], str):
            raise ValueError("TPEX_REGULAR_ROW_MISMATCH")
        code = row[0].strip()
        if not code or code in seen:
            raise ValueError("TPEX_REGULAR_DUPLICATE_OR_EMPTY_CODE")
        seen.add(code)
        if (symbol is not None and code != symbol) or not re.fullmatch(r"[1-9][0-9]{3}", code):
            continue
        # Exclude unpriced rows and non-standard trading units. A missing or
        # malformed row is never evidence for an empty session.
        values = [str(row[i]).strip() for i in (4, 5, 6, 2, 7)]
        if not all(re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", v)
                   for v in values):
            continue
        opening, high, low, closing, shares = (Decimal(v.replace(",", "")) for v in values)
        if (0 < low <= min(opening, closing) <= max(opening, closing) <= high
                and shares > 0 and shares % 1000 == 0):
            activity[code] = opening, high, low, closing, shares
    return activity


ODD_LOT_REPORTS = {
    ("TWSE", "intraday"): "https://www.twse.com.tw/rwd/zh/afterTrading/TWTC7U",
    ("TWSE", "after"): "https://www.twse.com.tw/rwd/zh/afterTrading/TWT53U",
    ("TPEX", "intraday"): "https://www.tpex.org.tw/www/zh-tw/afterTrading/oddQuote",
    ("TPEX", "after"): "https://www.tpex.org.tw/www/zh-tw/afterTrading/odd",
}


def odd_lot_source(venue, lane):
    return f"{venue} official {lane} odd-lot activity"


def odd_lot_url(venue, lane, day):
    params = {"date": day.strftime("%Y%m%d" if venue == "TWSE" else "%Y/%m/%d"), "response": "json"}
    if venue == "TWSE":
        params["selectType"] = "ALL"
    elif lane == "after":
        params["type"] = "Daily"
    return ODD_LOT_REPORTS[venue, lane] + "?" + urlencode(params)


def parse_odd_lot_activity(raw, venue, lane, day):
    body = json.loads(raw)
    if str(body.get("stat")).lower() != "ok" or body.get("date") != day.strftime("%Y%m%d"):
        raise ValueError("ODD_LOT_DATE_UNCONFIRMED")
    if venue == "TWSE":
        table, total = body, body.get("total")
        if table.get("type") != "ALL":
            raise ValueError("ODD_LOT_SCOPE_MISMATCH")
    else:
        tables = body.get("tables") or []
        if len(tables) != 1:
            raise ValueError("ODD_LOT_TABLE_UNCONFIRMED")
        table, total = tables[0], tables[0].get("totalCount")
    rows = table.get("data")
    title = "盤中零股" if lane == "intraday" else "盤後零股"
    if title not in table.get("title", "") or not rows or len(rows) != total:
        raise ValueError("ODD_LOT_SCOPE_MISMATCH")
    fields = [name.strip() for name in table["fields"]]
    code, volume, amount, count = [fields.index(key) for key in (
        "證券代號" if venue == "TWSE" else "代號", "成交股數",
        "成交金額(元)" if (venue, lane) == ("TPEX", "intraday") else "成交金額", "成交筆數")]
    activity = {}
    for offset, row in enumerate(rows):
        symbol = str(row[code]).strip()
        if not symbol and venue == "TWSE" and offset == len(rows) - 1 and row[fields.index("證券名稱")].strip() == "合計":
            continue
        if not symbol or symbol in activity:
            raise ValueError("ODD_LOT_DUPLICATE_OR_MISSING_SYMBOL")
        counts = tuple(_integer(row[i]) for i in (volume, amount, count))
        if all(x is not None and x >= 0 for x in counts):
            activity[symbol] = counts
        else:
            activity[symbol] = None
    return activity


def fetch_odd_lot_receipt(venue, lane, day, timeout_seconds):
    return _fetch_activity_receipt(
        venue, day, timeout_seconds, url=odd_lot_url(venue, lane, day),
        resource="odd_lot_" + lane, source=odd_lot_source(venue, lane),
        parser="tw_odd_lot_activity.v1", validate=lambda raw: parse_odd_lot_activity(raw, venue, lane, day),
        reason="ODD_LOT_REPORT_UNQUALIFIED",
    )


def fetch_tpex_regular_receipt(day: date, timeout_seconds: int):
    def validate(raw):
        if not parse_tpex_regular_activity(raw, day):
            raise ValueError("TPEX_REGULAR_ACTIVITY_EMPTY")

    return _fetch_activity_receipt(
        "TPEX", day, timeout_seconds, url=tpex_regular_activity_url(day),
        resource="tpex_regular_activity", source=TPEX_REGULAR_ACTIVITY_SOURCE,
        parser=TPEX_REGULAR_ACTIVITY_PARSER, validate=validate, reason="TPEX_REGULAR_REPORT_UNQUALIFIED",
    )


def _fetch_activity_receipt(venue, day, timeout_seconds, *, url, resource, source, parser, validate, reason):
    from app.market.providers._http import get
    from app.market_data.integration_contracts import RawFetchReceiptV1
    response = get(url, provider=venue.lower(), resource=resource, target=day.isoformat(),
                   timeout_seconds=timeout_seconds, allow_redirects=False)
    response.raise_for_status()
    raw = response.content.decode("utf-8-sig")
    try:
        validate(raw)
    except (ValueError, KeyError, IndexError, TypeError, InvalidOperation) as exc:
        error = f"{reason}:{type(exc).__name__}"
    else:
        error = None
    return RawFetchReceiptV1(provider=venue.lower(), source=source,
        resource_id=resource, fetched_at=datetime.now(timezone.utc), method="GET", url=url,
        status_code=response.status_code, raw_text=raw, content_hash=hashlib.sha256(raw.encode()).hexdigest(),
        parser_version=parser, content_type="application/json", error_message=error)


def official_daily_record_to_bar(
    record: OfficialDailyRecord,
    *,
    instrument: InstrumentKey,
    provider: str,
    source: str,
    parser_version: str,
    fetched_at: datetime,
    content_hash: str,
    trading_units=None,
) -> BarObservation:
    from app.market.providers.tw_etf import daily_turnover_currency
    currency = daily_turnover_currency(instrument.instrument_type, instrument.symbol, trading_units,
                                       instrument_name=record.instrument_name)
    if instrument.market is not Market.TW:
        raise ValueError("official Taiwan daily bars require market=TW")
    if instrument.symbol != record.symbol or instrument.venue != record.venue:
        raise ValueError("official daily record does not match requested instrument")
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("official daily fetched_at must be timezone-aware")
    start_at = datetime.combine(record.trade_date, time(9), tzinfo=TAIWAN_TZ)
    end_at = datetime.combine(record.trade_date, time(13, 30), tzinfo=TAIWAN_TZ)
    early = fetched_at < taiwan_daily_price_release_at(record.trade_date)
    regular_research = (
        early and source == TWSE_RWD_DAILY_TRADING_SOURCE_NAME
        and provider == twse.RWD_PROVIDER and record.trading_scope == "regular_session"
        and fetched_at >= taiwan_daily_regular_research_at(record.trade_date)
        and record.trade_volume > 0 and record.trade_value is not None
        and record.transaction_count is not None and record.transaction_count > 0
    )
    return BarObservation(
        instrument=instrument,
        lineage=SourceLineage(
            provider=provider,
            source=source,
            authority=AuthorityClass.EXCHANGE,
            raw_contract_version=parser_version,
            event_at=end_at,
            fetched_at=fetched_at.astimezone(timezone.utc),
            cache_hit=False,
            content_hash=content_hash,
            observation_id=(
                f"acquired:{content_hash[:16]}:{record.venue}:"
                f"{record.symbol}:{record.trade_date.isoformat()}"
            ),
        ),
        interval="1d",
        start_at=start_at,
        end_at=end_at,
        open_price=record.open_price,
        high_price=record.high_price,
        low_price=record.low_price,
        close_price=record.close_price,
        volume=Quantity(value=Decimal(record.trade_volume), unit=QuantityUnit.SHARE),
        instrument_name=record.instrument_name,
        turnover_value=(Decimal(record.trade_value) if record.trade_value is not None and currency else None),
        turnover_currency=(currency if record.trade_value is not None else None),
        trade_count=record.transaction_count,
        price_change=record.price_change,
        # FINAL describes the completed regular bucket; release qualification
        # below remains research-only until a new post-release acquisition.
        finalization=(BarFinalization.FINAL if regular_research or
                      (not early and record.trading_scope != "regular_session") else BarFinalization.PROVISIONAL),
        derivation_kind=(TPEX_MAINBOARD_SCOPE if source == TPEX_DAILY_QUOTES_SOURCE_NAME
                         else TAIWAN_DAILY_REGULAR_SCOPE if record.trading_scope == "regular_session" else None),
        limitations=(TAIWAN_DAILY_REGULAR_LIMITATIONS if regular_research else (
            TAIWAN_DAILY_REGULAR_LIMITATIONS[1:] if record.trading_scope == "regular_session" else ()
        )) + (("ETF_TRADING_CURRENCY_UNCONFIRMED",) if record.trade_value is not None and not currency else ()),
    )


def source_name_for_resource(resource_id: str) -> str:
    if resource_id == TPEX_DATED_DAILY_RESOURCE_ID:
        return TPEX_DATED_DAILY_QUOTES_SOURCE_NAME
    if resource_id == TPEX_DAILY_CLOSE_RESOURCE_ID:
        return TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME
    if resource_id == TPEX_HIGHLIGHT_RESOURCE_ID:
        return TPEX_MARKET_HIGHLIGHT_SOURCE_NAME
    if resource_id == TWSE_DAILY_RESOURCE_ID:
        return TWSE_DAILY_TRADING_SOURCE_NAME
    if resource_id == TWSE_RWD_DAILY_RESOURCE_ID:
        return TWSE_RWD_DAILY_TRADING_SOURCE_NAME
    if resource_id == TPEX_DAILY_RESOURCE_ID:
        return TPEX_DAILY_QUOTES_SOURCE_NAME
    raise ValueError(f"unsupported Taiwan official daily resource: {resource_id}")


def parser_version_for_resource(resource_id: str) -> str:
    if resource_id == TPEX_DATED_DAILY_RESOURCE_ID:
        return TPEX_DATED_DAILY_PARSER_VERSION
    if resource_id == TPEX_DAILY_CLOSE_RESOURCE_ID:
        return TPEX_DAILY_CLOSE_PARSER_VERSION
    if resource_id == TPEX_HIGHLIGHT_RESOURCE_ID:
        return TPEX_HIGHLIGHT_PARSER_VERSION
    if resource_id == TWSE_DAILY_RESOURCE_ID:
        return TWSE_DAILY_PARSER_VERSION
    if resource_id == TWSE_RWD_DAILY_RESOURCE_ID:
        return TWSE_RWD_DAILY_PARSER_VERSION
    if resource_id == TPEX_DAILY_RESOURCE_ID:
        return TPEX_DAILY_PARSER_VERSION
    raise ValueError(f"unsupported Taiwan official daily resource: {resource_id}")


def endpoint_for_resource(resource_id: str) -> str:
    if resource_id == TPEX_DATED_DAILY_RESOURCE_ID:
        return tpex.DATED_DAILY_QUOTES_URL
    if resource_id == TPEX_DAILY_CLOSE_RESOURCE_ID:
        return tpex.DAILY_CLOSE_QUOTES_URL
    if resource_id == TPEX_HIGHLIGHT_RESOURCE_ID:
        return tpex.MARKET_HIGHLIGHT_URL
    if resource_id == TWSE_DAILY_RESOURCE_ID:
        return twse.DAILY_QUOTES_URL
    if resource_id == TWSE_RWD_DAILY_RESOURCE_ID:
        return twse.RWD_MI_INDEX_URL
    if resource_id == TPEX_DAILY_RESOURCE_ID:
        return tpex.DAILY_QUOTES_URL
    raise ValueError(f"unsupported Taiwan official daily resource: {resource_id}")


__all__ = [
    "OfficialDailyParseIssue",
    "OfficialDailyParseResult",
    "OfficialDailyRejectedRow",
    "OfficialDailyRecord",
    "OfficialIssuedSharesRecord",
    "TPEX_DAILY_PARSER_VERSION",
    "TPEX_DATED_DAILY_RESOURCE_ID",
    "TPEX_DATED_DAILY_PARSER_VERSION",
    "TPEX_DATED_DAILY_DESCRIPTOR",
    "TPEX_DAILY_CLOSE_RESOURCE_ID",
    "TPEX_DAILY_CLOSE_PARSER_VERSION",
    "TPEX_DAILY_CLOSE_DESCRIPTOR",
    "TPEX_DAILY_RESOURCE_ID",
    "TPEX_OFFICIAL_DAILY_DESCRIPTOR",
    "TPEX_OFFICIAL_BREADTH_DESCRIPTOR",
    "TW_BREADTH_DATASET_ID",
    "TW_FULL_MARKET_DAILY_DATASET_ID",
    "TWSE_DAILY_PARSER_VERSION",
    "TWSE_DAILY_RESOURCE_ID",
    "TWSE_OFFICIAL_DAILY_DESCRIPTOR",
    "TWSE_OFFICIAL_BREADTH_DESCRIPTOR",
    "TWSE_RWD_DAILY_PARSER_VERSION",
    "TWSE_RWD_DAILY_RESOURCE_ID",
    "TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR",
    "TW_OFFICIAL_BREADTH_DESCRIPTORS",
    "TW_DAILY_DATASET_ID",
    "TW_OFFICIAL_DAILY_DESCRIPTORS",
    "endpoint_for_resource",
    "official_daily_record_to_bar",
    "parse_tpex_official_daily_payload",
    "parse_tpex_dated_daily_payload",
    "parse_tpex_issued_shares_payload",
    "parse_twse_rwd_official_daily_payload",
    "parse_twse_official_daily_payload",
    "parser_version_for_resource",
    "source_name_for_resource",
]
