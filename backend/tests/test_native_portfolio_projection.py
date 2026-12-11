"""Isolated Native IPC, durable JobService, and real SQLite public quote reads."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import sessionmaker

from app.db.models import JobRun, PortfolioHolding, PortfolioReceipt, RawFetchResult, TaiwanStockQuoteSnapshot
from app.jobs import native_portfolio as poll, resumption, service as jobs
from app.market.kgi_native_quotes import project_native_ticks
from app.market.portfolio_valuation import read_taiwan_valuation_price
from app.market.public_quote_platform import read_taiwan_public_last_trade_quote
from app.market.providers.kgi_canonical import KGI_PROVIDER, KGI_SOURCE
from app.portfolio import inventory, native
from app.research import candidate_control
from test_tw_multi_provider_quote import db, NOW, _persist_kgi


def snapshot():
    tick = dict(symbol="2330", source_symbol="2330", market="tw", trade_date="2026-08-26",
                price="1180", volume="1", total_volume=300, odd_lot=False, delay_time="0",
                observed_at="2026-08-26T02:00:00+00:00", received_at="2026-08-26T02:00:00.400000+00:00",
                time_basis="SOURCE_TIMESTAMP", source_time_raw="20260826100000",
                source="KGI.Quote.set_cb_all", trade_progress=True, simtrade=False, suspended=False,
                startup_id="owner", session_generation=2, tick_id="tick1")
    return dict(contract_version="omi.native.inventory.v1", environment="PRODUCTION", status="partial", complete=False,
                market="tw", trade_date=tick["trade_date"], source="Account.InventorySum(B)",
                requested_ftype="B", account_ref="account-private", startup_id="owner",
                session_generation=2, session_connected=True, session_current=True,
                snapshot_id="initial", snapshot_seq=1, acquisition_started_at=NOW.isoformat(),
                received_at=NOW.isoformat(), source_as_of=None, reason_codes=[],
                positions=[dict(symbol="2330", market="tw", position_type="short_selling", side="short",
                                account_verified=True, quantity_verified=True, quantity_unit="SHARES",
                                quantity=1000)], ticks=[tick])


def test_control_only_reads_snapshot_unless_explicit_inventory_refresh(monkeypatch):
    value = snapshot()
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[4:])
        return SimpleNamespace(stdout=json.dumps({"ok": True, "result": value}))

    monkeypatch.setattr(candidate_control.subprocess, "run", run)
    assert native.read_native_snapshot() == value
    assert native.read_native_snapshot(refresh=True) == value
    with pytest.raises(ValueError):
        native.read_native_snapshot(refresh="false")
    assert calls == [["inventory-snapshot"], ["inventory-refresh"]]
    value.update(environment="SIMULATION")
    assert native.read_native_snapshot()["reason_code"] == "NATIVE_INVENTORY_PRODUCTION_REQUIRED"
    value.update(environment="PRODUCTION")
    value.update(session_connected=False, acquisition_id="failure-2")
    failed = native.read_native_snapshot()
    assert failed["status"] == "unavailable" and failed["acquisition_id"] == "failure-2"
    assert not failed["positions"] and not failed["ticks"] and not failed.get("snapshot_id")
    monkeypatch.setattr(native, "request_control", Mock(side_effect=candidate_control.ControlUnavailable("private")))
    missing = native.read_native_snapshot()
    assert "private" not in str(missing) and missing["status"] == "unavailable"
    lost = Mock(side_effect=candidate_control.ControlUnavailable("EXECUTOR_RESPONSE_UNKNOWN"))
    monkeypatch.setattr(native, "request_control", lost)
    assert native.read_native_snapshot(refresh=True)["reason_code"] == "NATIVE_INVENTORY_REFRESH_OUTCOME_UNKNOWN"
    lost.assert_called_once_with({"operation": "inventory-refresh"})


def test_quote_transport_change_does_not_reproject_inventory(db, monkeypatch):
    value = snapshot()
    value["quote_transport"] = {"state": "DISCONNECTED", "event_count": 1}
    first = inventory.apply_native_snapshot(db, value)
    value["quote_transport"] = {"state": "RECONNECTED", "event_count": 2}
    assert inventory.snapshot_projected(db, value)
    project = Mock(side_effect=AssertionError("unchanged inventory was reprojected"))
    monkeypatch.setattr(inventory, "_project", project)
    assert inventory.apply_native_snapshot(db, value) == first
    project.assert_not_called()
    assert db.query(PortfolioReceipt).count() == 1


def test_native_actual_trade_public_reader_and_persistent_dedupe(db):
    value = snapshot()
    tick = value["ticks"][0]
    tick["account_ref"] = "private"
    now = NOW + timedelta(seconds=1)
    written, = project_native_ticks(db, value, now=now)
    assert written["status"] == "written"
    raw = db.query(RawFetchResult).one()
    assert "private" not in raw.raw_text
    assert json.loads(raw.raw_text)["native_tick"]["total_volume"] == 300
    assert "total_volume" not in json.loads(raw.raw_text)
    reread = read_taiwan_public_last_trade_quote(db, stock_id="2330", requested_at=now)
    quote = reread.resolved.quote
    assert quote.last_trade_price == 1180
    assert quote.last_trade_quantity is quote.cumulative_quantity is None
    assert (quote.lineage.provider, quote.lineage.source) == (KGI_PROVIDER, KGI_SOURCE)
    assert quote.lineage.event_at == NOW
    assert quote.lineage.received_at == datetime.fromisoformat(tick["received_at"])
    assert quote.lineage.raw_receipt_id == f"raw_fetch_result:{raw.id}"
    assert reread.resolved.candidates[0].freshness.value == "live"
    valuation = read_taiwan_valuation_price(db, symbol="2330", requested_at=now)
    assert (valuation.provider, valuation.price, valuation.as_of) == (KGI_PROVIDER, 1180, NOW)
    with sessionmaker(bind=db.get_bind())() as restarted:
        assert project_native_ticks(restarted, value, now=now + timedelta(minutes=20))[0]["status"] == "unchanged"
        assert restarted.query(RawFetchResult).count() == 1
        later = read_taiwan_public_last_trade_quote(restarted, stock_id="2330", requested_at=now + timedelta(minutes=20))
        assert later.resolved.candidates[0].freshness.value == "stale"
        assert later.resolved.quote is None or later.resolved.quote.lineage.event_at == NOW
    tick.update(tick_id="tick2", total_volume=301, price="1185")
    assert project_native_ticks(db, value, now=now)[0]["status"] == "written"
    assert db.query(TaiwanStockQuoteSnapshot).one().last_price == 1185
    assert project_native_ticks(db, snapshot(), now=now)[0]["status"] == "unchanged"
    assert db.query(RawFetchResult).count() == 2


def test_native_does_not_overwrite_richer_same_event(db):
    _persist_kgi(db)
    assert project_native_ticks(db, snapshot(), now=NOW + timedelta(seconds=1))[0]["status"] == "unchanged"
    assert db.query(TaiwanStockQuoteSnapshot).one().total_volume_lots == 100
    assert db.query(RawFetchResult).count() == 1


def test_invalid_ticks_never_create_evidence(db):
    value = snapshot()
    now = NOW + timedelta(seconds=1)
    for changes in (
        {"session_generation": 1}, {"startup_id": "old"}, {"trade_date": "2026-08-25"},
        {"market": "us"}, {"simtrade": True}, {"suspended": True}, {"trade_progress": False},
        {"source_symbol": "2330.Odd"}, {"odd_lot": True}, {"price": "NaN"},
        {"total_volume": 0}, {"time_basis": "LOCAL_CALLBACK_RECEIPT"},
        {"received_at": "2026-08-26T02:10:00Z"}, {"observed_at": "2026-08-26T02:00:00"},
        {"observed_at": "2026-08-26T00:55:00Z"}, {"source": "different"},
    ):
        assert project_native_ticks(db, dict(value, ticks=[dict(value["ticks"][0], **changes)]), now=now)[0]["status"] == "rejected"
    assert not project_native_ticks(db, dict(value, session_current=False), now=now)
    assert not project_native_ticks(db, dict(value, environment="SIMULATION"), now=now)
    assert project_native_ticks(db, value, now=now + timedelta(days=1))[0]["status"] == "rejected"
    assert db.query(RawFetchResult).count() == db.query(TaiwanStockQuoteSnapshot).count() == 0


def test_real_job_coalesces_reopens_latest_snapshot_and_ticks_advance_independently(db, monkeypatch):
    factory = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(poll, "SessionLocal", factory)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(poll, "datetime", SimpleNamespace(now=lambda tz: NOW + timedelta(seconds=3)))
    queue = []
    monkeypatch.setattr(jobs, "_submit_requested_task", lambda task, job_id, args, request: queue.append((task, job_id, args)))
    value = snapshot()
    calls = []

    def control(request):
        calls.append(request["operation"])
        return value

    monkeypatch.setattr(native, "request_control", control)
    first = poll.collect_native_snapshot()
    assert first["inventory"] == "queued"
    assert poll.collect_native_snapshot()["inventory"] == "active"
    value.update(snapshot_id="after-admission", snapshot_seq=2)
    (task, job_id, args), = queue
    monkeypatch.setattr(jobs, "_paused_tasks", {})
    jobs._persist_job_pause(job_id, task, args, "default", {"safe_point": "not_started"})
    assert poll.collect_native_snapshot()["inventory"] == "active"
    with factory() as reader:
        paused = reader.get(JobRun, job_id)
        assert paused.status == "paused"
        descriptor = json.loads(paused.result_json)[resumption.RESUME_KEY]
    resumption.validate(descriptor)
    assert args == ()
    resumption.resolve(descriptor["module"], descriptor["name"])(job_id, *resumption.decode(descriptor["args"]))
    job = db.get(JobRun, job_id)
    assert job.status == "success", job.result_json
    assert "account-private" not in str((job.request_json, job.result_json))
    receipt = json.loads(job.result_json)
    assert receipt["snapshot_id"] == "after-admission" and receipt["status"] == "partial"
    holding = db.query(PortfolioHolding).one()
    assert (holding.side, holding.quantity) == ("short", 1000)
    value["ticks"][0].update(tick_id="next", observed_at="2026-08-26T02:00:01Z",
                             received_at="2026-08-26T02:00:02Z", price="1185", total_volume=301)
    newer = poll.collect_native_snapshot()
    assert newer["inventory"] == "unchanged" and newer["ticks"][0]["status"] == "written"
    assert db.query(PortfolioReceipt).count() == 1
    assert db.query(TaiwanStockQuoteSnapshot).count() == 2
    offline = Mock(side_effect=candidate_control.ControlUnavailable("EXECUTOR_UNAVAILABLE"))
    monkeypatch.setattr(native, "request_control", offline)
    assert poll.collect_native_snapshot()["inventory"] == "queued"
    task, job_id, args = queue[-1]
    task(job_id, *args)
    assert poll.collect_native_snapshot()["inventory"] == "unchanged"
    assert db.query(PortfolioReceipt).count() == len(queue) == 2
    # Recover, then lose the same connection again. Dedupe applies only while
    # the outage persists, not across intervening successful observations.
    for connected in (True, False):
        monkeypatch.setattr(native, "request_control", control if connected else offline)
        value.update(snapshot_id="reconnected", snapshot_seq=3, session_connected=connected,
                     session_current=connected)
        assert poll.collect_native_snapshot()["inventory"] == "queued"
        task, job_id, args = queue[-1]
        task(job_id, *args)
        assert poll.collect_native_snapshot()["inventory"] == "unchanged"
    assert db.query(PortfolioReceipt).count() == len(queue) == 4
    assert set(calls) == {"inventory-snapshot"}


def test_failed_portfolio_write_rolls_back_and_next_natural_poll_recovers(db, monkeypatch):
    factory = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(poll, "SessionLocal", factory)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    value = dict(snapshot(), ticks=[])
    monkeypatch.setattr(native, "request_control", lambda _: value)
    queue = []
    monkeypatch.setattr(jobs, "_submit_requested_task", lambda task, job_id, args, request: queue.append((task, job_id)))
    original = inventory._project

    def broken(session, *args):
        original(session, *args)
        session.flush()
        raise RuntimeError("account-private")

    with monkeypatch.context() as failure:
        failure.setattr(inventory, "_project", broken)
        assert poll.collect_native_snapshot()["inventory"] == "queued"
        task, job_id = queue.pop()
        task(job_id)
    failed = db.get(JobRun, job_id)
    assert failed.status == "error" and "account-private" not in failed.error_message
    assert db.query(PortfolioHolding).count() == db.query(PortfolioReceipt).count() == 0
    assert poll.collect_native_snapshot()["inventory"] == "queued"
    task, job_id = queue.pop()
    task(job_id)
    assert db.get(JobRun, job_id).status == "success"
    assert db.query(PortfolioHolding).count() == db.query(PortfolioReceipt).count() == 1
    assert poll.collect_native_snapshot()["inventory"] == "unchanged"


def test_scheduler_runs_immediately_and_does_not_throttle_ticks_to_idle(monkeypatch):
    scheduler = Mock()
    collect = Mock()
    active = False
    monkeypatch.setattr(poll, "settings", SimpleNamespace(
        scheduler_taiwan_market_index_interval_seconds=5,
        scheduler_taiwan_market_breadth_interval_seconds=60,
    ))
    monkeypatch.setattr(poll, "collect_native_snapshot", collect)
    monkeypatch.setattr(poll, "is_taiwan_index_live_refresh_window", lambda: active)
    monkeypatch.setattr(poll, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 5, 60, 65, 69.99])))
    poll.add_native_portfolio_job(scheduler)
    call = scheduler.add_job.call_args
    assert call.kwargs["seconds"] == 5 and call.kwargs["max_instances"] == 1
    assert call.kwargs["next_run_time"].tzinfo == timezone.utc
    observe = call.args[0]
    observe()
    observe()
    observe()
    assert collect.call_count == 2
    active = True
    observe()
    observe()
    assert collect.call_count == 4
