from __future__ import annotations

from datetime import date
from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import urlencode

from ._http import DEFAULT_HEADERS, ResponseGetter, get, get_json, json_from_response


OPENAPI_PROVIDER = "twse_openapi"
RWD_PROVIDER = "twse_rwd"
INDEX_5S_PROVIDER = "twse_index_5s"
INDEX_DAILY_OHLC_PROVIDER = "twse_index_daily_ohlc"

HOLIDAY_SCHEDULE_URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
HISTORICAL_HOLIDAY_SCHEDULE_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
CALENDAR_NEWS_URL = "https://www.twse.com.tw/rwd/zh/news/newsList"
CALENDAR_YEAR_CONTRACT = "tw.calendar.year.v1"

# Decoders for reviewed stock-exchange tables absent from RWD (which starts in
# 2021). TWSA publications explicitly retain their republication identity.
# The complete original artifacts were reviewed, including settlement
# only dates in the last-trading-day description. Never decode changed bytes
# using these transcriptions. These are provider input, not another cache.
HOLIDAY_SCHEDULE_ARCHIVES = {
    2012: {
        "url": "https://www.twsa.org.tw/B01/doc/%E8%AD%89%E5%88%B8%E5%85%AC%E6%9C%83%E7%AC%AC34%E6%9C%9F%E6%9C%88%E8%A8%8A.pdf",
        "sha256": "06bfd5919e99073264b86e7a0f80e8959a996505949a1668be1b633bb1b4ab49",
        "publication": "TWSE 101 annual table, TWSA republication issue 34 page 2",
        "provider": "twsa_publication",
        "closed": "01-01 01-19 01-20 01-22 01-23 01-24 01-25 01-26 01-27 02-27 02-28 04-04 05-01 06-23 09-30 10-10 12-31",
        "settlement_only": "01-19 01-20", "special_open": "02-04 03-03 12-22",
    },
    2015: {
        "url": "https://www.twsa.org.tw/B01/doc/%E8%AD%89%E5%88%B8%E5%85%AC%E6%9C%83%E7%AC%AC69%E6%9C%9F%E6%9C%88%E8%A8%8A.pdf",
        "sha256": "fd577c574701f45a11b520ae32a91fce7538b5ddb35c4acd53851141dc46a71f",
        "publication": "TWSE 104 annual table, TWSA republication issue 69 page 2",
        "provider": "twsa_publication",
        "closed": "01-01 01-02 02-16 02-17 02-18 02-19 02-20 02-21 02-22 02-23 02-27 02-28 04-03 04-04 04-05 04-06 05-01 06-19 06-20 09-27 09-28 10-09 10-10",
        "settlement_only": "02-16 02-17", "special_open": "",
    },
    2016: {
        "url": "https://www.twsa.org.tw/B01/doc/%E8%AD%89%E5%88%B8%E5%85%AC%E6%9C%83%E7%AC%AC82%E6%9C%9F%E6%9C%88%E8%A8%8A.pdf",
        "sha256": "b1400785215f207a3964eb505ba6de689b44eb70a53601dcb4eef94d6842077e",
        "publication": "TWSE next-year annual table, TWSA 2015-12 issue 82 page 4",
        "provider": "twsa_publication",
        "closed": "01-01 02-04 02-05 02-07 02-08 02-09 02-10 02-11 02-12 02-28 02-29 04-04 04-05 05-01 05-02 06-09 06-10 09-15 09-16 10-10",
        "settlement_only": "02-04 02-05", "special_open": "01-30 06-04 09-10",
    },
    2017: {
        # TWSE records an index for each of the 246 actual sessions. Those
        # dates exactly exhaust every month's published trading-day total.
        "url": "https://www.twse.com.tw/downloads/zh/about/company/factbook/2018/2.03.html",
        "sha256": "e687fbb9b129854893fd8de11e2e74c374ca9e55dd640ccc11977410cd14e11e",
        "trading_day_counts_url": "https://www.twse.com.tw/downloads/zh/about/company/factbook/2018/3.01.html",
        "trading_day_counts_sha256": "340e4e109f8b3db3aba3f4462673093c858487d46aa68e454199752b0f9c982b",
        "publication": "TWSE Fact Book 2018, Daily TAIEX in 2017 and official monthly number of trading days",
        "closed": "01-01 01-02 01-25 01-26 01-27 01-28 01-29 01-30 01-31 02-01 02-27 02-28 04-03 04-04 05-01 05-29 05-30 10-04 10-09 10-10",
        "settlement_only": "", "special_open": "02-18 06-03 09-30",
    },
    2018: {
        "url": "https://www.twse.com.tw/staticFiles/product/publication/0001002657.pdf",
        "sha256": "84b0e3129e3099d8717b2231f1e9d18f6dfe327dadc3f20e5787ee0690dbb686",
        "publication": "TWSE 107 annual table, TWSE publication 106-12 page 1",
        "closed": "01-01 02-13 02-14 02-15 02-16 02-17 02-18 02-19 02-20 02-28 04-04 04-05 04-06 05-01 06-18 09-24 10-10 12-31",
        "settlement_only": "02-13 02-14", "special_open": "03-31 12-22",
    },
    2019: {
        "url": "https://eshop.twse.com.tw/uploadFile/upload/00000000672ee29f01673a7b43590024.JPG",
        "sha256": "84822714fc34448943cc58caba3c26d576d8351cc8933e00c7abfb605638c04a",
        "closed": "01-01 01-31 02-01 02-04 02-05 02-06 02-07 02-08 02-28 03-01 04-04 04-05 05-01 06-07 09-13 10-10 10-11",
        "settlement_only": "01-31 02-01",
    },
    2020: {
        "url": "https://www.twse.com.tw/staticFiles/announcement/announcement/1080020507-1.doc",
        "sha256": "8432144b4b0024f2864b93b67770453e0a2120b450f663c2b200b4c6aa3bebc1",
        "closed": "01-01 01-21 01-22 01-23 01-24 01-25 01-26 01-27 01-28 01-29 02-28 04-02 04-03 04-04 05-01 06-25 06-26 10-01 10-02 10-09 10-10",
        "settlement_only": "01-21 01-22",
    },
}
INDEX_LIST_URL = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
DAILY_QUOTES_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
RWD_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
INDEX_5S_URL = "https://www.twse.com.tw/exchangeReport/MI_5MINS_INDEX"
INDEX_DAILY_OHLC_URL = "https://www.twse.com.tw/indicesReport/MI_5MINS_HIST"
MARKET_DAILY_URL = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
MARKET_DAILY_HISTORY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
COMPANY_BASIC_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"


def _parse_twse_date(value: Any) -> date | None:
    text = str(value or "").strip()
    try:
        if len(text) == 7 and text.isdigit():
            return date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:7]))
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None
    return None


def parse_twse_holiday_schedule(payload: Any) -> dict[date, str]:
    if not isinstance(payload, list):
        raise ValueError("TWSE holiday schedule returned a non-list JSON payload.")

    holidays: dict[date, str] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        holiday_date = _parse_twse_date(row.get("Date"))
        if holiday_date is None:
            continue
        name = str(row.get("Name") or "").strip()
        description = str(row.get("Description") or "").strip()
        combined = f"{name} {description}"
        if "開始交易" in combined or "最後交易" in combined:
            continue
        if not name:
            name = "市場休市"
        holidays[holiday_date] = name

    if len(holidays) < 8:
        raise ValueError(
            f"TWSE holiday schedule returned too few usable rows: {len(holidays)}."
        )
    return holidays


def fetch_twse_holiday_schedule(
    *,
    timeout_seconds: int = 20,
    request: ResponseGetter | None = None,
) -> tuple[dict[date, str], str]:
    payload = fetch_json(
        HOLIDAY_SCHEDULE_URL,
        timeout_seconds=timeout_seconds,
        request=request,
    )
    return parse_twse_holiday_schedule(payload), HOLIDAY_SCHEDULE_URL


def parse_twse_historical_holiday_schedule(payload: Any, *, year: int) -> dict[date, str]:
    """Validate an entire RWD annual response, rather than trusting query echo."""
    if not isinstance(payload, dict) or payload.get("stat") != "ok":
        raise ValueError("TWSE_CALENDAR_INVALID_RESPONSE")
    if (payload.get("date") != f"{year}0101" or payload.get("queryYear") != year
            or not re.fullmatch(rf"\s*{year - 1911}\s*年市場開休市日期\s*", str(payload.get("title", "")))):
        raise ValueError("TWSE_CALENDAR_YEAR_MISMATCH")
    rows = payload.get("data")
    if (payload.get("fields") != ["日期", "名稱", "說明"] or not isinstance(rows, list)
            or not rows or payload.get("total") != len(rows)):
        raise ValueError("TWSE_CALENDAR_INCOMPLETE_TABLE")
    holidays, seen, trading = {}, set(), set()
    names = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3 or not all(isinstance(x, str) for x in row):
            raise ValueError("TWSE_CALENDAR_INVALID_ROW")
        try:
            day = date.fromisoformat(row[0])
        except ValueError as error:
            raise ValueError("TWSE_CALENDAR_INVALID_DATE") from error
        if day.year != year:
            raise ValueError("TWSE_CALENDAR_YEAR_MISMATCH")
        if day in seen or not row[1].strip():
            raise ValueError("TWSE_CALENDAR_DUPLICATE_OR_EMPTY_ROW")
        seen.add(day)
        name, description = row[1].strip(), row[2].strip()
        names.append(name)
        # Classify the row's name. Descriptions can mention another day's
        # settlement-only closure or a compensating Saturday; neither changes
        # the current row's trading status.
        settlement_only = re.match(rf"{day.month}月{day.day}日市場無交易，僅辦理結算交割作業", description)
        if settlement_only:
            # The 2021/2022 official tables repeat the last-trading-day label
            # on the following settlement dates. The explicit same-date
            # no-trading statement takes precedence over that repeated label.
            holidays[day] = "市場無交易，僅辦理結算交割作業"
        elif "開始交易" in name or "最後交易" in name:
            trading.add(day)
        elif any(word in name + description for word in ("放假", "補假", "無交易", "休市")):
            holidays[day] = name
        else:
            raise ValueError("TWSE_CALENDAR_UNCLASSIFIED_ROW")
    required = ("開國紀念", "和平紀念", "春節", "兒童", "勞動", "端午", "中秋", "國慶")
    if (len(holidays) < 8 or not trading or date(year, 1, 1) not in holidays
            or not all(any(token in name for name in names) for token in required)
            or not any("最後交易" in name for name in names)
            or not any("春節後開始交易" in name for name in names)):
        raise ValueError("TWSE_CALENDAR_INCOMPLETE_YEAR")
    return holidays


def parse_twse_calendar_emergency_closures(payload: Any, *, year: int) -> dict[date, str]:
    """Reconcile positive full-day notices from a complete official year list.

    Never infer market closure from an absent price/index bar, a government
    calendar, a regional closure, or a conditional typhoon announcement.
    """
    if (not isinstance(payload, dict) or payload.get("stat") != "ok"
            or payload.get("fields") != ["項次", "標題", "日期", "zhId", "enId"]):
        raise ValueError("TWSE_CALENDAR_NEWS_INVALID_RESPONSE")
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows or payload.get("totalCount") != len(rows):
        raise ValueError("TWSE_CALENDAR_NEWS_INCOMPLETE")
    closures = {}
    for index, row in enumerate(rows, 1):
        if (not isinstance(row, list) or len(row) != 5 or row[0] != index
                or not all(isinstance(x, str) for x in row[1:])
                or not re.fullmatch(rf"{year - 1911}年\d{{2}}月\d{{2}}日", row[2])):
            raise ValueError("TWSE_CALENDAR_NEWS_YEAR_OR_ROW_MISMATCH")
        title = row[1].strip()
        match = (re.fullmatch(r"[臺台]灣證券交易所集中交易市場\s*(?:中華民國)?(\d{3,4})年(\d{1,2})月(\d{1,2})日休市一天[.。]?", title)
                 or re.fullmatch(r"[臺台]灣證券交易所集中交易市場(\d{4})/(\d{1,2})/(\d{1,2})休市一天", title))
        if match:
            yy, month, day = map(int, match.groups())
            yy = yy + 1911 if yy < 1911 else yy
            if yy != year or not re.fullmatch(r"[a-fA-F0-9]{32}", row[3]):
                raise ValueError("TWSE_CALENDAR_EMERGENCY_YEAR_OR_ID_MISMATCH")
            closures[date(yy, month, day)] = title
        elif "集中交易市場" in title and "休市" in title:
            # New/ambiguous full-market wording requires source review. A
            # partial recognizer must not certify a complete historical year.
            raise ValueError("TWSE_CALENDAR_EMERGENCY_NOTICE_REQUIRES_REVIEW")
    return closures


def twse_calendar_history_year_supported(year: int) -> bool:
    return type(year) is int and (year >= 2019 or year in HOLIDAY_SCHEDULE_ARCHIVES)


def _calendar_special_open_notices(payload: dict[str, Any], *, year: int) -> dict[date, str]:
    """Positive stock-market Saturday trading notices, never government workdays."""
    result = {}
    for row in payload["data"]:
        title = row[1]
        if "補行交易" not in title:
            continue
        matches = list(re.finditer(r"(?:(\d{3,4})年)?(\d{1,2})月(\d{1,2})日[（(]星期六[）)]補行交易[。.]?$", title))
        if len(matches) != 1 or not re.fullmatch(r"[a-fA-F0-9]{32}",row[3]):
            raise ValueError("TWSE_CALENDAR_SPECIAL_OPEN_NOTICE_REQUIRES_REVIEW")
        yy,month,day = matches[0].groups()
        yy = int(yy) if yy else year
        yy = yy + 1911 if yy < 1911 else yy
        value = date(yy,int(month),int(day))
        if yy != year or value.weekday()!=5:
            raise ValueError("TWSE_CALENDAR_SPECIAL_OPEN_YEAR_OR_DATE_MISMATCH")
        result[value] = row[3]
    return result


def fetch_twse_calendar_year(*, year: int, timeout_seconds: int = 20,
                             request: ResponseGetter | None = None) -> dict[str, Any]:
    """Acquire the required official annual publications and the full year's notices."""
    if not twse_calendar_history_year_supported(year):
        raise ValueError("TWSE_CALENDAR_PRE_2019_SPECIAL_OPEN_UNSUPPORTED")
    if not 0 < timeout_seconds <= 20:
        raise ValueError("TWSE_CALENDAR_TIMEOUT_OUT_OF_BOUNDS")
    archive = HOLIDAY_SCHEDULE_ARCHIVES.get(year)
    url = archive["url"] if archive else HISTORICAL_HOLIDAY_SCHEDULE_URL + "?" + urlencode(
        {"date": f"{year}0101", "response": "json"})

    def acquire(source_url):
        response = (request(source_url, headers=DEFAULT_HEADERS, timeout=timeout_seconds)
                    if request is not None else get(source_url,
                        provider=(archive or {}).get("provider",RWD_PROVIDER) if source_url==url else RWD_PROVIDER,
                        resource="exchange_calendar", target="TWSE", timeout_seconds=timeout_seconds,
                        headers=DEFAULT_HEADERS))
        response.raise_for_status()
        if response.url != source_url:
            raise ValueError("TWSE_CALENDAR_SOURCE_REDIRECT")
        return response.content

    content = acquire(url)
    digest = sha256(content).hexdigest()
    counts_receipt = {}
    if archive:
        if digest != archive["sha256"]:
            raise ValueError("TWSE_CALENDAR_ARCHIVE_CONTENT_CHANGED")
        if "trading_day_counts_url" in archive:
            counts_url = archive["trading_day_counts_url"]
            counts_digest = sha256(acquire(counts_url)).hexdigest()
            if counts_digest != archive["trading_day_counts_sha256"]:
                raise ValueError("TWSE_CALENDAR_TRADING_DAY_COUNTS_CONTENT_CHANGED")
            counts_receipt = {"trading_day_counts_url": counts_url, "trading_day_counts_sha256": counts_digest}
        settlements = set(archive["settlement_only"].split())
        holidays = {date.fromisoformat(f"{year}-{day}"):
                    "市場無交易，僅辦理結算交割作業" if day in settlements else "市場休市"
                    for day in archive["closed"].split()}
    else:
        holidays = parse_twse_historical_holiday_schedule(json.loads(content), year=year)
    news_url = CALENDAR_NEWS_URL + "?" + urlencode({"startDate": f"{year}0101",
        "endDate": f"{year}1231", "response": "json"})
    news_content = acquire(news_url)
    news_payload = json.loads(news_content)
    emergencies = parse_twse_calendar_emergency_closures(news_payload, year=year)
    special_opens = {date.fromisoformat(f"{year}-{day}"): "Official compensating Saturday trading session"
                     for day in (archive or {}).get("special_open", "").split()}
    if any(day.weekday() != 5 or day in holidays or day in emergencies for day in special_opens):
        raise ValueError("TWSE_CALENDAR_SPECIAL_OPEN_CONFLICT")
    special_notices = _calendar_special_open_notices(news_payload,year=year) if year < 2019 else {}
    if year < 2019 and set(special_notices) != set(special_opens):
        raise ValueError("TWSE_CALENDAR_SPECIAL_OPEN_EVIDENCE_MISMATCH")
    return {"holidays": holidays, "emergency_holidays": emergencies, "special_opens": special_opens, "source_url": url,
        "provider": (archive or {}).get("provider",RWD_PROVIDER),
        "source": (archive or {}).get("publication", "TWSE official annual schedule and closure notices"),
        "receipt": {"coverage_contract": CALENDAR_YEAR_CONTRACT, "requested_year": year,
            "response_year": year, "schedule_complete": True, "content_sha256": digest,
            "publication": (archive or {}).get("publication"),
            "schedule_provider": (archive or {}).get("provider",RWD_PROVIDER),
            "emergency_provider": RWD_PROVIDER,
            "special_open_complete": year >= 2019 or "special_open" in (archive or {}),
            "special_open_notice_ids": {day.isoformat():notice for day,notice in special_notices.items()},
            "emergency_source_url": news_url, "emergency_content_sha256": sha256(news_content).hexdigest(),
            "emergency_holiday_count": len(emergencies), **counts_receipt,
            "request_count": 3 if counts_receipt else 2}}


def _request_contract(url: str) -> tuple[str, str, str]:
    if "holidaySchedule" in url:
        return OPENAPI_PROVIDER, "exchange_calendar", "TWSE"
    if "/rwd/" in url:
        if "/fund/BFI82U" in url:
            resource = "institutional_summary"
        elif "/marginTrading/MI_MARGN" in url:
            resource = "margin_balance"
        else:
            resource = "market_breadth" if "/MI_INDEX" in url else "market_daily_history"
        return RWD_PROVIDER, resource, "TAIEX"
    if "MI_5MINS_HIST" in url:
        return INDEX_DAILY_OHLC_PROVIDER, "index_daily_ohlc", "TAIEX"
    if "MI_5MINS_INDEX" in url:
        return INDEX_5S_PROVIDER, "index_intraday", "TAIEX"
    if "STOCK_DAY_ALL" in url:
        return OPENAPI_PROVIDER, "daily_quotes", "TWSE"
    if "t187ap03_L" in url:
        return OPENAPI_PROVIDER, "company_shares", "TWSE"
    if "/FMTQIK" in url:
        return OPENAPI_PROVIDER, "market_daily", "TAIEX"
    return OPENAPI_PROVIDER, "index_list", "TWSE"


def fetch_json(
    url: str,
    *,
    timeout_seconds: int = 20,
    request: ResponseGetter | None = None,
) -> Any:
    if request is not None:
        response = request(
            url,
            headers=DEFAULT_HEADERS,
            timeout=timeout_seconds,
        )
        return json_from_response(response)
    provider, resource, target = _request_contract(url)
    return get_json(
        url,
        provider=provider,
        resource=resource,
        target=target,
        timeout_seconds=timeout_seconds,
    )


def fetch_index_5s_payload(
    trade_date: date,
    *,
    timeout_seconds: int = 20,
    request: ResponseGetter | None = None,
) -> Any:
    params = {
        "response": "json",
        "date": trade_date.strftime("%Y%m%d"),
    }
    if request is not None:
        response = request(
            INDEX_5S_URL,
            params=params,
            headers=DEFAULT_HEADERS,
            timeout=timeout_seconds,
        )
        return json_from_response(response)

    response = get(
        INDEX_5S_URL,
        provider=INDEX_5S_PROVIDER,
        resource="index_intraday",
        target="TAIEX",
        params=params,
        headers=DEFAULT_HEADERS,
        timeout_seconds=timeout_seconds,
    )
    return json_from_response(response)


def fetch_index_daily_ohlc_payload(
    trade_date: date,
    *,
    timeout_seconds: int = 20,
    request: ResponseGetter | None = None,
) -> Any:
    params = {
        "response": "json",
        "date": trade_date.strftime("%Y%m%d"),
    }
    if request is not None:
        response = request(
            INDEX_DAILY_OHLC_URL,
            params=params,
            headers=DEFAULT_HEADERS,
            timeout=timeout_seconds,
        )
        return json_from_response(response)

    response = get(
        INDEX_DAILY_OHLC_URL,
        provider=INDEX_DAILY_OHLC_PROVIDER,
        resource="index_daily_ohlc",
        target="TAIEX",
        params=params,
        headers=DEFAULT_HEADERS,
        timeout_seconds=timeout_seconds,
    )
    return json_from_response(response)


def get_response(
    url: str,
    *,
    timeout_seconds: int = 20,
    **kwargs: Any,
):
    provider, resource, target = _request_contract(url)
    return get(
        url,
        provider=provider,
        resource=resource,
        target=target,
        timeout_seconds=timeout_seconds,
        **kwargs,
    )
