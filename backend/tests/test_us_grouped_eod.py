"""Offline grouped EOD -> canonical persistence -> US snapshot acceptance."""
from datetime import date, datetime, time, timezone
from decimal import Decimal
from urllib.parse import urlencode
from unittest.mock import Mock


import pytest
from sqlalchemy import event, create_engine, inspect, text
from sqlalchemy.orm import Session
from alembic import command

from app.config import Settings
from app.db.models import Base, USDailyPrice, RawFetchResult
from app.db.migrations import create_alembic_config
from app.market_data.contracts import InstrumentKey, InstrumentType, Market
from app.us_market.daily_ohlcv_acquisition import USDailyOhlcvAcquisitionExecutor, USProviderPayload
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE as owner
from app.us_market.market_data.descriptors import MASSIVE_GROUPED_DAILY_RESOURCE_ID
from app.us_market.providers import massive
from app.us_market.providers.errors import USProviderDataError
from app.us_market.providers.canonical import canonical_massive_grouped_daily_payload
from app.us_market.sector_distribution import read_us_sector_distribution
from app.us_market.trading_calendar import US_MARKET_TIMEZONE
from test_us_sector_distribution import stock, profile, NOW, DAY, PREVIOUS


def test_alpaca_universe_batches_preserve_every_symbol_and_fit_raw_receipts():
    from app.market_data.integration_contracts import RawFetchReceiptV1
    from app.us_market.history_acquisition import daily_symbol_batches
    from app.us_market.providers.alpaca import alpaca_batch_request
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE

    symbols = ["BRK.A", "BRK.B", *(f"LISTED{i}" for i in range(6200))]
    day = date(2026, 11, 24)
    batches = list(daily_symbol_batches(symbols, day=day, max_symbols=20000))
    assert [s for batch in batches for s in batch] == symbols
    assert len(batches) == 1
    for batch in batches:
        url, params = alpaca_batch_request(symbols=batch, start=day, end=day, resource="bars",
                                          end_at=datetime.combine(day, time(16), US_MARKET_TIMEZONE))
        requested = url + "?" + urlencode(params)
        evidence = dict(provider="alpaca", source="alpaca.sip.stock_bars.1d", resource_id="daily",
                        fetched_at=NOW, method="GET", status_code=200, content_hash="a"*64, parser_version="v2")
        assert RawFetchReceiptV1(**evidence, url=requested).url == requested
        with pytest.raises(ValueError, match="receipt URL"):
            RawFetchReceiptV1(**evidence, url=requested + "&other=" + "x"*2048)
        with pytest.raises(ValueError, match="receipt URL"):
            RawFetchReceiptV1(**evidence, url=url + "?other=" + "x"*2048)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr("requests.sessions.Session.request", Mock(side_effect=AssertionError("network forbidden")))


def payload(day=DAY, symbols=("A",), volume=123.125, **changes):
    result = {"status": "OK", "adjusted": False, "resultsCount": len(symbols), "results": [
        {"T": symbol, "o": 100, "h": 120, "l": 90, "c": 110, "v": volume, "vw": 106.25,
         "t": int(datetime.combine(day, time(), tzinfo=US_MARKET_TIMEZONE).timestamp() * 1000), "n": 8}
        for symbol in symbols]}
    result.update(changes)
    return result


def executor(body, now=NOW):
    fetch = Mock(return_value=USProviderPayload(body, f"https://api.massive.com/grouped/{DAY}"))
    return USDailyOhlcvAcquisitionExecutor(fetchers={MASSIVE_GROUPED_DAILY_RESOURCE_ID: fetch},
        settings=Settings(massive_api_key="fixture"), clock=lambda: now), fetch


@pytest.mark.parametrize("now,day,allowed", [
    ("2026-10-24T03:59:59+00:00", DAY, False),
    ("2026-10-24T04:00:00+00:00", DAY, True),
    ("2026-11-03T04:59:59+00:00", date(2026,11,2), False),
    ("2026-11-03T05:00:00+00:00", date(2026,11,2), True),
    ("2026-10-26T12:00:00+00:00", date(2026,10,25), False),
    ("2026-12-26T12:00:00+00:00", date(2026,12,25), False),
])
def test_et_release_dst_weekend_holiday(now, day, allowed):
    if allowed:
        massive.require_grouped_daily_available(trade_date=day, now=datetime.fromisoformat(now))
    else:
        with pytest.raises(USProviderDataError):
            massive.require_grouped_daily_available(trade_date=day, now=datetime.fromisoformat(now))


def test_request_raw_only_no_retry_and_403_non_json(monkeypatch):
    response = Mock(status_code=200, url="fixture")
    response.json.return_value = payload()
    http = Mock(return_value=response)
    monkeypatch.setattr(massive, "provider_get", http)
    massive.fetch_massive_grouped_daily_payload(trade_date=DAY, now=NOW, api_key="fixture", timeout_seconds=3)
    assert http.call_args.kwargs["params"] == {"adjusted": "false", "include_otc": "false"}
    response.status_code = 403
    response.json.side_effect = ValueError("html")
    with pytest.raises(USProviderDataError, match="MASSIVE_NOT_ENTITLED"):
        massive.fetch_massive_grouped_daily_payload(trade_date=DAY, now=NOW, api_key="fixture", timeout_seconds=3)
    assert http.call_count == 2


def test_http_fractional_shares_keeps_decimal_token_through_persistence(db, monkeypatch):
    import json
    import requests
    stock(db, "A"); db.commit()
    response = requests.Response()
    response.status_code = 200
    response.url = "https://api.massive.com/fixture"
    exact = "123.1234567890123456789"
    response._content = json.dumps(payload()).replace("123.125", exact).encode()
    monkeypatch.setattr(massive, "provider_get", Mock(return_value=response))
    body, _ = massive.fetch_massive_grouped_daily_payload(
        trade_date=DAY, now=NOW, api_key="fixture", timeout_seconds=3)
    assert body["results"][0]["v"] == Decimal(exact)
    acquisition, _ = executor(body)
    result = owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert result["status"] == "complete"
    assert db.query(USDailyPrice).one().trade_volume_decimal == exact
    assert exact in db.query(RawFetchResult).one().raw_text


@pytest.mark.parametrize("adjusted", [True, None, "false", 0])
def test_adjusted_response_rejected_not_relabelled(adjusted):
    with pytest.raises(ValueError, match="RAW_BASIS"):
        canonical_massive_grouped_daily_payload(payload=payload(adjusted=adjusted), instruments={}, trade_date=DAY, fetched_at=NOW)


def test_fractional_roundtrip_batch_idempotency_and_snapshot(db):
    for symbol in ("A", "B"):
        stock(db, symbol); profile(db, symbol)
    stock(db, "ETF", is_etf=True)
    stock(db, "PREFERRED", security_name="Fixture Preferred Shares")
    db.commit()
    for day in (PREVIOUS, DAY):
        acquired, fetch = executor(payload(day, ("A", "B", "ETF", "PREFERRED", "OUTSIDE")))
        result = owner.refresh_grouped_daily(db, trade_date=day, now=NOW, acquisition=acquired)
        assert result["status"] == "complete" and result["accepted_count"] == 2
        assert result["rejected_counts"] == {"OUTSIDE_ELIGIBLE_STOCKMASTER_UNIVERSE": 3}
        repeated = owner.refresh_grouped_daily(db, trade_date=day, now=NOW, acquisition=acquired)
        assert repeated["persistence"]["observations_unchanged"] == 2
        assert repeated["persistence"]["receipts_written"] == 0
    assert db.query(USDailyPrice).count() == 4 and db.query(RawFetchResult).count() == 2
    assert all(r.trade_volume is None and r.trade_volume_decimal == "123.125" for r in db.query(USDailyPrice))
    assert USDailyOhlcvPlatform(db).read(symbol="A", bars=2, now=NOW).result.resolved.bars[-1].volume.value == Decimal("123.125")
    owner.publish_distribution(db, now=NOW)
    queries = []
    event.listen(db.bind, "before_cursor_execute", lambda conn, cursor, sql, *args: queries.append(sql))
    result = read_us_sector_distribution(db, now=NOW)
    assert result.counts.comparable == 2 and result.counts.flat == 2
    assert result.is_full_market and not result.sample_only and not result.decision_usable
    assert result.data_mode == "eod_market_snapshot"
    assert len(queries) == 1 and "us_daily_price" not in queries[0]
    assert result.coverage["comparable_coverage_ratio"] == 1
    assert result.industries[0].relative_strength_pct == 0
    assert result.industries[0].turnover_value is None


def test_partial_malformed_duplicate_wrong_day_and_missing(db):
    for symbol in ("A", "B", "C", "D", "E"):
        stock(db, symbol)
    db.commit()
    body = payload(symbols=("A", "B", "C", "D"))
    body["results"][1]["v"] = None
    body["results"][2]["t"] += 86400 * 1000
    body["results"].append(body["results"][3])
    body["resultsCount"] = 99
    acquisition, _ = executor(body)
    result = owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert result["status"] == "partial" and result["accepted_count"] == 1
    assert result["missing_count"] == 4 and not result["provider_count_matches"]
    assert result["rejected_counts"] == {"INVALID_OHLC_OR_SHARES": 1, "INVALID_ET_SESSION_TIMESTAMP": 1, "DUPLICATE_SYMBOL": 2}
    assert db.query(USDailyPrice).one().symbol == "A"
    assert "partial" in db.query(RawFetchResult).one().error_message


@pytest.mark.parametrize("category,code", [("entitlement", "MASSIVE_NOT_ENTITLED"), ("rate_limit", "MASSIVE_RATE_LIMITED")])
def test_failures_have_receipt_and_stop_without_fallback(db, category, code):
    stock(db, "A"); db.commit()
    acquisition, fetch = executor(payload())
    fetch.side_effect = USProviderDataError(provider="massive", category=category, code=code, message="sensitive discarded")
    result = owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert result["reason"] == code and result["external_call_count"] == fetch.call_count == 1
    assert db.query(USDailyPrice).count() == 0
    receipt = db.query(RawFetchResult).one()
    assert receipt.status_code == (403 if category == "entitlement" else 429)
    assert "sensitive" not in receipt.raw_text


def test_no_key_or_release_no_call(db):
    stock(db, "A"); db.commit()
    acquisition = USDailyOhlcvAcquisitionExecutor(settings=Settings(massive_api_key=""), clock=lambda: NOW)
    result = owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert result["reason"] == "MASSIVE_API_KEY_NOT_CONFIGURED" and result["external_call_count"] == 0
    assert db.query(RawFetchResult).count() == 0


def test_missing_snapshot_is_unknown_and_old_snapshot_stays_stale(db):
    missing = read_us_sector_distribution(db, now=NOW)
    assert missing.status == "unavailable" and missing.coverage["universe_count"] is None
    assert missing.classification_coverage["mapped_count"] is None
    stock(db, "A"); profile(db, "A"); db.commit()
    for day in (PREVIOUS, DAY):
        acquisition, _ = executor(payload(day))
        owner.refresh_grouped_daily(db, trade_date=day, now=NOW, acquisition=acquisition)
    owner.publish_distribution(db, now=NOW)
    old = read_us_sector_distribution(db, now=datetime(2026,10,27,12,tzinfo=timezone.utc))
    assert old.freshness_status == "stale" and old.as_of == DAY.isoformat()
    assert old.expected_trade_date == "2026-10-26" and not old.decision_usable
    assert "SNAPSHOT_BEHIND_EXPECTED_SESSION" in old.limitations


def test_grouped_job_uses_existing_owner_and_no_symbol_repair(db, monkeypatch):
    from app.jobs import eod_coverage as jobs
    monkeypatch.setattr("app.us_market.catalog_store.refresh_eod_halts", lambda *a, **k: {"status": "observed", "external_call_count": 0})
    monkeypatch.setattr(jobs.settings, "massive_api_key", "test")
    monkeypatch.setattr(jobs.settings, "alpaca_api_key_id", "")
    acquired = Mock(return_value={"status": "complete", "external_call_count": 1})
    published = Mock(return_value={"status": "partial"})
    monkeypatch.setattr(owner, "refresh_grouped_daily", acquired)
    monkeypatch.setattr(owner, "publish_distribution", published)
    monkeypatch.setattr(jobs, "_us_finra_file_state", lambda *args: {"status": "not_yet_due"})
    monkeypatch.setattr(jobs, "reconcile_eod_coverage", Mock(side_effect=AssertionError("no per-symbol fallback")))
    outcomes = []
    monkeypatch.setattr(jobs.job_service, "run_tracked_job", lambda job_id, worker: outcomes.append(worker(db, Mock())))
    jobs.run_eod_coverage_reconcile_job(1, "US", True, DAY, 250, 60, 0, 1, 60, True)
    assert acquired.call_count == published.call_count == 1
    assert outcomes[0]["external_call_count"] == 1


def test_eod_reverse_split_preserves_price_and_compares_on_same_share_basis(db):
    import hashlib
    import json
    from app.market_data.integration_contracts import RawFetchReceiptV1
    from app.us_market.corporate_action_history import persist_coverage
    from app.us_market.sector_distribution import build_us_sector_distribution
    stock(db, "A")
    profile(db, "A")
    db.commit()
    for day, close in ((PREVIOUS, 10), (DAY, 51)):
        data = payload(day)
        data["results"][0].update(o=close, h=close+1, l=close-1, c=close)
        acquired, _ = executor(data)
        owner.refresh_grouped_daily(db, trade_date=day, now=NOW, acquisition=acquired)
    action = {"kind": "reverse_splits", "symbol": "A", "id": "split", "process_date": str(DAY),
              "ex_date": str(DAY), "old_rate": 5, "new_rate": 1, "requested_symbol": "A"}
    body = json.dumps({"corporate_actions": {"reverse_splits": [action]}, "next_page_token": None})
    receipt = RawFetchReceiptV1(provider="alpaca", source="alpaca.corporate_actions",
        resource_id="alpaca.corporate_actions.history", url="https://data.alpaca.markets/v1/corporate-actions?symbols=A",
        fetched_at=NOW, status_code=200, method="GET", raw_text=body, content_hash=hashlib.sha256(body.encode()).hexdigest(),
        parser_version="alpaca.corporate_actions.v1")
    ids = persist_coverage(db, symbols=["A"], start=PREVIOUS, end=DAY, receipts=[receipt], events=[action])
    assert persist_coverage(db, symbols=["A"], start=PREVIOUS, end=DAY, receipts=[receipt], events=[action]) == ids
    snapshot = build_us_sector_distribution(db, now=NOW)
    assert snapshot.coverage["corporate_action_interval"]["covered_symbols"] == 1
    assert snapshot.avg_return_pct == pytest.approx(2)
    assert snapshot.sectors[0].members[0]["reason"] == "COMPLETED_SAME_SOURCE_SPLIT_NORMALIZED_PRICE_RETURN"
    assert [r.close_price for r in db.query(USDailyPrice).order_by(USDailyPrice.trade_date)] == [10, 51]


def test_action_freshness_and_research_use_same_interval_including_empty(db):
    check_action_interval_freshness(db)


def check_action_interval_freshness(db):
    import hashlib
    from dataclasses import replace
    from datetime import timedelta
    from app.ai.agentic_tools import scan_us_stock_gaps
    from app.ai.market_context.regional_freshness import read_regional_data_freshness
    from app.db.models import USCorporateAction
    from app.market_data.integration_contracts import RawFetchReceiptV1
    from app.us_market.corporate_action_history import persist_coverage, read_market_action_interval
    from app.us_market.history_platform import required_dates

    stock(db, "A")
    stock(db, "B")
    db.add(USCorporateAction(provider="legacy", symbol="A", action_type="split", event_date=DAY,
                             split_from=1, split_to=2, fetched_at=NOW))
    db.commit()
    def gaps():
        return scan_us_stock_gaps(db, "A", now=NOW, requested_capabilities=("corporate.actions",))
    def table(at):
        return read_regional_data_freshness(db, market="US", symbol="A",
                   now=lambda: at)["data"]["tables"]["us_corporate_action"]
    assert "us_corporate_action" in gaps()["missing"]
    assert table(NOW)["availability"] == "missing"
    body = '{"corporate_actions": {}, "next_page_token": null}'
    receipt = RawFetchReceiptV1(provider="alpaca", source="alpaca.corporate_actions",
        resource_id="alpaca.corporate_actions.history", url="https://data.alpaca.markets/v1/corporate-actions?symbols=A",
        fetched_at=NOW, status_code=200, method="GET", raw_text=body, content_hash=hashlib.sha256(body.encode()).hexdigest(),
        parser_version="alpaca.corporate_actions.v1")
    def persist(symbols, start, receipts):
        return persist_coverage(db, symbols=symbols, start=start, end=DAY, receipts=receipts, events=[])
    persist(["A"], PREVIOUS, [receipt])
    assert table(NOW)["freshness"] == "missing"  # two sessions do not cover a research horizon
    ids = persist(["A"], min(required_dates(DAY, 90)), [receipt])
    assert table(NOW - timedelta(seconds=1))["availability"] == "missing"
    info = table(NOW)
    assert info["availability"] == "available" and info["freshness"] == "current"
    assert info["empty_result_is_valid"] and info["row_count"] == 0 and info["raw_result_ids"] == ids
    assert "us_corporate_action" not in gaps()["missing"]
    coverage = owner.compute_coverage(db, expected_trade_date=DAY)
    assert not read_market_action_interval(db, coverage=coverage, cutoff=NOW)["facts_usable"]
    coverage = replace(coverage, provider_diagnostics=({"resource": "nasdaq_listing_directory", "status": "source_dated"},))
    assert read_market_action_interval(db, coverage=coverage, cutoff=NOW)["coverage_status"] == "partial"
    persist(["B"], PREVIOUS, [receipt.model_copy(update={"url": receipt.url[:-1] + "B"})])
    result = read_market_action_interval(db, coverage=coverage, cutoff=NOW)
    assert result["facts_usable"] and result["expected_symbols"] == result["covered_symbols"] == 2
    assert result["empty_result_is_valid"]


def test_nasdaq_halt_xml_without_http_charset_preserves_utf8_receipt(monkeypatch):
    from app.us_market.providers import nasdaq
    from requests import Response

    xml = ('\ufeff<?xml version="1.0" encoding="UTF-8"?><rss xmlns:n="http://www.nasdaqtrader.com/">'
           '<channel><description>NASDAQ Trade Halts</description>'
           '<pubDate>Wed, 25 Nov 2026 15:22:48 GMT</pubDate><n:numItems>0</n:numItems></channel></rss>')
    response = Response()
    response._content = xml.encode("utf-8")
    response.encoding = "ISO-8859-1"
    monkeypatch.setattr(nasdaq, "provider_get", Mock(return_value=response))
    body = nasdaq.fetch_trade_halts(timeout_seconds=5)
    assert body.encode("utf-8") == response.content
    assert nasdaq.parse_trade_halts(body) == (datetime(2026, 11, 25, 15, 22, 48, tzinfo=timezone.utc), [])


def test_eod_halt_receipt_requires_full_regular_session_and_matching_venue(db, monkeypatch):
    from app.us_market.catalog_store import read_eod_halts, refresh_eod_halts
    from app.us_market.providers import nasdaq
    from datetime import timedelta
    from email.utils import format_datetime

    day = date(2026, 8, 28)
    pub = datetime(2026, 8, 28, 21, tzinfo=timezone.utc)
    def item(symbol, venue, start, resumed):
        fields = {"IssueSymbol": symbol, "Market": venue, "ReasonCode": "T12",
                  "HaltDate": "08/28/2026", "HaltTime": start, "ResumptionDate": "08/28/2026" if resumed else "",
                  "ResumptionTradeTime": resumed}
        return "<item>" + "".join(f"<n:{k}>{v}</n:{k}>" for k, v in fields.items()) + "</item>"
    body = ('<rss xmlns:n="http://www.nasdaqtrader.com/"><channel><description>NASDAQ Trade Halts</description>'
            f'<pubDate>{format_datetime(pub)}</pubDate><n:numItems>5</n:numItems>'
            + item("HALT", "NASDAQ", "09:29:00", "") + item("OTHER", "NYSE", "09:00:00", "")
            + item("LATE", "NASDAQ", "16:05:00", "") + item("BACK", "NASDAQ", "08:00:00", "09:15:00")
            + item("AMERICAN", "AMEX", "09:00:00", "")
            + '</channel></rss>')
    fetch = Mock(return_value=body)
    monkeypatch.setattr(nasdaq, "fetch_trade_halts", fetch)
    monkeypatch.setattr("app.us_market.catalog_store.utc_now", lambda: pub + timedelta(seconds=1))
    for symbol in ("HALT", "OTHER", "LATE", "BACK"):
        stock(db, symbol)
    stock(db, "AMERICAN", exchange="NYSE American")
    db.commit()
    result = refresh_eod_halts(db, day, now=pub, timeout_seconds=5)
    raw = db.get(RawFetchResult, result["raw_result_id"])
    cutoff = raw.fetched_at.replace(tzinfo=timezone.utc)
    assert read_eod_halts(db, day, cutoff - timedelta(microseconds=1))["status"] == "unverified"
    assert refresh_eod_halts(db, day, now=cutoff, timeout_seconds=5)["external_call_count"] == 0
    assert fetch.call_count == 1
    evidence = owner.publish_distribution(db, trade_date=day, now=cutoff)["coverage"]
    assert evidence["regular_session_halts"]["without_session_price"] == ["AMERICAN", "HALT"]
    assert evidence["halt_without_price_count"] == 2 and evidence["inventory_missing_count"] == 5
    assert evidence["price_status_accounted_count"] == 2 and not evidence["price_acquisition_complete"]


def test_preopen_cessation_requires_exact_dated_issuer_and_replays_raw(db, monkeypatch):
    from datetime import timedelta
    from app.us_market import catalog_store as store, provider_settings
    from app.us_market.providers import sec

    symbol, cik = "XTEST", "0001234567"
    stock(db, symbol, exchange="NYSE", cik=cik)
    db.commit()
    primary = "statement.htm"
    body = """<html xmlns:ix="urn:ix"><body>
        <ix:nonNumeric name="dei:EntityCentralIndexKey">0001234567</ix:nonNumeric>
        <ix:nonNumeric name="dei:DocumentType">8-K</ix:nonNumeric>
        <ix:nonNumeric name="dei:DocumentPeriodEndDate">October 23, 2026</ix:nonNumeric>
        <ix:nonNumeric name="dei:Security12bTitle">Common Stock</ix:nonNumeric>
        <ix:nonNumeric name="dei:TradingSymbol">XTEST</ix:nonNumeric>
        <ix:nonNumeric name="dei:SecurityExchangeName">NYSE</ix:nonNumeric>
        Item 3.01. The Company Common Stock ceased trading prior to the opening of the market on
        October 23, 2026 and will no longer be listed on NYSE.</body></html>"""
    url = "https://www.sec.gov/Archives/edgar/data/1234567/000123456726001234/statement.htm"
    assert sec.parse_preopen_cessation(body, DAY, url=url)
    assert not sec.parse_preopen_cessation(body, PREVIOUS, url=url)
    assert not sec.parse_preopen_cessation(body, DAY, url=url.replace("1234567/", "888/"))
    for invalid in ("expects to cease trading", "has not ceased trading", "may cease trading"):
        assert not sec.parse_preopen_cessation(body.replace("ceased trading", invalid), DAY, url=url)
    recent = dict(form=["25-NSE", "8-K"], accessionNumber=["0001234567-26-001235", "0001234567-26-001234"],
                  filingDate=[str(DAY)] * 2, reportDate=["", str(DAY)], primaryDocument=["doc.xml", primary])
    submission = dict(cik=cik, tickers=[symbol], exchanges=["NYSE"], filings={"recent": recent})
    index = Mock(return_value=(submission, sec.SEC_SUBMISSIONS_URL_TEMPLATE.format(cik=cik)))
    document = Mock(return_value=body.encode())
    monkeypatch.setattr(sec, "fetch_sec_submissions_payload", index)
    monkeypatch.setattr(sec, "_archive_xml", document)
    monkeypatch.setattr(store, "utc_now", lambda: NOW)
    monkeypatch.setattr(provider_settings, "_require_sec_user_agent", lambda: "test-agent")
    gap = {"symbol": symbol, "dates": [str(DAY)], "source_window_checked": False, "status": "partial"}

    def acquire():
        return store.refresh_eod_cessations(db, DAY, attempts=[gap], halts={}, now=NOW, timeout_seconds=5)

    assert acquire()["external_call_count"] == 0
    gap["source_window_checked"] = True
    recent["form"][0] = "S-8"
    assert not acquire()["verified"] and not document.called
    recent["form"][0] = "25-NSE"
    document.return_value = body.replace("NYSE", "NASDAQ").encode()
    assert not acquire()["verified"]
    document.return_value = body.encode()
    result = acquire()
    assert result["verified"] == [symbol] and result["external_call_count"] == 2
    assert acquire()["external_call_count"] == 0
    assert not store.read_eod_cessations(db, DAY, NOW - timedelta(microseconds=1))
    assert not store.read_eod_cessations(db, PREVIOUS, NOW)
    known = store.read_eod_cessations(db, DAY, NOW)
    coverage = owner.compute_coverage(db, expected_trade_date=DAY, available_at=NOW)
    assert symbol in coverage.stale_symbols | coverage.missing_symbols
    assert symbol not in coverage.unresolved_symbols
    assert coverage.detail()["collection_dispositions"][symbol]["reason"] == "SEC_PREOPEN_TRADING_CESSATION"
    assert not store.eod_collection_dispositions(coverage.members, set(), {}, known)
    wrong = {symbol: {**known[symbol], "venue": "NASDAQ"}}
    assert not store.eod_collection_dispositions(coverage.members, {symbol}, {}, wrong)
    evidence = owner.publish_distribution(db, trade_date=DAY, now=NOW)["coverage"]
    assert evidence["cessation_without_price_count"] == 1
    assert evidence["halt_without_price_count"] == 0
    assert evidence["preopen_cessations"][symbol] == known[symbol]
    assert evidence["inventory_current_count"] == len(coverage.current_symbols)
    assert evidence["price_status_accounted_count"] == evidence["inventory_current_count"] + 1
    if len(coverage.members) == 1:
        assert evidence["no_trade_count"] == 0
    db.get(RawFetchResult, known[symbol]["raw_result_id"]).raw_text += "modified"
    db.commit()
    assert symbol in owner.compute_coverage(db, expected_trade_date=DAY, available_at=NOW).unresolved_symbols


def test_finra_reuses_only_matching_committed_file_count_and_hash(db):
    import json
    from app.jobs import eod_coverage as jobs
    from app.db.models import JobRun, USShortVolumeDaily

    release = datetime.combine(DAY, time(18), US_MARKET_TIMEZONE)
    assert jobs._us_finra_file_state(db, DAY, release.replace(hour=17))["status"] == "not_yet_due"
    receipt = {"status": "success", "fetched_count": 2, "raw_payload_hash": "a" * 64}
    db.add(JobRun(job_type=jobs.MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE, target="US:full_market_stock_universe",
        status="success", result_json=json.dumps({"trade_date": DAY.isoformat(), "finra_short_volume": receipt})))
    for symbol in ("ONE", "TWO"):
        assert jobs._us_finra_file_state(db, DAY, release)["status"] == "due"
        db.add(USShortVolumeDaily(provider="finra", trade_date=DAY, symbol=symbol, raw_payload_hash="a" * 64))
        db.commit()
    assert jobs._us_finra_file_state(db, DAY, release)["external_call_count"] == 0


def test_grouped_job_wont_replay_forbidden_or_unknown_date(db, monkeypatch):
    import json
    from app.db.models import JobRun
    from app.jobs import eod_coverage as jobs
    monkeypatch.setattr(jobs.settings, "massive_api_key", "test")
    monkeypatch.setattr(jobs.settings, "alpaca_api_key_id", "")
    from app.jobs.job_types import MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE
    db.add(JobRun(job_type=MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE,
        target="US:full_market_stock_universe", status="failed",
        request_json=json.dumps({"grouped_daily": True, "expected_trade_date": DAY.isoformat()}),
        result_json=json.dumps({"reason": "MASSIVE_NOT_ENTITLED", "external_call_count": 1}),
        started_at=datetime(2026,10,24,12,tzinfo=timezone.utc)))
    db.commit()
    acquire = Mock(side_effect=AssertionError("no retry"))
    monkeypatch.setattr(owner, "refresh_grouped_daily", acquire)
    def tracked(job_id, worker):
        with pytest.raises(jobs.job_service.JobExecutionError) as caught:
            worker(db, Mock())
        assert caught.value.result["external_call_count"] == 0
    monkeypatch.setattr(jobs.job_service, "run_tracked_job", tracked)
    jobs.run_eod_coverage_reconcile_job(999, "US", True, DAY, 250, 60, 0, 1, 60, True)
    assert acquire.call_count == 0


def test_grouped_request_rejects_tw_or_read_only():
    from app.market_data.eod_coverage_schemas import EODCoverageReconcileRequest
    from pydantic import ValidationError
    for args in ({"market": "TW"}, {"market": "US", "repair": False}):
        with pytest.raises(ValidationError):
            EODCoverageReconcileRequest(grouped_daily=True, **args)


def test_receipted_batch_omissions_use_instrument_gateway_and_reuse_checked_windows(db, monkeypatch):
    import json
    from app.jobs import eod_coverage as jobs
    from app.db.models import JobRun

    gaps = [{"symbol": "TEST", "date": d.isoformat(), "reason": "ALPACA_NO_DAILY_BAR_IN_RESPONSE",
             "raw_result_ids": [9]} for d in (PREVIOUS, DAY)]
    gaps.append({"symbol": "NO_PROOF", "date": DAY.isoformat(), "http_status": 429})
    check = Mock(return_value={"status": "partial", "projection": {}, "external_call_count": 1,
        "raw_result_ids": [10], "provider_health": [{"provider": "yahoo", "detail_code": "EXPECTED_SESSION_NOT_OBSERVED"}]})
    monkeypatch.setattr(owner, "refresh_symbol", check)
    result = jobs._repair_us_batch_omissions(db, 90, DAY, gaps, NOW, None)
    check.assert_called_once_with(db, symbol="TEST", expected_trade_date=DAY, require_comparison=True,
                                  excluded_providers=("alpaca",))
    assert result[0]["source_window_checked"] and result[0]["raw_result_ids"] == [10]
    row = JobRun(job_type=jobs.MARKET_EOD_COVERAGE_RECONCILE_JOB_TYPE, target="US:full_market_stock_universe",
        status="success", started_at=NOW, result_json=json.dumps({"trade_date": DAY.isoformat(), "instrument_fallback": result}))
    db.add(row)
    db.commit()
    original = row.id
    replay = jobs._repair_us_batch_omissions(db, 91, DAY, gaps, NOW, None)
    assert check.call_count == 1 and replay[0]["evidence_job_id"] == original and replay[0]["external_call_count"] == 0

    jobs._repair_us_batch_omissions(db, 92, DAY, [gaps[0]], NOW, None)
    assert check.call_args.kwargs["excluded_providers"] == ()


def test_uncertain_commit_without_rows_stays_unknown(db, monkeypatch):
    from app.utils.owner_checkpoint import OwnerOutcomeUnknown
    stock(db, "A"); db.commit()
    acquisition, fetch = executor(payload())
    monkeypatch.setattr(db, "commit", Mock(side_effect=OSError("unacknowledged")))
    with pytest.raises(OwnerOutcomeUnknown):
        owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert fetch.call_count == 1 and db.query(USDailyPrice).count() == 0


def test_commit_ack_lost_reconciles_without_refetch(db, monkeypatch):
    stock(db, "A"); db.commit()
    acquisition, fetch = executor(payload())
    original = db.commit
    def lost_ack():
        original()
        raise OSError("commit acknowledgement lost")
    monkeypatch.setattr(db, "commit", lost_ack)
    result = owner.refresh_grouped_daily(db, trade_date=DAY, now=NOW, acquisition=acquisition)
    assert result["reconciliation"] == "committed" and fetch.call_count == 1
    assert db.query(USDailyPrice).count() == 1


def test_0092_to_0093_isolated_sqlite_preserves_legacy_rows(tmp_path):
    url = f"sqlite:///{(tmp_path / 'g1-volume.db').as_posix()}"
    config = create_alembic_config(url)
    engine = create_engine(url)
    # Isolate the requested 0092 -> 0093 boundary. The pre-existing baseline
    # uses current metadata and 0092 re-creates its already-present job index,
    # so an empty -> head chain has an unrelated duplicate-index failure.
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE us_daily_price DROP COLUMN trade_volume_decimal"))
    command.stamp(config, "20261009_0092")
    with engine.begin() as connection:
        assert "trade_volume_decimal" not in {c["name"] for c in inspect(connection).get_columns("us_daily_price")}
        connection.execute(text("INSERT INTO us_daily_price(provider,symbol,trade_date,currency,trade_volume,fetched_at,created_at,updated_at) VALUES ('fixture','A','2026-10-23','USD',123,'2026-10-24','2026-10-24','2026-10-24')"))
    command.upgrade(config, "20261025_0093")
    with engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "20261025_0093"
        assert connection.execute(text("SELECT trade_volume,trade_volume_decimal FROM us_daily_price")).one() == (123, None)
        connection.execute(text("UPDATE us_daily_price SET trade_volume=NULL,trade_volume_decimal='123.125'"))
    with pytest.raises(RuntimeError, match="retention plan"):
        command.downgrade(config, "20261009_0092")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT trade_volume_decimal FROM us_daily_price")).scalar_one() == "123.125"
    engine.dispose()


@pytest.mark.parametrize("change", [None, "universe", "date", "qualification"])
def test_materialized_snapshot_lifecycle_on_normal_coverage_reconcile(db, change):
    from dataclasses import replace
    from app.db.eod_checkpoint import persist_eod_coverage
    stock(db, "A"); profile(db, "A"); db.commit()
    for day in (PREVIOUS, DAY):
        acquisition, _ = executor(payload(day))
        owner.refresh_grouped_daily(db, trade_date=day, now=NOW, acquisition=acquisition)
    owner.publish_distribution(db, now=NOW)
    original = read_us_sector_distribution(db, now=NOW)
    coverage = owner.compute_coverage(db, expected_trade_date=DAY)
    query_time = NOW
    if change == "universe":
        stock(db, "B"); db.commit()
        coverage = owner.compute_coverage(db, expected_trade_date=DAY)
    elif change == "date":
        coverage = owner.compute_coverage(db, expected_trade_date=date(2026, 10, 26))
        query_time = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
    elif change == "qualification":
        coverage = replace(coverage, current_symbols=frozenset(), missing_symbols=frozenset({"A"}))
    persist_eod_coverage(db, coverage)
    actual = read_us_sector_distribution(db, now=query_time)
    if change is None:
        assert actual == original
    else:
        assert actual.status == "unavailable" and actual.as_of is None
        assert "US_EOD_SNAPSHOT_NOT_MATERIALIZED" in actual.limitations
