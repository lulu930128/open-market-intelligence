"""Official profile refresh reuses parser persistence and daily JobRun owners."""
from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest

from app.db.models import RawFetchResult, SourceRegistry, StockMaster, StockProfile
from app.jobs import taiwan_fundamental_scheduler as scheduler
from app.market.taiwan_fundamental_snapshot_refresh import refresh_taiwan_fundamental_snapshot
from app.pipelines.parse_pipeline import parse_twse_company_profile_raw_result, parse_tpex_company_profile_raw_result
from app.scripts.seed_sources import DEFAULT_SOURCES
from app.pipelines.parse_pipeline import parse_tpex_listing_raw_result
from app.utils.hash import sha256_text
from app.stocks import bootstrap
from test_tw_price_map_screening import sessions


def listing_row(**changes):
    return {"SecuritiesCompanyCode": "6884", "CompanyAbbreviation": "海柏特",
            "DateOfListing": "20251217", "Date": "1151207", **changes}


def listing_raw(source, rows):
    body = json.dumps(rows, ensure_ascii=False)
    return RawFetchResult(source_id=source.id, raw_text=body, content_hash=sha256_text(body),
                          url=source.endpoint_url, status_code=200, fetched_at=datetime.now(timezone.utc))


def check_tpex_listing_boundary(db):
    from app.market.backfill import _historical_listing_boundary
    from app.market.tw_company_profile import read_taiwan_company_profile, project_taiwan_company_profile
    from types import SimpleNamespace

    now = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)
    def source(parser):
        values = next(v for v in DEFAULT_SOURCES if v["parser_type"] == parser)
        row = db.query(SourceRegistry).filter_by(source_name=values["source_name"]).one_or_none()
        if row is None:
            row = SourceRegistry(**values)
            db.add(row)
            db.flush()
        return row

    directory, supplemental = source("tpex_company_profile"), source("tpex_company_listing")
    base = RawFetchResult(source_id=directory.id, fetched_at=now - timedelta(days=1),
                          content_hash="directory", parser_version="tpex_company_profile.v1")
    db.add(base)
    db.flush()
    db.add(StockProfile(stock_id="6884", company_name="海柏特", short_name="海柏特", market="TPEX",
                        source_id=directory.id, raw_result_id=base.id, report_date=date(2026, 12, 7)))
    raw = listing_raw(supplemental, [listing_row()])
    raw.fetched_at = now
    db.add(raw)
    db.flush()
    instrument = SimpleNamespace(symbol="6884", venue="TPEX")

    def read(at):
        return _historical_listing_boundary(db, instrument=instrument, cutoff=at)

    assert read(now) is None
    parse_tpex_listing_raw_result(db, raw.id)
    assert read(now - timedelta(microseconds=1)) is None
    assert read(now)["listed_date"] == "2025-12-17"
    assert read(now)["raw_result_id"] == raw.id
    company = read_taiwan_company_profile(db, "6884", cutoff=now)
    fields = project_taiwan_company_profile(None, company)
    assert fields["listing_source"]["raw_result_id"] == raw.id
    assert fields["raw_result_id"] == base.id
    from app.stocks.service import get_stock_profile, list_stock_profiles
    detail = get_stock_profile(db, "6884")
    item = next(p for p in list_stock_profiles(db, market="TPEX", limit=1000) if p.stock_id == "6884")
    assert detail.listed_date == item.listed_date == date(2025, 12, 17)
    assert detail.listing_source == item.listing_source == fields["listing_source"]
    assert not db.dirty
    assert db.query(StockProfile).filter_by(stock_id="6884").one().listed_date is None
    instrument.venue = "TWSE"
    assert read(now) is None
    instrument.venue = "TPEX"
    newer = listing_raw(supplemental, [listing_row(CompanyAbbreviation="不同公司")])
    newer.fetched_at = now + timedelta(seconds=1)
    db.add(newer)
    db.flush()
    parse_tpex_listing_raw_result(db, newer.id)
    assert read(now + timedelta(seconds=1)) is None
    assert read(now)["raw_result_id"] == raw.id


def test_tpex_listing_date_keeps_both_receipts(sessions):
    with sessions() as db:
        check_tpex_listing_boundary(db)


@pytest.mark.parametrize("rows", [[], [listing_row(), listing_row()],
    [listing_row(DateOfListing="20270201")], [listing_row(DateOfListing="1141217")],
    [listing_row(DateOfListing="20230229")], [listing_row(Date="1151302")]])
def test_bad_tpex_listing_never_publishes(sessions, rows):
    with sessions() as db:
        source = SourceRegistry(**next(v for v in DEFAULT_SOURCES if v["parser_type"] == "tpex_company_listing"))
        db.add(source)
        db.flush()
        raw = listing_raw(source, rows)
        db.add(raw)
        db.flush()
        with pytest.raises(ValueError):
            parse_tpex_listing_raw_result(db, raw.id)
        assert raw.parser_version is None


@pytest.mark.parametrize("parse_failure", [False, True])
def test_registered_refresh_parses_master_and_rereads_lineage(sessions, monkeypatch, parse_failure):
    monkeypatch.setattr("app.market.tw_etf.refresh_etf_listing_catalog", lambda *a, **kw: {
        "TWSE": {"status": "success"}, "TPEX": {"status": "success"}})
    monkeypatch.setattr(bootstrap, "refresh_taiwan_delistings", lambda **_: {
        "TWSE": {"status": "success"}, "TPEX": {"status": "success"}})
    day = datetime.now(timezone.utc).astimezone(bootstrap.TAIWAN_TZ).date()
    calls = []
    def refresh(db, source_id):
        source = db.get(SourceRegistry, source_id)
        calls.append(source.source_name)
        if source.parser_type == "tpex_company_listing":
            raw = listing_raw(source, [listing_row(Date="1100101", DateOfListing="20190320")])
            db.add(raw)
            db.flush()
            result = parse_tpex_listing_raw_result(db, raw.id)
            return {**result, "fetch_status": "success", "parse_status": result["status"]}
        if source.parser_type == "twse_company_profile" and parse_failure:
            return {"fetch_status": "success", "parse_status": "error", "error_message": "bad profile"}
        symbol = "5236" if source.parser_type == "twse_company_profile" else str(6000 + source_id)
        body = ([{"公司代號": symbol, "公司名稱": "Fixture", "出表日期": "1151106"}]
                if source.parser_type == "twse_company_profile" else {"date": "20261106", "data": [[symbol, "Fixture"]]})
        raw = RawFetchResult(source_id=source_id, raw_text=json.dumps(body),
            fetched_at=datetime.now(timezone.utc), content_hash="fixture", parser_version=None)
        db.add(raw); db.commit()
        parser = parse_twse_company_profile_raw_result if source.parser_type == "twse_company_profile" else parse_tpex_company_profile_raw_result
        result = parser(db, raw.id)
        assert raw.parser_version == source.parser_type + ".v1"
        return {**result, "fetch_status": "success", "parse_status": result["status"]}
    monkeypatch.setattr(bootstrap, "refresh_source", refresh)
    with sessions() as db:
        for value in DEFAULT_SOURCES:
            if value["category"] == "company_profile":
                db.add(SourceRegistry(**value))
        db.add(StockMaster(stock_id="5236", market="TPEX", instrument_type="stock"))
        db.commit()
        result = refresh_taiwan_fundamental_snapshot(db, category="company_profile", dataset="stock_profile",
            expected_key=day.isoformat(), completion_target="market:" + day.isoformat())
        assert len(calls) == 4
        assert result["status"] == ("partial" if parse_failure else "completed")
        assert result["coverage"]["current_source_count"] == (3 if parse_failure else 4)
        assert result["coverage"]["basis"] == "successful_parsed_receipt_acquisition_date"
        assert db.query(StockMaster).filter_by(stock_id="5236").one().market == ("TPEX" if parse_failure else "TWSE")
        if not parse_failure:
            assert db.query(StockProfile).filter_by(market="TPEX").first().report_date == date(2026, 11, 6)
            repeat = bootstrap.refresh_stock_master_profiles(db, expected_date=day)
            assert repeat["coverage"]["complete"] and len(calls) == 4


def test_disabled_profile_source_stays_partial_without_fetch(sessions, monkeypatch):
    monkeypatch.setattr("app.market.tw_etf.refresh_etf_listing_catalog", lambda *a, **kw: {
        "TWSE": {"status": "error"}, "TPEX": {"status": "error"}})
    refresh = Mock(side_effect=AssertionError("disabled source IO"))
    monkeypatch.setattr(bootstrap, "refresh_source", refresh)
    with sessions() as db:
        for value in DEFAULT_SOURCES:
            if value["category"] == "company_profile":
                db.add(SourceRegistry(**{**value, "enabled": False}))
        db.commit()
        result = bootstrap.refresh_stock_master_profiles(db, expected_date=date(2026, 9, 1))
    assert not result["coverage"]["complete"] and not refresh.called


@pytest.mark.parametrize("parser_type,parser", [
    ("twse_company_profile", parse_twse_company_profile_raw_result),
    ("tpex_company_profile", parse_tpex_company_profile_raw_result),
])
def test_invalid_profile_receipt_is_not_marked_parsed(sessions, parser_type, parser):
    with sessions() as db:
        source = SourceRegistry(**next(value for value in DEFAULT_SOURCES if value["parser_type"] == parser_type))
        db.add(source)
        db.flush()
        raw = RawFetchResult(source_id=source.id, raw_text='{"data": []}',
            fetched_at=datetime.now(timezone.utc), content_hash="empty", parser_version=None)
        db.add(raw)
        db.commit()
        with pytest.raises(ValueError):
            parser(db, raw.id)
        db.rollback()
        assert db.get(RawFetchResult, raw.id).parser_version is None
        assert db.query(StockProfile).count() == 0


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 11, 9, 8, 4, tzinfo=bootstrap.TAIWAN_TZ), False),
    (datetime(2026, 11, 9, 8, 5, tzinfo=bootstrap.TAIWAN_TZ), True),
    (datetime(2026, 11, 9, 16, 0, tzinfo=bootstrap.TAIWAN_TZ), True),
    (datetime(2026, 11, 8, 16, 0, tzinfo=bootstrap.TAIWAN_TZ), False),
])
def test_profile_startup_catchup_respects_day_and_window(monkeypatch, now, expected):
    clock = Mock(); clock.now.return_value = now
    monkeypatch.setattr(scheduler, "datetime", clock)
    enqueue = Mock()
    monkeypatch.setattr(scheduler, "_enqueue_snapshot", enqueue)
    scheduler.enqueue_taiwan_company_profile_refresh()
    assert enqueue.called is expected
    if expected:
        assert enqueue.call_args.kwargs["expected_key"] == "2026-11-09"
        assert enqueue.call_args.kwargs["category"] == "company_profile"
