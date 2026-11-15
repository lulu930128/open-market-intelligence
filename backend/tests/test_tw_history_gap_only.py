"""Exact historical repair scope through the original offline Raw/Canonical owner."""
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from app.db.models import (
    MarketDailyPrice, MarketDailyPriceLineage, RawFetchResult, SourceRegistry, StockMaster,
)
from app.jobs import tw_technical_input_readiness as readiness
from app.market import backfill
from app.market.price_map_snapshot_repository import read_input_revisions
from app.sources.defaults import TPEX_DAILY_QUOTES_SOURCE_NAME, TWSE_DAILY_TRADING_SOURCE_NAME
from test_tw_price_map_screening import sessions
from test_tw_corporate_required_scope import cache, write, provider


DAYS = tuple(date(2026, 8, day) for day in (17, 18, 19))
BASIS = date(2026, 9, 11)


@pytest.fixture(params=["TWSE", "TPEX"])
def official(sessions, monkeypatch, request):
    market = request.param
    source_name = TWSE_DAILY_TRADING_SOURCE_NAME if market == "TWSE" else TPEX_DAILY_QUOTES_SOURCE_NAME
    parser = "twse_stock_day_v1" if market == "TWSE" else "tpex_trading_stock_v1"
    with sessions() as db:
        source = SourceRegistry(source_name=source_name, source_type="official", category="market", reliability_level="official")
        db.add(source)
        db.flush()
        raw = RawFetchResult(source_id=source.id, fetched_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            url="https://www.twse.com.tw/fixture" if market == "TWSE" else "https://www.tpex.org.tw/fixture",
            method="GET", status_code=200, content_hash="original", parser_version=parser, raw_text="{}")
        db.add(raw)
        db.flush()
        db.add(StockMaster(stock_id="1102", stock_name="fixture", market=market, instrument_type="stock", is_active=True))
        middle = MarketDailyPrice(id=100, source_id=source.id, raw_result_id=raw.id,
            stock_id="1102", trade_date=DAYS[1], open_price=100, high_price=102, low_price=99,
            close_price=101, trade_volume=100000, trade_value=10000000, transaction_count=100)
        db.add(middle)
        db.flush()
        db.add(MarketDailyPriceLineage(daily_price_id=middle.id, raw_result_id=raw.id,
            evidence_kind="acquired", source_interval="1d", lineage_digest="original-lineage"))
        db.commit()
    calls = []
    body = [[f"115/08/{day.day:02}", "100000", "10000000", "100", "102", "99", "101", "0", "100"] for day in DAYS]
    def http(url, **kwargs):
        calls.append((url, kwargs))
        payload = {"stat": "OK", "data": body} if market == "TWSE" else {"stat": "ok", "tables": [{"data": body}]}
        return SimpleNamespace(text=json.dumps(payload), headers={"content-type": "application/json"}, status_code=200, ok=True)
    monkeypatch.setattr(backfill, "http_get", http)
    monkeypatch.setattr(backfill, "http_post", http)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: BASIS)
    return SimpleNamespace(sessions=sessions, calls=calls, body=body, market=market)


def identity(db):
    row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=DAYS[1]).one()
    lineage = db.query(MarketDailyPriceLineage).filter_by(daily_price_id=row.id).one_or_none()
    return row.id, row.raw_result_id, row.created_at, row.close_price, lineage.lineage_digest if lineage else None


def run_step(db):
    return readiness.execute_taiwan_historical_input_step(db, stock_id="1102", basis=BASIS,
        operation="daily_backfill", days=[DAYS[0].isoformat(), DAYS[2].isoformat()])


def test_exact_gap_repair_preserves_middle_identity_lineage_and_revision(official):
    with official.sessions() as db:
        before = identity(db)
        revision = read_input_revisions(db, ["1102"])["1102"]
        receipt = run_step(db)
        db.expire_all()
        assert identity(db) == before
        assert receipt["months"][0]["inserted_count"] == 2
        assert receipt["months"][0]["out_of_scope_count"] == 1
        assert receipt["months"][0]["preserved_count"] == 0
        assert read_input_revisions(db, ["1102"])["1102"] == revision + 2
        assert db.query(MarketDailyPrice).filter_by(stock_id="1102").count() == 3
        assert db.query(RawFetchResult).count() == 2
    assert len(official.calls) == 1


def test_replayed_gap_scope_keeps_valid_rows_and_revision(official):
    with official.sessions() as db:
        run_step(db)
        db.expire_all()
        before = [(r.id, r.raw_result_id, r.updated_at) for r in db.query(MarketDailyPrice).order_by(MarketDailyPrice.id)]
        revision = read_input_revisions(db, ["1102"])["1102"]
        receipt = run_step(db)
        db.expire_all()
        assert [(r.id, r.raw_result_id, r.updated_at) for r in db.query(MarketDailyPrice).order_by(MarketDailyPrice.id)] == before
        assert receipt["months"][0]["inserted_count"] == 0
        assert receipt["months"][0]["preserved_count"] == 2
        assert read_input_revisions(db, ["1102"])["1102"] == revision
        assert db.query(RawFetchResult).count() == 3  # Every actual acquisition keeps its receipt.
    assert len(official.calls) == 2


def test_missing_ohlc_stays_missing_and_bad_row_can_be_repaired(official):
    with official.sessions() as db:
        run_step(db)
        row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=DAYS[0]).one()
        row.open_price = None
        db.commit()
        receipt = run_step(db)
        db.expire_all()
        assert receipt["months"][0]["inserted_count"] == 1
        assert db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=DAYS[0]).one().open_price == 100
        # A genuine official '--' is retained as missing, never a fabricated bar.
        row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=DAYS[2]).one()
        row.close_price = None
        db.commit()
        official.body[2][3:7] = ["--"] * 4
        run_step(db)
        db.expire_all()
        row = db.query(MarketDailyPrice).filter_by(stock_id="1102", trade_date=DAYS[2]).one()
        assert row.close_price is None and row.open_price is None


@pytest.mark.parametrize("dates,skip", [
    ((), False), ((DAYS[0], DAYS[0]), False), (("2026-08-17",), False),
    ((DAYS[0], date(2026, 9, 1)), False), (DAYS, True),
])
@pytest.mark.parametrize("owner", [backfill.backfill_twse_stock_day, backfill.backfill_tpex_trading_stock])
def test_invalid_gap_scope_is_rejected_before_io(owner, dates, skip):
    with pytest.raises(ValueError, match="exact single-month"):
        owner(db=object(), stock_id="1102", start_date=DAYS[0], end_date=DAYS[-1],
              repair_dates=dates, skip_existing_months=skip)


def test_explicit_range_backfill_keeps_its_correction_semantics(official):
    owner = backfill.backfill_twse_stock_day if official.market == "TWSE" else backfill.backfill_tpex_trading_stock
    with official.sessions() as db:
        before = identity(db)
        receipt = owner(db, "1102", DAYS[0], DAYS[-1], sleep_seconds=0)
        db.expire_all()
        assert identity(db) != before
        assert receipt["months"][0]["inserted_count"] == 3
        assert "repair_dates" not in receipt["months"][0]


@pytest.mark.parametrize("cross_month", [False, True])
def test_cold_gap_job_to_real_daily_weekly_snapshots_and_mid_swing_no_setup(sessions, cache, monkeypatch, cross_month, record_property):
    """Real numerical/research owners; synthetic official OHLC/event evidence only."""
    from unittest.mock import Mock
    from app.db.models import JobRun, TaiwanPriceMapSnapshot
    from app.jobs import service as jobs, taiwan_historical_input_repair as repair
    from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
    from app.market import tw_corporate_events as events
    from app.market.trading_calendar import previous_taiwan_trading_day, TAIWAN_TZ
    from app.research.stock_nomination import StockNomination, create_nominations, _mid_swing_research_coverage
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from test_research_trade_journal import migration

    with sessions.kw["bind"].begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration().upgrade()

    now = datetime(2026, 9, 14, 10, tzinfo=TAIWAN_TZ)
    receipt_time = now - timedelta(minutes=5)
    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return receipt_time.astimezone(tz) if tz else receipt_time.replace(tzinfo=None)
    monkeypatch.setattr(backfill, "datetime", ReceiptClock)
    class ReadClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr("app.market.tw_bar_service.datetime", ReadClock)
    monkeypatch.setattr("app.market.technical_evidence.datetime", ReadClock)
    monkeypatch.setattr(readiness, "datetime", ReadClock)
    monkeypatch.setattr(backfill, "expected_daily_price_date", lambda: BASIS)
    write(cache, {key: provider(end=BASIS, fetched_at=receipt_time.isoformat(), coverage_start="2024-01-01")
                  for key in events.HISTORY_PROVIDER_KEYS})
    required_from = readiness.mid_swing_history_requirement(BASIS)["from_date"]
    days = [BASIS]
    while days[-1] > required_from:
        days.append(previous_taiwan_trading_day(days[-1], include_value=False))
    gaps = {date(2026, 6, 3), date(2026, 6, 5), DAYS[2]} if cross_month else {DAYS[0], DAYS[2]}
    with sessions() as db:
        source = SourceRegistry(source_name=TWSE_DAILY_TRADING_SOURCE_NAME, source_type="official",
            category="market", reliability_level="official")
        db.add(source); db.flush()
        raw = RawFetchResult(source_id=source.id, fetched_at=receipt_time.astimezone(timezone.utc),
            url=backfill.TWSE_STOCK_DAY_URL, status_code=200, content_hash="cold-original",
            parser_version="twse_stock_day_v1", raw_text="{}")
        db.add(raw); db.flush()
        db.add(StockMaster(stock_id="1102", market="TWSE", instrument_type="stock", is_active=True))
        for day in days:
            if day not in gaps:
                db.add(MarketDailyPrice(source_id=source.id, raw_result_id=raw.id, stock_id="1102", trade_date=day,
                    open_price=100, high_price=102, low_price=99, close_price=100,
                    trade_volume=100000, trade_value=10000000, transaction_count=100))
        db.commit()
    def produce():
        return produce_taiwan_price_map_snapshots(session_factory=sessions, clock=lambda: now,
            stock_ids=("1102",), timeframes=("daily", "weekly"), batch_size=2,
            time_budget_seconds=45, allow_historical_repair=False)
    first = produce()
    assert first["publication_status_counts"] == {"partial": 2}
    unchanged = produce()
    assert unchanged["attempted"] == 0  # Unresolved history is not a timed retry.
    calls = []
    def http(url, **kwargs):
        from urllib.parse import parse_qs, urlparse
        calls.append(url)
        month = int(parse_qs(urlparse(url).query)["date"][0][4:6])
        return SimpleNamespace(text=json.dumps({"stat": "OK", "data": [
            [f"115/{day.month:02}/{day.day:02}", "100000", "10000000", "100", "102", "99", "100", "0", "100"]
            for day in days if day.month == month and day.year == 2026]}), headers={"content-type": "application/json"}, status_code=200, ok=True)
    monkeypatch.setattr(backfill, "http_get", http)
    monkeypatch.setattr(readiness, "refresh_taiwan_instrument_event_history", lambda **kw: {"status": "unresolved"})
    monkeypatch.setattr(jobs, "submit_job_task", Mock())
    ids = []
    for _ in range(5 if cross_month else 3):
        with sessions() as db:
            admitted = repair.admit_taiwan_historical_input_repair(db, stock_id="1102", basis=BASIS,
                input_revision=read_input_revisions(db, ["1102"])["1102"], now=now, repair_scope="mid_swing",
                operation_budget=2 if cross_month else 1)
            assert admitted["submitted"], admitted
            ids.append(admitted["job_id"])
            jobs.start_job(db, ids[-1])
            result = repair.repair_taiwan_historical_input_job_step(db, ids[-1], clock=lambda: now)
            jobs.complete_job(db, ids[-1], result=result)
        if result["status"] == "repaired":
            break
    assert len(set(ids)) == 1 and result["status"] == "repaired", {
        "after": {key: result["after"].get(key) for key in
                  ("coverage_status", "technical_decision_usable", "weekly_decision_usable",
                   "technical_reasons", "day_state_reason_counts")},
        "remaining": result["remaining"], "next_action": result.get("next_action")}
    assert len(calls) == (2 if cross_month else 1)
    published = produce()
    with sessions() as db:
        details = {r.timeframe: {k: json.loads(r.payload_json).get(k) for k in
                    ("missing", "technical", "structure_input_usable", "corporate_action")}
                   for r in db.query(TaiwanPriceMapSnapshot)}
    assert published["publication_status_counts"] == {"ready": 2}, details
    from app.market.tw_price_map_screening import build_tw_price_map_screening_snapshot
    with sessions() as db:
        for frame in ("daily", "weekly"):
            scanner = build_tw_price_map_screening_snapshot(db, generated_at=now, parameters={
                "timeframe": frame, "lane": "completed_daily", "universe": {"stock_ids": ["1102"]}})
            assert scanner["coverage"]["current_structure_symbols"] == 1, scanner
            assert scanner["status"] == "ready" and scanner["decision_usable"], scanner
            assert scanner["cache_policy"] == "cache_only_no_refresh_no_build"
    with sessions() as db:
        snapshots = {r.timeframe: (r.claim_token, r.payload_json, r.published_at, r.input_revision)
                     for r in db.query(TaiwanPriceMapSnapshot)}
        assert db.query(JobRun).count() == 1
        assert all(v[3] == read_input_revisions(db, ["1102"])["1102"] for v in snapshots.values())
    with sessions() as db:
        research = create_nominations(db, StockNomination(stock_ids=("1102",), direction="both",
            strategy_profile="mid_swing", horizon_sessions=20, risk={"risk_budget_twd": "12000"},
            as_of_trade_date=BASIS, requested_at=now), automatic=True)
        coverage = _mid_swing_research_coverage(research["scenarios"], ("1102",))
        assert coverage["complete"] and coverage["stock_outcomes"] == {"1102": "valid_no_setup"}, coverage
        record_property("cold_path_receipt", json.dumps({"fixture_only": True,
            "cross_month": cross_month, "job_ids": ids, "provider_calls": calls,
            "repair": result, "publication": published, "scanner": scanner, "research_coverage": coverage}, default=str))
    assert produce()["attempted"] == 0
    with sessions() as db:
        assert snapshots == {r.timeframe: (r.claim_token, r.payload_json, r.published_at, r.input_revision)
                             for r in db.query(TaiwanPriceMapSnapshot)}


@pytest.mark.parametrize("qualification", ["verified", "missing_lineage", "future_receipt"])
def test_mid_swing_planner_excludes_only_verified_prelisting_dates(official, monkeypatch, qualification):
    from app.db.models import StockProfile
    from app.market import tw_corporate_events as events
    monkeypatch.setattr(events, "read_taiwan_corporate_event_cache", lambda **kw: events._empty_cache())
    with official.sessions() as db:
        raw = db.query(RawFetchResult).one()
        raw.content_hash = "profile-fixture" if qualification != "missing_lineage" else None
        if qualification == "future_receipt":
            raw.fetched_at = datetime.now(timezone.utc) + timedelta(days=2)
        db.add(StockProfile(stock_id="1102", market=official.market, source_id=raw.source_id,
            raw_result_id=raw.id, listed_date=DAYS[1]))
        db.commit()
        value = readiness.read_taiwan_historical_repair_input(db, stock_id="1102", to_date=BASIS, repair_scope="mid_swing")
        plan = readiness.plan_taiwan_historical_input_repair(value, to_date=BASIS)
        dates = sorted(plan["dates"])
        assert dates and not value["weekly_decision_usable"]
        if qualification == "verified":
            assert min(dates) >= DAYS[1].isoformat()
            assert DAYS[2].isoformat() in dates  # Post-IPO true gaps remain.
            assert value["listing_boundary"]["raw_result_id"] == raw.id
            assert value["weekly_required_bars"] == 60
        else:
            assert min(dates) < DAYS[1].isoformat()


def test_prelisting_persisted_job_scope_is_refused_before_http(official):
    from app.db.models import StockProfile
    with official.sessions() as db:
        raw = db.query(RawFetchResult).one()
        db.add(StockProfile(stock_id="1102", market=official.market, source_id=raw.source_id,
            raw_result_id=raw.id, listed_date=DAYS[1]))
        db.commit()
        receipt = run_step(db)
        assert receipt["status"] == "unresolved" and receipt["reason"] == "REPAIR_BEFORE_VERIFIED_LISTING"
    assert official.calls == []
