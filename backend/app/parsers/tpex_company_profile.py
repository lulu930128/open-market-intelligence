from datetime import date, timedelta, timezone
import json
import re

from app.db.models import RawFetchResult
from app.parsers.twse_common import load_json_payload, normalize_text, payload_trade_date
from app.sources.defaults import TPEX_LISTING_URL
from app.utils.hash import sha256_text

PARSER_VERSION = "tpex_company_profile.v1"
LISTING_VERSION = "tpex_company_listing.v1"


def parse_listing_dates(raw: RawFetchResult) -> dict[tuple[str, str], date]:
    """MOPS dates use ROC for the report and Gregorian for the first trading day."""
    if (raw.url != TPEX_LISTING_URL or raw.status_code != 200 or not raw.raw_text
            or not raw.fetched_at or sha256_text(raw.raw_text) != raw.content_hash):
        raise ValueError("TPEX_LISTING_RECEIPT_INVALID")
    data = json.loads(raw.raw_text)
    if not isinstance(data, list) or not data:
        raise ValueError("TPEX_LISTING_REPORT_MISSING")
    fetched = raw.fetched_at
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    received_day = fetched.astimezone(timezone(timedelta(hours=8))).date()
    rows, seen = {}, set()
    for row in data:
        if not isinstance(row, dict):
            raise ValueError("TPEX_LISTING_ROW_INVALID")
        code = str(row.get("SecuritiesCompanyCode") or "").strip()
        name = str(row.get("CompanyAbbreviation") or "").strip()
        report, listed = row.get("Date"), row.get("DateOfListing")
        if (not _is_stock_like_id(code) or not name or code in seen
                or not re.fullmatch(r"[0-9]{7}", str(report)) or report != data[0]["Date"]
                or not re.fullmatch(r"[0-9]{8}", str(listed))):
            raise ValueError("TPEX_LISTING_ROW_INVALID")
        day = date.fromisoformat(str(listed))
        published = date(int(str(report)[:3]) + 1911, int(str(report)[3:5]), int(str(report)[5:]))
        if not day <= published <= received_day:
            raise ValueError("TPEX_LISTING_DATE_INVALID")
        seen.add(code)
        rows[code, name] = day
    return rows


def _extract_first_table(payload: dict) -> dict:
    tables = payload.get("tables") or payload.get("Tables") or []

    if isinstance(tables, list):
        for table in tables:
            if not isinstance(table, dict):
                continue

            if isinstance(table.get("data"), list):
                return table

    if isinstance(payload.get("data"), list):
        return payload

    raise ValueError("TPEx company profile payload does not contain a data table.")


def _row_value(row: list, index: int):
    if index >= len(row):
        return None

    return row[index]


def _is_stock_like_id(stock_id: str | None) -> bool:
    return bool(stock_id and re.match(r"^[0-9A-Za-z]+$", stock_id))


def parse_tpex_company_profile_raw(raw_result: RawFetchResult) -> tuple[list[dict], int]:
    payload = load_json_payload(raw_result.raw_text, "TPEx company profile")
    table = _extract_first_table(payload)
    data = table.get("data") or table.get("Data") or []

    if not isinstance(data, list):
        raise ValueError("TPEx company profile data field should be a list.")

    report_date = payload_trade_date(payload, raw_result)
    parsed_rows: list[dict] = []
    skipped_count = 0

    for row in data:
        if not isinstance(row, list):
            skipped_count += 1
            continue

        stock_id = normalize_text(_row_value(row, 0))

        if not _is_stock_like_id(stock_id):
            skipped_count += 1
            continue

        company_name = normalize_text(_row_value(row, 1))

        parsed_rows.append(
            {
                "source_id": raw_result.source_id,
                "raw_result_id": raw_result.id,
                "report_date": report_date,
                "stock_id": stock_id.strip(),
                "company_name": company_name,
                "short_name": company_name,
                "market": "TPEX",
                "industry": normalize_text(_row_value(row, 3)),
                "listed_date": None,
                "established_date": None,
                "paid_in_capital": None,
                "issued_shares": None,
                "private_placement_shares": None,
                "preferred_shares": None,
                "chairman": None,
                "general_manager": None,
                "spokesman": None,
                "spokesman_title": None,
                "phone": None,
                "address": None,
                "website": None,
                "email": None,
            }
        )

    return parsed_rows, skipped_count
