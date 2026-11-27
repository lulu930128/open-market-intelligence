"""Official instrument lifecycle adapter; persistence belongs to corporate events."""
from datetime import date, datetime, time, timedelta, timezone
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from time import monotonic
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.market.trading_calendar import TAIWAN_TZ
from app.market_data.contracts import (
    AuthorityClass, InstrumentTradability, SourceLineage, TradingStatusObservation,
)

@dataclass(frozen=True)
class OfficialSuspensionInterval:
    first_date: date
    last_date: date
    evidence_url: str
    observation: TradingStatusObservation

TWSE_ANNOUNCEMENTS_URL = "https://www.twse.com.tw/en/announcement/announcement/list.html"
TWSE_ANNOUNCEMENTS_REPORT = "https://www.twse.com.tw/rwd/en/announcement/announcement?response=json"
TWSE_DATED_ANNOUNCEMENTS = "https://www.twse.com.tw/rwd/zh/announcement/announcement"
TPEX_STATUS_REPORTS = {
    "daily": "https://www.tpex.org.tw/www/zh-tw/afterTrading/chtm",
    "capital": "https://www.tpex.org.tw/www/zh-tw/bulletin/decap",
}


def fetch_tpex_status_report(kind, timeout_seconds, *, trade_date=None):
    from app.market.providers._http import get
    params = {"response": "json"}
    if trade_date is not None:
        if kind != "daily":
            raise ValueError("TPEX_STATUS_UNDATED_REPORT")
        params["date"] = trade_date.strftime("%Y/%m/%d")
    resp = get(TPEX_STATUS_REPORTS[kind], params=params, provider="tpex",
        resource="tw_corporate_events", target="venue_suspensions", timeout_seconds=timeout_seconds)
    resp.raise_for_status()
    raw = resp.content.decode("utf-8-sig")
    digest = sha256(raw.encode()).hexdigest()
    receipt = dict(receipt_id=f"tpex.status:{kind}:{digest}", url=resp.url, raw_text=raw,
                   content_hash=digest, fetched_at=datetime.now(timezone.utc).isoformat())
    body = json.loads(raw)
    day = datetime.strptime(body["date"], "%Y%m%d").date()
    if trade_date is not None and day != trade_date:
        raise ValueError("TPEX_STATUS_TRADE_DATE_MISMATCH")
    receipt["report_day"] = day.isoformat()
    tables = body.get("tables", [])
    title = "變更交易、分盤交易、管理股票與停止交易資訊" if kind == "daily" else "櫃檯買賣中心減資預告表"
    if (body.get("stat") != "ok" or len(tables) != 1 or tables[0].get("title") != title
            or tables[0].get("totalCount") != len(tables[0]["data"])):
        raise ValueError("TPEX_STATUS_SCOPE_UNCONFIRMED")
    events = []
    seen = set()
    def roc_day(value):
        if not re.fullmatch(r"\d{7}", value):
            raise ValueError("TPEX_SUSPENSION_DATE_INVALID")
        return date(int(value[:3])+1911, int(value[3:5]), int(value[5:]))
    for values in tables[0]["data"]:
        row = dict(zip(tables[0]["fields"], values, strict=True))
        symbol = row["證券代號" if kind == "daily" else "代號"].strip()
        if not symbol or symbol in seen:
            raise ValueError("TPEX_STATUS_DUPLICATE_IDENTITY")
        seen.add(symbol)
        if kind == "daily":
            if row["停止交易"] not in ("Ｙ", "Y"):
                continue
            start = end = day
        else:
            if not row["停止買賣日期"] or not row["恢復買賣日期"]:
                continue  # No published bounded suspension interval yet.
            start = roc_day(row["停止買賣日期"])
            end = roc_day(row["恢復買賣日期"]) - timedelta(days=1)
            if end < start:
                raise ValueError("TPEX_SUSPENSION_DATES_CONFLICT")
            if start > day:
                continue
            end = min(end, day)
        lineage = dict(provider="tpex", source=title, authority="exchange", fetched_at=receipt["fetched_at"],
                       raw_receipt_id=receipt["receipt_id"], content_hash=digest)
        events.append(dict(event_id=f"TPEX:{kind}:{start}:{symbol}", event_type="suspension",
            stock_id=symbol, market="TPEX", status="suspended", start_date=start.isoformat(), end_date=end.isoformat(),
            source_url=resp.url, lineage=lineage, report_day=day.isoformat()))
    return dict(entries=events, raw_receipts=[receipt], evidence_windows=[], request_count=1, report_day=str(day))


def _notice_day(value):
    match = re.fullmatch(r"(?:中華)?(?:民國)?(\d{2,3})年(\d{1,2})月(\d{1,2})日", value.strip())
    if match is None:
        raise ValueError("SUSPENSION_NOTICE_DATE_UNCONFIRMED")
    year, month, day = map(int, match.groups())
    return date(year + 1911, month, day)


def _notice_fields(body):
    fields, rows = body.get("fields", []), body.get("data", [])
    if str(body.get("stat")).lower() != "ok" or not fields or len(set(fields)) != len(fields):
        raise ValueError("SUSPENSION_NOTICE_SCHEMA_UNCONFIRMED")
    return [dict(zip(fields, row, strict=True)) for row in rows]


def _terminal_listing_dates(row, symbol, roc):
    """Return only dates explicitly assigned to the departing security."""
    content = row.get("公告事項", "")
    if "終止上市" not in row["主旨"] or "停止買賣開始日期" not in content:
        return []
    identities = re.findall(r"終止上市證券代號、簡稱及辦理股務機構[：:]\s*[（(]一[）)]代號[：:]\s*([A-Z0-9]+)", content)
    if identities != [symbol]:
        return []
    dates = [re.findall(r"(?:^|\n)\s*[一二三四五六七八九十]+、" + label + r"[：:]\s*" + roc, content)
             for label in ("最後交易日期", "停止買賣開始日期", "終止上市日期")]
    if any(len(matches) != 1 for matches in dates):
        return []
    traded, stopped, departed = (_notice_day(matches[0]) for matches in dates)
    if not (_notice_day(row["發文日期"]) <= traded < stopped < departed):
        raise ValueError("SUSPENSION_NOTICE_INTERVAL_CONFLICT")
    return [("suspension", "suspended", stopped, departed - timedelta(days=1)),
            ("delisting", "delisted", departed, departed)]


def _notice_events(row, *, subject, reference, instrument, receipt):
    if (row.get("主旨") != subject or row.get("發文字號") != reference
            or "臺灣證券交易所" not in row.get("發文機關", "")):
        raise ValueError("SUSPENSION_NOTICE_IDENTITY_MISMATCH")
    ids = re.findall(r"(?:證券|公司|股票)代號[：:]\s*([A-Z0-9]+)", subject)
    if ids != [instrument.symbol]:
        return []
    content = row.get("公告事項", "")
    roc = r"((?:民國)?\d{2,3}年\d{1,2}月\d{1,2}日)"
    span = re.findall(r"(?:受益憑證停止在市場買賣日期|停止股票市場買賣日期)[：:]\s*(?:自)?" + roc + r"起?至" + roc, content)
    resume = re.findall(r"(?:新受益憑證|新股票)[^。\n]*上市開始買賣[^。\n]*終止上市日期[：:]\s*" + roc, content)
    if span and resume:
        if len(span) != 1 or len(resume) != 1:
            raise ValueError("SUSPENSION_NOTICE_INTERVAL_AMBIGUOUS")
        first, last = map(_notice_day, span[0])
        resumed = _notice_day(resume[0])
        if first > last or resumed <= last or _notice_day(row["發文日期"]) > resumed:
            raise ValueError("SUSPENSION_NOTICE_INTERVAL_CONFLICT")
        transitions = [("suspension", "suspended", first, last), ("resume", "tradable", resumed, resumed)]
    else:
        transitions = _terminal_listing_dates(row, instrument.symbol, roc)
    lineage = dict(provider="twse_rwd", source="TWSE official listing announcement", authority="exchange",
        fetched_at=receipt["fetched_at"], raw_receipt_id=receipt["receipt_id"], content_hash=receipt["content_hash"])
    base = dict(stock_id=instrument.symbol, market="TWSE", source_url=receipt["url"], lineage=lineage,
                announcement_number=reference)
    return [{**base, "event_id": f"{reference}:{instrument.symbol}:{kind}", "event_type": kind,
             "status": status, "start_date": lo.isoformat(), "end_date": hi.isoformat()}
            for kind, status, lo, hi in transitions]


def fetch_twse_dated_suspensions(*, instrument, start_date, end_date, timeout_seconds):
    """Discover exact-symbol listing notices within the supplied publication window."""
    from app.market.providers._http import get
    receipts, events = [], []
    deadline = monotonic() + timeout_seconds

    def fetch(path, params):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("SUSPENSION_NOTICE_DEADLINE")
        resp = get(path, params={**params, "response": "json"}, provider="twse_rwd", resource="instrument_announcement",
                   target=instrument.symbol, timeout_seconds=remaining, allow_redirects=False)
        resp.raise_for_status()
        raw = resp.content.decode("utf-8-sig")
        digest = sha256(raw.encode()).hexdigest()
        receipt = dict(receipt_id="tw.venue_notice:" + digest, url=resp.url, raw_text=raw,
                       content_hash=digest, fetched_at=datetime.now(timezone.utc).isoformat())
        receipts.append(receipt)
        return json.loads(raw), receipt

    report, _ = fetch(TWSE_DATED_ANNOUNCEMENTS, {"startDate": start_date.strftime("%Y%m%d"),
        "endDate": end_date.strftime("%Y%m%d"), "keyword": instrument.symbol})
    rows = _notice_fields(report)
    if report.get("total") != len(rows):
        raise ValueError("SUSPENSION_NOTICE_LIST_INCOMPLETE")
    candidates = []
    for row in rows:
        subject = row["主旨"]
        if not re.search(r"(?:分割|面額變更|減資|停止買賣)", subject):
            continue
        if re.search(r"修正|更正|撤銷|取消|廢止", subject):
            raise ValueError("SUSPENSION_NOTICE_CORRECTION_REQUIRES_RECONCILIATION")
        if re.findall(r"(?:證券|公司|股票)代號[：:]\s*([A-Z0-9]+)", subject) != [instrument.symbol]:
            continue
        if not start_date <= _notice_day(row["發文日期"]) <= end_date or not re.fullmatch(r"[0-9A-Fa-f]+", row["id"]):
            raise ValueError("SUSPENSION_NOTICE_LIST_SCOPE_MISMATCH")
        candidates.append(row)
    for candidate in candidates:
        detail, raw = fetch(TWSE_DATED_ANNOUNCEMENTS + "_detail", {"id": candidate["id"]})
        values = _notice_fields(detail)
        if len(values) != 1:
            raise ValueError("SUSPENSION_NOTICE_DETAIL_AMBIGUOUS")
        events.extend(_notice_events(values[0], subject=candidate["主旨"], reference=candidate["發文字號"],
                                     instrument=instrument, receipt=raw))
    return dict(status="success" if events else "unresolved", entries=events, raw_receipts=receipts,
                evidence_windows=[], request_count=len(receipts),
                reason=None if events else "OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE")


def parse_twse_instrument_announcements(*, text, url, instrument, fetched_at, receipt_id):
    """Parse each announcement separately. Unrelated/margin notices confer no status.

    A list response is positive evidence only, never complete negative coverage.
    Unsupported wording/corrections stay unresolved instead of guessing intervals.
    """
    if urlparse(url).hostname not in {"www.twse.com.tw", "wwwc.twse.com.tw"}:
        raise ValueError("HISTORICAL_STATUS_UNTRUSTED_OR_UNSUPPORTED_SOURCE")
    events = []
    limitations = []
    if url == TWSE_ANNOUNCEMENTS_REPORT:
        report = json.loads(text)
        fields = report.get("fields") or []
        if report.get("stat") != "ok" or "Subject" not in fields or not isinstance(report.get("data"), list):
            raise ValueError("HISTORICAL_STATUS_ANNOUNCEMENT_SCHEMA_UNKNOWN")
        column = fields.index("Subject")
        subjects = []
        for row in report["data"]:
            if not isinstance(row, list) or len(row) <= column or not isinstance(row[column], str):
                raise ValueError("HISTORICAL_STATUS_ANNOUNCEMENT_SCHEMA_UNKNOWN")
            if instrument.symbol in row[column]:
                subjects.append(row[column])
        if report.get("total") != len(report["data"]):
            limitations.append("OFFICIAL_ANNOUNCEMENT_LIST_PARTIAL")
    else:
        soup = BeautifulSoup(text, "html.parser")
        if soup.select_one('form[data-api="/announcement/announcement"]') and not soup.select_one("tr"):
            raise ValueError("OFFICIAL_ANNOUNCEMENT_HTML_SHELL")
        subjects = [row.get_text(" ", strip=True) for row in (soup.select("tr") or [soup])]
    for subject in subjects:
        plain = " ".join(subject.split())
        if not re.search(r"\bcode\s*[:：]\s*" + re.escape(instrument.symbol) + r"\b", plain, re.I):
            continue
        if not re.search(r"Trading of the old (?:stocks|shares) will be suspended", plain, re.I):
            continue
        try:
            interval = parse_twse_suspension_notice(text=plain, url=url, instrument=instrument,
                fetched_at=fetched_at, receipt_id=receipt_id)
        except ValueError as error:
            limitations.append(str(error))
            continue
        # The lineage hashes the full official response, not an unpersisted fragment.
        lineage = interval.observation.lineage.model_copy(update={
            "content_hash": sha256(text.encode("utf-8")).hexdigest()})
        base = {"stock_id": instrument.symbol, "market": instrument.venue,
                "source_url": url, "lineage": lineage.model_dump(mode="json")}
        events.append({**base, "event_id": f"{receipt_id}:{instrument.symbol}:suspension:{interval.first_date}",
            "event_type": "suspension", "start_date": interval.first_date.isoformat(),
            "end_date": interval.last_date.isoformat(), "status": "suspended"})
        resumes = re.findall(r"new shares will be listed and available for exchange on "
            r"([A-Za-z]+\s+\d{1,2},\s*\d{4})", plain, re.I)
        if len(resumes) == 1:
            resume = datetime.strptime(re.sub(r",\s*", ", ", resumes[0]), "%B %d, %Y").date()
            if resume <= interval.last_date:
                limitations.append("INSTRUMENT_RESUME_DATE_CONFLICT")
                continue
            events.append({**base, "event_id": f"{receipt_id}:{instrument.symbol}:resume:{resume}",
                "event_type": "resume", "start_date": resume.isoformat(), "end_date": resume.isoformat(),
                "status": "tradable"})
            events.append({**base, "event_id": f"{receipt_id}:{instrument.symbol}:basis:{resume}",
                "event_type": "capital_reduction" if re.search(r"capital reduction", plain, re.I)
                              else "price_basis_change",
                "start_date": resume.isoformat(), "end_date": resume.isoformat()})
    return events, tuple(dict.fromkeys(limitations))


def fetch_taiwan_instrument_events(*, instrument, start_date, end_date, timeout_seconds=20):
    """One verified official page, bounded positive evidence, no guessed endpoint."""
    if not instrument_event_history_supported(instrument.venue):
        return {"status": "unresolved", "reason": "OFFICIAL_INSTRUMENT_HISTORY_ACQUISITION_UNAVAILABLE",
                "entries": [], "raw_receipts": [], "evidence_windows": [], "request_count": 0}
    from app.market.providers._http import get
    response = get(TWSE_ANNOUNCEMENTS_REPORT, provider="twse_openapi",
        resource="tw_corporate_events", target=instrument.symbol, timeout_seconds=timeout_seconds)
    response.raise_for_status()
    response.encoding = "utf-8"
    raw_text = response.text
    fetched_at = datetime.now(timezone.utc)
    digest = sha256(raw_text.encode("utf-8")).hexdigest()
    receipt_id = f"tw.instrument_event:{digest}"
    return parse_taiwan_instrument_event_receipt(instrument=instrument, start_date=start_date,
        end_date=end_date, receipt={"receipt_id": receipt_id, "url": response.url,
            "raw_text": raw_text, "content_hash": digest, "fetched_at": fetched_at.isoformat()}, request_count=1)


def instrument_event_history_supported(venue):
    """Acquisition capability, never evidence about historical trading status."""
    return venue == "TWSE"


def parse_taiwan_instrument_event_receipt(*, instrument, start_date, end_date, receipt, request_count=0):
    """Reparse one owner-selected receipt without acquiring or refreshing its time."""
    raw_text, url = receipt["raw_text"], receipt["url"]
    if not all(isinstance(receipt.get(key), str) for key in (
            "raw_text", "url", "fetched_at", "content_hash", "receipt_id")):
        raise ValueError("HISTORICAL_STATUS_INVALID_RECEIPT")
    fetched_at = datetime.fromisoformat(receipt["fetched_at"])
    if (instrument.venue != "TWSE" or fetched_at.tzinfo is None
            or sha256(raw_text.encode("utf-8")).hexdigest() != receipt["content_hash"]):
        raise ValueError("HISTORICAL_STATUS_INVALID_RECEIPT")
    entries, limitations = parse_twse_instrument_announcements(text=raw_text, url=url,
        instrument=instrument, fetched_at=fetched_at, receipt_id=receipt["receipt_id"])
    entries = [item for item in entries if item["start_date"] <= end_date.isoformat()
               and item["end_date"] >= start_date.isoformat()]
    return {"status": "success" if entries else "unresolved", "entries": entries,
        "reason": None if entries else "OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE",
        "limitations": limitations, "request_count": request_count, "evidence_windows": [],
        "raw_receipts": [dict(receipt)]}


def parse_twse_suspension_notice(*, text, url, instrument, fetched_at, receipt_id):
    if instrument.venue != "TWSE" or urlparse(url).hostname not in {"www.twse.com.tw", "wwwc.twse.com.tw"}:
        raise ValueError("HISTORICAL_STATUS_UNTRUSTED_OR_UNSUPPORTED_SOURCE")
    plain = " ".join(BeautifulSoup(text, "html.parser").get_text(" ", strip=True).split())
    codes = re.findall(r"\bcode\s*[:：]\s*([A-Za-z0-9]+)", plain, flags=re.I)
    if codes != [instrument.symbol]:
        raise ValueError("HISTORICAL_STATUS_AMBIGUOUS_INSTRUMENT")
    spans = re.findall(
        r"Trading of the old (?:stocks|shares) will be suspended during the period of "
        r"([A-Za-z]+\s+\d{1,2},\s*\d{4})\s+to\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})\.",
        plain, flags=re.I)
    if len(spans) != 1 or re.search(r"\b(?:cancelled|canceled|revoked|correction|amendment)\b", plain, re.I):
        raise ValueError("HISTORICAL_STATUS_EXPLICIT_INTERVAL_REQUIRED")
    first, last = [datetime.strptime(re.sub(r",\s*", ", ", token), "%B %d, %Y").date() for token in spans[0]]
    if not 0 <= (last - first).days <= 366:
        raise ValueError("HISTORICAL_STATUS_INTERVAL_INVALID")
    return OfficialSuspensionInterval(
        first_date=first, last_date=last, evidence_url=url,
        observation=TradingStatusObservation(
            instrument=instrument, official=True, status=InstrumentTradability.SUSPENDED,
            effective_at=datetime.combine(first, time.min, tzinfo=TAIWAN_TZ),
            reason="Official full-session old-share trading suspension",
            lineage=SourceLineage(provider="twse", source="official_suspension_notice",
                authority=AuthorityClass.EXCHANGE, fetched_at=fetched_at,
                event_at=datetime.combine(first, time.min, tzinfo=TAIWAN_TZ),
                content_hash=sha256(text.encode("utf-8")).hexdigest(), raw_receipt_id=receipt_id)))
