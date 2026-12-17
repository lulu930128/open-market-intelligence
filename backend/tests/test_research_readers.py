"""Read-only worker isolation and parent-side revision checks."""
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

from app.jobs import postgres_readers as readers, tw_program_nomination as nomination
from app.jobs.cooperative import current_job_stop, JobStopToken
from app.market import price_map_snapshot_repository as repository, technical_parameters


def test_targeted_map_reader_is_scoped_to_running_nomination():
    from app.jobs import taiwan_price_map_snapshot_scheduler as maps
    args = (maps.SessionLocal, maps.build_tw_stock_price_map)
    assert maps._use_research_reader(None, *args)
    assert not maps._use_research_reader(("2330",), *args)
    token = JobStopToken(task_identity=(nomination.__name__, "run_analysis"))
    marker = current_job_stop.set(token)
    try:
        assert maps._use_research_reader(("2330",), *args)
        assert not maps._use_research_reader(("2330",), Mock(), args[1])
        token.requested.set()
        assert not maps._use_research_reader(("2330",), *args)
    finally:
        current_job_stop.reset(marker)


def test_verified_reader_reuse_failure_replacement_and_terminal_close(monkeypatch):
    group = readers.ResearchReaders()
    release = object()
    monkeypatch.setattr(readers, "admitted_release", lambda: None)
    pools = [Mock(), Mock()]
    factory = Mock(side_effect=pools)
    monkeypatch.setattr(readers, "reader_pool", factory)
    assert group.read(str, 1) is None
    factory.assert_not_called()
    monkeypatch.setattr(readers, "admitted_release", lambda: release)
    good, broken = Future(), Future()
    good.set_result("ok")
    broken.set_exception(BrokenProcessPool("failed"))
    pools[0].submit.side_effect = [good, broken]
    pools[1].submit.return_value = good
    assert group.read(str, 1) == "ok"
    assert group.read(str, 2) is None
    pools[0].shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    assert group.read(str, 3) == "ok"
    group.shutdown()
    pools[1].shutdown.assert_called_once_with(wait=True)
    assert group.read(str, 4) is None
    assert factory.call_count == 2


def test_market_scan_only_offloads_fresh_full_completed_requests(monkeypatch):
    from app.db import session
    from app.market import tw_price_map_screening as screening
    import pytest
    db, engine = Mock(), Mock()
    engine.dialect.name = "postgresql"
    db.get_bind.return_value = engine
    db.in_transaction.return_value = False
    monkeypatch.setattr(session, "engine", engine)
    monkeypatch.setattr(readers, "admitted_release", lambda: object())
    local = Mock(return_value="local")
    monkeypatch.setattr(screening, "build_tw_price_map_screening_snapshot", local)
    remote = Mock(side_effect=[{"coverage": {"complete": False}}, None])
    monkeypatch.setattr(readers.research_readers, "read", remote)
    full = {"lane": "completed_daily", "offset": 3, "limit": 2}
    assert readers.read_map_screening(db, parameters=full) == {"coverage": {"complete": False}}
    remote.assert_called_once_with(readers._completed_map_snapshot, full)
    local.assert_not_called()
    assert readers.read_map_screening(db, parameters=full) == "local"
    assert readers.read_map_screening(db, parameters={}) == "local"
    assert readers.read_map_screening(db, parameters=dict(full, universe={"stock_ids": ["2330"]})) == "local"
    with readers._screening_slot:
        assert readers.read_map_screening(db, parameters=full) == "local"
    db.in_transaction.return_value = True
    assert readers.read_map_screening(db, parameters=full) == "local"
    with pytest.raises(ValueError):
        readers.read_map_screening(db, parameters=dict(full, lane="invalid"))
    assert remote.call_count == 2


def test_completed_reads_skip_uncommitted_changes_and_contention(monkeypatch):
    db = Mock(new=set(), dirty=set(), deleted=set())
    db.get_bind.return_value.dialect.name = "postgresql"
    db.in_nested_transaction.return_value = False
    db.in_transaction.return_value = True
    check = db.connection.return_value.exec_driver_sql.return_value.scalar_one
    check.return_value = False
    remote = Mock(return_value="remote")
    monkeypatch.setattr(readers, "admitted_release", lambda: object())
    monkeypatch.setattr(readers.research_readers, "read", remote)
    assert readers.completed_read(db, str, 1) is None
    check.return_value = True
    db.dirty.add("stock")
    assert readers.completed_read(db, str, 1) is None
    db.dirty.clear()
    with readers._completed_slots, readers._completed_slots:
        assert readers.completed_read(db, str, 1) is None
    remote.assert_not_called()
    assert readers.completed_read(db, str, 1) == "remote"
    db.rollback.assert_not_called()
    db.commit.assert_not_called()


def test_plan_is_bound_to_exact_request_and_versions(monkeypatch):
    from app.jobs import taiwan_historical_input_repair as owner
    request = dict(stock_id="2330", repair_scope="price_map_daily")
    remote = Mock(return_value=(request, (1, "external", "params"), "result"))
    monkeypatch.setattr(readers, "completed_read", remote)
    monkeypatch.setattr(owner, "_read_plan", Mock(return_value="local"))
    monkeypatch.setattr(owner, "_plan_versions", lambda *_: (1, "external", "params"))
    assert owner._verified_plan(None, request) == "result"
    assert owner._verified_plan(None, dict(request, stock_id="1101")) == "local"
    monkeypatch.setattr(owner, "_plan_versions", lambda *_: (2, "external", "params"))
    assert owner._verified_plan(None, request) == "local"
    assert owner._verified_plan(None, dict(request, repair_scope="screening_daily")) == "local"
    assert remote.call_count == 3


def test_completed_demand_revalidates_and_never_offloads_current_session(monkeypatch):
    from datetime import datetime
    from app.jobs import taiwan_intraday_demand as owner, taiwan_intraday_repair as audit
    now = datetime.fromisoformat("2026-12-17T15:00:00+08:00")
    canonical = dict(stock_id="2330", trade_date="2026-12-17", realtime_policy="prefer_live")
    request = dict(canonical, consumer="completed_session")
    value = {"reread_trade_date": "2026-12-17", "reread_ready": False}
    remote = Mock(return_value=(canonical, now, 1, value))
    monkeypatch.setattr(readers, "completed_read", remote)
    monkeypatch.setattr(owner, "_reread", Mock(return_value="local"))
    monkeypatch.setattr(audit, "_coverage_revision", lambda *_: 1)
    assert owner._completed_demand_reread(None, request, now) == value
    assert owner._completed_demand_reread(None, request, now.replace(hour=10)) == "local"
    monkeypatch.setattr(audit, "_coverage_revision", lambda *_: 2)
    assert owner._completed_demand_reread(None, request, now) == "local"
    assert remote.call_count == 2


def test_worker_result_requires_current_parent_inputs(monkeypatch):
    db = Mock()
    db.in_transaction.return_value = False
    db.get_bind.return_value.dialect.name = "postgresql"
    params = SimpleNamespace(revision="technical")
    opts = dict(stock_id="2330", basis=date(2026, 12, 17), parameters=params,
                policy=SimpleNamespace(revision="policy"))
    value = dict(stock_id="2330", basis_date="2026-12-17", settings_revision="policy",
                 technical_parameter_revision="technical", input_revision=7, external_revision="calendar")
    remote = Mock(return_value=value)
    local = Mock(return_value="local")
    monkeypatch.setattr(readers.research_readers, "read", remote)
    monkeypatch.setattr(nomination.observation_screening, "_evaluate_screening", local)
    monkeypatch.setattr(technical_parameters, "get_technical_analysis_parameters", lambda: params)
    monkeypatch.setattr(repository, "read_input_revisions", lambda db, ids: {"2330": 7})
    monkeypatch.setattr(repository, "read_price_map_external_revision", lambda: "calendar")
    token = JobStopToken(task_identity=(nomination.__name__, "run_analysis"))
    handle = current_job_stop.set(token)
    try:
        assert nomination._nomination_score(db, **opts) is value
        local.assert_not_called()
        for key in value:
            remote.return_value = {**value, key: "changed"}
            assert nomination._nomination_score(db, **opts) == "local"
        remote.reset_mock()
        db.in_transaction.return_value = True
        assert nomination._nomination_score(db, **opts) == "local"
        remote.assert_not_called()
    finally:
        current_job_stop.reset(handle)
