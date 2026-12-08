"""WAL holder identity, exact claim readback and publication recovery."""
import sqlite3
import json
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.db.admission import EngineAdmission
from app.db.models import MarketDailyPrice, StockMaster, TaiwanPriceMapSnapshot
from app.db.write_coordination import observe_sqlite_writers
from app.jobs import taiwan_price_map_snapshot_scheduler as producer
from test_tw_price_map_screening import BASIS, NOW, official_daily, payload, seed, sessions


@pytest.fixture
def wal(tmp_path, sessions, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "market_calendar_cache_path", tmp_path / "calendar.json")
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", tmp_path / "actions.json")
    path = tmp_path / "producer.sqlite"
    with sessions.kw["bind"].connect() as template, sqlite3.connect(path) as target:
        template.connection.driver_connection.backup(target)
        assert target.execute("pragma journal_mode=WAL").fetchone() == ("wal",)
    engine = create_engine("sqlite:///" + path.as_posix(), connect_args={"timeout": .025})
    EngineAdmission(engine)
    observe_sqlite_writers(engine, busy_timeout_seconds=.025)
    factory = sessionmaker(bind=engine, class_=type("FixtureSession", (Session,), {}))
    try:
        with factory() as session:
            seed(session)
        yield factory
    finally:
        engine.dispose()


def test_sqlite_holder_release_recovers_same_computed_map(wal, caplog, monkeypatch):
    engine = wal.kw["bind"]
    from app.jobs.service import job_target_transaction
    acquired, release_holder, released = Event(), Event(), Event()
    workers = ThreadPoolExecutor()
    builds = []
    busy = []

    def reserve_writer():
        try:
            with wal() as holder, job_target_transaction(holder):
                acquired.set()
                assert release_holder.wait(10)
        finally:
            released.set()

    def build(**kwargs):
        builds.append(kwargs["stock_id"])
        workers.submit(reserve_writer)
        assert acquired.wait(10)
        # A different connection can still read the durable claim under WAL.
        with wal() as reader:
            assert reader.get(TaiwanPriceMapSnapshot, ("2330", "daily")).status == "building"
        return payload()

    @event.listens_for(engine, "handle_error")
    def release(context):
        if getattr(context.original_exception, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
            busy.append(context.statement)
            release_holder.set()
            assert released.wait(10)

    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    try:
        report = producer.produce_taiwan_price_map_snapshots(session_factory=wal, builder=build,
            clock=lambda: NOW, stock_ids=("2330",), allow_historical_repair=False)
        assert len(busy) == 1 and busy[0].startswith("UPDATE taiwan_price_map_snapshot")
        assert builds == ["2330"]
        assert report["published"] == report["busy_publications_recovered"] == 1
        assert report["failed"] == 0
        with wal() as db:
            row = db.get(TaiwanPriceMapSnapshot, ("2330", "daily"))
            assert row.status == "ready" and row.attempts == 1
        assert "SQLITE_WRITER_WAIT_FAILED" in caplog.text and "SQLITE_WRITER_RELEASE" in caplog.text
        assert "contended=True" in caplog.text and "confirmed_local_transactions=[]" not in caplog.text
        assert "app.jobs.service.job_target_transaction" in caplog.text
    finally:
        release_holder.set()
        workers.shutdown(wait=True)
        event.remove(engine, "handle_error", release)


@pytest.mark.parametrize("driver_error", [OperationalError, InterfaceError])
def test_unknown_publish_ack_reads_exact_token_without_second_write(wal, monkeypatch, driver_error):
    commits = []
    cls = wal.class_
    commit = cls.commit
    def lose_ack(db):
        commit(db)
        commits.append(1)
        if len(commits) == 2:  # The claim was acknowledged. Publication committed.
            raise driver_error("COMMIT", (), sqlite3.OperationalError("acknowledgement lost"))
    monkeypatch.setattr(cls, "commit", lose_ack)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    report = producer.produce_taiwan_price_map_snapshots(session_factory=wal, builder=lambda **kw: payload(),
        clock=lambda: NOW, stock_ids=("2330",), allow_historical_repair=False)
    assert report["published"] == 1 and report["failed"] == 0
    assert len(commits) == 2
    with wal() as db:
        assert db.get(TaiwanPriceMapSnapshot, ("2330", "daily")).status == "ready"


def test_missing_busy_receipt_recovers_exact_claim_before_lease_expires(wal, monkeypatch):
    from app.jobs.service import job_target_transaction
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    with ExitStack() as held:
        writer = held.enter_context(wal())
        def build(**kwargs):
            held.enter_context(job_target_transaction(writer))
            return payload()
        def produce(builder):
            return producer.produce_taiwan_price_map_snapshots(session_factory=wal, builder=builder,
                clock=lambda: NOW, stock_ids=("2330",), allow_historical_repair=False)
        blocked = produce(build)
        assert blocked["failed"] == 1 and blocked["published"] == 0
        with wal() as db:
            row = db.get(TaiwanPriceMapSnapshot, ("2330", "daily"))
            assert row.status == "building"
            lost = row.claim_token
    resumption = produce(lambda **kwargs: payload())
    assert resumption["published"] == 1
    with wal() as db:
        row = db.get(TaiwanPriceMapSnapshot, ("2330", "daily"))
        assert row.status == "ready" and row.claim_token != lost and row.attempts == 2


@pytest.mark.parametrize("changed_price", [False, True])
def test_cas_distinguishes_semantic_correction_during_build(wal, monkeypatch, changed_price):
    with wal() as db:
        official_daily(db)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    def concurrent_update(**kwargs):
        with wal.begin() as writer:
            if changed_price:
                writer.execute(update(MarketDailyPrice).values(close_price=101))
            else:
                writer.execute(update(StockMaster).values(notes="unrelated"))
        return payload()
    result = producer.produce_taiwan_price_map_snapshots(session_factory=wal, builder=concurrent_update,
        clock=lambda: NOW, stock_ids=("2330",), allow_historical_repair=False)
    assert result["failed"] == 0
    assert (result["published"], result["superseded"]) == ((0, 1) if changed_price else (1, 0))


def test_emergency_next_session_change_rebuilds_real_map(wal, monkeypatch):
    from app.market.trading_calendar import TAIWAN_EMERGENCY_MARKET_CLOSURES, TaiwanEmergencyMarketClosure
    with wal() as db:
        official_daily(db)
    clock = NOW - timedelta(days=2)  # Saturday; adding a Monday closure preserves Friday's basis.
    def run():
        result = producer.produce_taiwan_price_map_snapshots(session_factory=wal, clock=lambda: clock,
            stock_ids=("2330",), allow_historical_repair=False)
        assert result["published"] == 1 and result["equivalent_revisions"] == 0
        with wal() as db:
            row = db.get(TaiwanPriceMapSnapshot, ("2330", "daily"))
            assert row.basis_date == BASIS
            return json.loads(row.payload_json)["candidate"]["target_trade_date"]
    assert run() == NOW.date().isoformat()
    monkeypatch.setitem(TAIWAN_EMERGENCY_MARKET_CLOSURES, NOW.date(),
        TaiwanEmergencyMarketClosure(name="Fixture closure", reason_code="fixture", source="fixture"))
    assert run() == (NOW.date() + timedelta(days=1)).isoformat()


def test_unchanged_generation_rolls_only_published_target_phase(wal, monkeypatch):
    with wal() as db:
        official_daily(db)
    def produce(clock):
        return producer.produce_taiwan_price_map_snapshots(session_factory=wal, clock=lambda: clock,
            stock_ids=("2330",), allow_historical_repair=False)
    before = NOW - timedelta(days=2)
    assert produce(before)["published"] == 1
    assert produce(before + timedelta(hours=1))["attempted"] == 0
    assert produce(NOW)["published"] == 1
    assert produce(NOW + timedelta(minutes=1))["attempted"] == 0


def test_usable_geometry_still_admits_missing_method_volume_once(wal, tmp_path, monkeypatch):
    from app.config import settings
    from app.db.models import JobRun
    from app.jobs import service, taiwan_historical_input_repair as repair
    from app.market import tw_corporate_events
    from app.market.providers import tw_corporate_events as event_provider
    from test_next_session_plan import add_daily_history, add_stock
    from test_tw_method_repair_scope import _annual_reports
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", tmp_path / "actions.json")
    monkeypatch.setattr(service, "submit_job_task", lambda *args, **kwargs: None)
    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp((NOW - timedelta(days=1)).timestamp(), tz)
    monkeypatch.setattr(tw_corporate_events, "datetime", ReceiptClock)
    monkeypatch.setattr(event_provider, "datetime", ReceiptClock)
    _annual_reports(monkeypatch, tmp_path / "actions.json", end=BASIS)
    stock_id = "6136"
    with wal() as db:
        # The geometry's price-only methods retain a complete recent price
        # window while a completed session lacks its canonical quantity.
        add_stock(db, stock_id=stock_id)
        add_daily_history(db, end=BASIS, count=150, stock_id=stock_id)
        ordered = db.query(MarketDailyPrice).filter_by(stock_id=stock_id).order_by(MarketDailyPrice.trade_date.desc())
        day = ordered.offset(40).first()
        missing_day = day.trade_date
        day.trade_volume = None
        db.commit()
    def produce():
        return producer.produce_taiwan_price_map_snapshots(session_factory=wal, clock=lambda: NOW, stock_ids=(stock_id,))
    first = produce()
    with wal() as db:
        snapshot = db.get(TaiwanPriceMapSnapshot, (stock_id, "daily"))
        body = json.loads(snapshot.payload_json)
        assert snapshot.status in {"ready", "empty"}, body["missing"]
        assert first["repair_submitted"] == 1, body["missing"]
        job = db.query(JobRun).filter_by(job_type=repair.JOB_TYPE).one()
        request = json.loads(job.request_json)
        assert request["repair_scope"] == "price_map_daily"
        assert "daily_backfill" in request["dates"][str(missing_day)]
    assert produce()["repair_submitted"] == 0


@pytest.mark.parametrize("current_year", [False, True], ids=["archive", "current_openapi"])
def test_map_consumer_bootstraps_missing_official_year_and_rebuilds(wal, tmp_path, monkeypatch, current_year):
    from app.config import settings
    from app.db.models import JobRun
    from app.jobs import service, taiwan_historical_input_repair as repair
    from app.market import exchange_calendar_cache as calendar, tw_corporate_events
    from app.market.providers import twse
    from app.market.trading_calendar import TAIWAN_TZ, TAIWAN_MARKET_HOLIDAYS
    from test_next_session_plan import add_daily_history
    from test_tw_calendar_history import schedule, news, response
    from test_tw_method_repair_scope import _annual_reports

    year = 2027 if current_year else 2024
    clock = datetime(2027, 1, 4, 18, tzinfo=TAIWAN_TZ) if current_year else datetime(2025, 1, 3, 18, tzinfo=TAIWAN_TZ)
    obligation_day = str(clock.date() if current_year else date(year, 12, 31))
    stock_id = "2330"
    monkeypatch.setattr(settings, "market_calendar_cache_path", tmp_path / "calendar.json")
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", tmp_path / "actions.json")
    monkeypatch.setattr(service, "submit_job_task", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "SessionLocal", wal)
    monkeypatch.setattr(settings, "taiwan_mid_swing_history_external_calls", 1)
    if current_year:
        class NewYearClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(clock.timestamp(), tz)
        monkeypatch.setattr(repair.readiness, "datetime", NewYearClock)
        monkeypatch.setattr(tw_corporate_events, "datetime", NewYearClock)
    # Materialize the other annual inputs via real parsers and writers so this
    # cold obligation can isolate a single missing venue calendar year.
    for end in (date(clock.year - 1, 12, 31), clock.date()):
        _annual_reports(monkeypatch, tmp_path / "actions.json", end=end)
    calls = []
    def transport(url, **kwargs):
        calls.append(url)
        data = news(2024) if "newsList" in url else schedule(2024)
        return response(url, json.dumps(data).encode())
    monkeypatch.setattr(twse, "get", transport)
    if current_year:
        # The fixture advances the clock through the real 2026/2027 boundary.
        # The representative OpenAPI records below exercise the current feed
        # parser and writer; their dates do not certify the actual 2027 schedule.
        assert year not in TAIWAN_MARKET_HOLIDAYS
        openapi = [{"Date": "2027" + day, "Name": "Fixture closure"}
                   for day in ("0101", "0208", "0209", "0210", "0211", "0212", "0405", "1011")]
        def openapi_transport(url, **kwargs):
            assert url == twse.HOLIDAY_SCHEDULE_URL
            calls.append(url)
            return openapi
        monkeypatch.setattr(twse, "get_json", openapi_transport)
    with wal() as db:
        add_daily_history(db, end=clock.date(), count=250)
    def produce():
        return producer.produce_taiwan_price_map_snapshots(session_factory=wal, clock=lambda: clock,
            stock_ids=(stock_id,))
    first = produce()
    with wal() as db:
        row = db.get(TaiwanPriceMapSnapshot, (stock_id, "daily"))
        before = json.loads(row.payload_json)
        assert first["repair_submitted"] == 1, (first, before["missing"])
        job = db.query(JobRun).filter_by(job_type=repair.JOB_TYPE).one()
        request = json.loads(job.request_json)
        assert request["repair_scope"] == "price_map_daily"
        decision, plan = repair._read_plan(db, request)
        assert decision["history_requirement"]["required_weekly_bars"] == 0
        days = [day for day, ops in plan["dates"].items() if "calendar_year" in ops]
        assert days == [obligation_day], plan["dates"]
        assert repair._next_step(plan, {}, clock)[1] == "calendar_year", plan["dates"]
        job_id = job.id
    repair.run_taiwan_historical_input_repair_job(job_id)
    with wal() as db:
        state = json.loads(db.get(JobRun, job_id).result_json)
        claim = state["attempts"][obligation_day[:7] + ":calendar_year"]["date_attempts"][obligation_day]
        assert claim["receipt"]["status"] == "success" and len(calls) == (1 if current_year else 2)
        after, replanned = repair._read_plan(db, request)
        assert not any("calendar_year" in ops for ops in replanned["dates"].values())
        assert after["requirement_identity"] == decision["requirement_identity"]
        assert after["dependency_fingerprint"] != decision["dependency_fingerprint"]
    cached = calendar.read_exchange_calendar_cache()["markets"]["tw"]
    assert year in cached["verified_years"]
    if not current_year:
        assert cached["year_receipts"][str(year)]["schedule_complete"]
    assert produce()["published"] == 1
    with wal() as db:
        updated = db.get(TaiwanPriceMapSnapshot, (stock_id, "daily"))
        assert json.loads(updated.payload_json)["dependency_fingerprint"] != before["dependency_fingerprint"]
        assert db.query(JobRun).filter_by(job_type=repair.JOB_TYPE).count() == 1
