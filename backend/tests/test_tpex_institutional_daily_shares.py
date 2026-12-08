from datetime import date, timedelta
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from requests import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.connectors import http_bundle_connector
from app.db.models import Base, InstitutionalTradeDaily, JobRun, MarketDailyPrice, RawFetchResult, SourceRegistry, StockMaster
from app.jobs import backfill_tasks, service, tw_fixed_research
from app.market.daily_metrics_backfill import ensure_stock_daily_metrics
from app.parsers.tpex_institutional_trade import TPEX_DAILY_SHARES_VERSION
from app.pipelines.parse_pipeline import parse_tpex_institutional_trade_raw_result
from app.scripts.seed_sources import DEFAULT_SOURCES


FIRST = date(2026, 11, 23)
DAYS = [FIRST + timedelta(days=i) for i in range(5)]


def raw_payload(name, day):
    iso = day.strftime("%Y%m%d")
    if name == "daily_trade_shares":
        fields = ["代號", "名稱", *(["買進股數", "賣出股數", "買賣超股數"] * 7), "三大法人買賣超股數合計"]
        amounts = ["7,000", "430,378", "-423,378", "0", "0", "0", "7,000", "430,378", "-423,378",
                   "0", "0", "0", "0", "0", "0", "50,045", "2,000", "48,045", "50,045", "2,000", "48,045", "-375,333"]
        return {"date": iso, "stat": "ok", "template": "/template/insti/dailyTrade",
                "tables": [{"fields": fields, "date": f"115/11/{day.day}", "totalCount": 1,
                            "data": [["3105", "穩懋", *amounts]]}]}
    ranked = [["1", "3105", "穩懋", "7", "430", "-423", "0", "0", "0"],
              ["2", "6543", "ranked only", "1", "0", "1", "0", "0", "0"]] if name == "foreign_sell" else []
    return {"date": iso, "stat": "ok", "tables": [{"fields": [], "data": ranked}]}


@pytest.fixture
def venue(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + (tmp_path / "venue.sqlite").as_posix())
    with engine.connect() as conn:
        assert conn.exec_driver_sql("pragma journal_mode=WAL").scalar_one() == "wal"
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    template = next(item for item in DEFAULT_SOURCES if item["parser_type"] == "tpex_institutional_trade")
    endpoints = json.loads(template["endpoint_url"])
    shares_url = endpoints.pop("daily_trade_shares")
    # Production source 9 was saved before the detail capability existed.
    with sessions() as db:
        db.add(SourceRegistry(**{**template, "id": 9, "endpoint_url": json.dumps(endpoints)}))
        db.add(StockMaster(stock_id="3105", stock_name="穩懋", market="TPEX"))
        for day in DAYS:
            db.add(MarketDailyPrice(source_id=9, stock_id="3105", trade_date=day, raw_result_id=1))
        db.commit()
        day = DAYS[1]
        legacy = {k: {"url": url.replace("{latest_market_trade_date_roc_yyy_mm_dd}", "115/11/24"),
                      "status_code": 200, "raw_text": json.dumps(raw_payload(k, day))} for k, url in endpoints.items()}
        raw = RawFetchResult(source_id=9, raw_text=json.dumps(legacy), status_code=200)
        db.add(raw)
        db.commit()
        legacy_id = raw.id
        parse_tpex_institutional_trade_raw_result(db, legacy_id)
        old = db.query(InstitutionalTradeDaily).filter_by(stock_id="3105").one()
        assert old.foreign_investor_net == -423000 and old.investment_trust_net is None

    calls = []
    def transport(url, **_):
        parsed = urlsplit(url)
        day = date(2026, 11, int(parse_qs(parsed.query)["date"][0].split("/")[-1]))
        configs = {**endpoints, "daily_trade_shares": shares_url}
        name = next(k for k, value in configs.items() if value.replace("{latest_market_trade_date_roc_yyy_mm_dd}", f"115/11/{day.day}") == url)
        calls.append((name, day))
        response = Response()
        response.url = url
        response.encoding = "utf-8"
        response.status_code = 200
        response.headers["Content-Type"] = "application/json;charset=UTF-8"
        response._content = json.dumps(raw_payload(name, day)).encode()
        return response
    monkeypatch.setattr(http_bundle_connector, "http_get", transport)
    try:
        yield sessions, legacy_id, calls
    finally:
        engine.dispose()


def test_five_dates_via_original_job_dedupe_wake_and_replay(venue, monkeypatch):
    sessions, legacy_id, calls = venue
    monkeypatch.setattr(service, "SessionLocal", sessions)
    wake_calls = []
    def wake(factory, *, stock_ids, trade_dates, now):
        with factory() as db:
            rows = db.query(InstitutionalTradeDaily).filter_by(stock_id="3105").all()
            assert len(rows) == 5 and all(row.investment_trust_net == 0 for row in rows)
        wake_calls.append((stock_ids, trade_dates))
        return 1
    monkeypatch.setattr(tw_fixed_research, "wake_after_institutional", wake)
    with sessions() as db:
        job = JobRun(job_type="market.stock_daily_metrics_history_backfill", target="3105", status="queued")
        db.add(job)
        db.commit()
        job_id = job.id
    backfill_tasks.run_stock_daily_metrics_history_job(job_id, "3105", DAYS[0], DAYS[-1], ["institutional_trade"], 0, True)
    with sessions() as db:
        job = db.get(JobRun, job_id)
        result = json.loads(job.result_json)
        assert job.status == "success" and result["status"] == "success", result
        assert all(entry["status"] == "qualified" and entry["received_at"] for entry in result["institutional_share_readback"])
        assert result["institutional_share_postcondition_met"]
        assert all(entry["trust_net_shares"] == 0 and entry["canonical_available_at"]
                   for entry in result["institutional_share_readback"])
        assert wake_calls == [(["3105"], DAYS)]
        assert len(calls) == len(set(calls)) == 35
        row = db.query(InstitutionalTradeDaily).filter_by(stock_id="3105", trade_date=DAYS[1]).one()
        assert (row.foreign_investor_net, row.dealer_net, row.total_institutional_net) == (-423378, 48045, -375333)
        assert db.get(RawFetchResult, row.raw_result_id).parser_version == TPEX_DAILY_SHARES_VERSION
        replay = ensure_stock_daily_metrics(db, "3105", DAYS[0], DAYS[-1], ["institutional_trade"], 0, True)
        assert replay["skipped_existing_count"] == 5 and len(calls) == 35
        with pytest.raises(ValueError, match="SUPERSEDES_REPLAY"):
            parse_tpex_institutional_trade_raw_result(db, legacy_id)
        assert db.get(InstitutionalTradeDaily, row.id).investment_trust_net == 0
        assert db.query(InstitutionalTradeDaily).filter_by(stock_id="6543", trade_date=DAYS[1]).one().investment_trust_net is None
        db.add(StockMaster(stock_id="6543", stock_name="ranked only", market="TPEX"))
        db.add(MarketDailyPrice(source_id=9, stock_id="6543", trade_date=DAYS[1], raw_result_id=1))
        other = JobRun(job_type=job.job_type, target="6543", status="queued")
        db.add(other)
        db.commit()
        other_id = other.id
    backfill_tasks.run_stock_daily_metrics_history_job(other_id, "6543", DAYS[1], DAYS[1], ["institutional_trade"], 0, True)
    with sessions() as db:
        incomplete = db.get(JobRun, other_id)
        result = json.loads(incomplete.result_json)
        assert incomplete.status == "error" and result["institutional_share_postcondition_met"] is False
        assert result["institutional_share_readback"][0]["reason"] == "TPEX_INSTITUTIONAL_EXACT_SYMBOL_NOT_VERIFIED"
        assert len(calls) == 35 and len(wake_calls) == 1


@pytest.mark.parametrize("case", ["http", "scope", "date", "units", "quantity", "net", "duplicate"])
def test_invalid_detail_cannot_overwrite_legacy_fields(venue, case):
    sessions, legacy_id, _ = venue
    with sessions() as db:
        bundle = json.loads(db.get(RawFetchResult, legacy_id).raw_text)
        detail = raw_payload("daily_trade_shares", DAYS[1])
        url = http_bundle_connector.TPEX_INSTITUTIONAL_SHARES_URL.format(date="115/11/24")
        table = detail["tables"][0]
        if case == "scope": url = url.replace("sect=EW", "sect=other")
        if case == "date": detail["date"] = "20261125"
        if case == "units": table["fields"][2] = "買進張數"
        if case == "quantity": table["data"][0][11] = "--"
        if case == "net": table["data"][0][-1] = "0"
        if case == "duplicate":
            table["data"].append(table["data"][0])
            table["totalCount"] = 2
        bundle["daily_trade_shares"] = {"url": url, "status_code": 503 if case == "http" else 200,
                                        "raw_text": json.dumps(detail)}
        raw = RawFetchResult(source_id=9, raw_text=json.dumps(bundle), status_code=200)
        db.add(raw)
        db.commit()
        with pytest.raises(ValueError, match="TPEX_INSTITUTIONAL_DAILY_SHARES"):
            parse_tpex_institutional_trade_raw_result(db, raw.id)
        row = db.query(InstitutionalTradeDaily).filter_by(stock_id="3105").one()
        assert row.raw_result_id == legacy_id and row.investment_trust_net is None
