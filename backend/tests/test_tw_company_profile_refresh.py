"""Official profile refresh reuses parser persistence and daily JobRun owners."""
from datetime import date, datetime, timezone
import json
from unittest.mock import Mock

import pytest

from app.db.models import RawFetchResult, SourceRegistry, StockMaster, StockProfile
from app.jobs import taiwan_fundamental_scheduler as scheduler
from app.market.taiwan_fundamental_snapshot_refresh import refresh_taiwan_fundamental_snapshot
from app.pipelines.parse_pipeline import parse_twse_company_profile_raw_result, parse_tpex_company_profile_raw_result
from app.scripts.seed_sources import DEFAULT_SOURCES
from app.stocks import bootstrap
from test_tw_price_map_screening import sessions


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
        assert len(calls) == 3
        assert result["status"] == ("partial" if parse_failure else "completed")
        assert result["coverage"]["current_source_count"] == (2 if parse_failure else 3)
        assert result["coverage"]["basis"] == "successful_parsed_receipt_acquisition_date"
        assert db.query(StockMaster).filter_by(stock_id="5236").one().market == ("TPEX" if parse_failure else "TWSE")
        if not parse_failure:
            assert db.query(StockProfile).filter_by(market="TPEX").first().report_date == date(2026, 11, 6)
            repeat = bootstrap.refresh_stock_master_profiles(db, expected_date=day)
            assert repeat["coverage"]["complete"] and len(calls) == 3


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
