"""A global archive update wakes a check, while only this stock can lose its completion fence."""
from datetime import date, datetime, timezone
import json
from unittest.mock import Mock

import pytest
from app.config import settings
from app.jobs import scheduler, tw_fixed_research as fixed
from app.market import price_map_snapshot_repository as repository
from app.research import fixed_postclose, fixed_roster, observation_screening
from test_fixed_postclose import snapshot
from test_stock_price_map import add_daily_fixture
from test_tw_event_owner_wp1 import _cash_write
from test_tw_price_map_busy_recovery import wal
from test_tw_price_map_screening import sessions


@pytest.mark.parametrize("own_change", [False, True], ids=["other_stock", "selected_stock"])
def test_fixed_fence_compares_the_selected_symbol_after_global_annual_correction(wal, monkeypatch, own_change):
    from app.db.models import FixedResearchResult as Result, StockMaster
    basis = date(2026, 8, 6)
    now = datetime.now(timezone.utc)
    with wal() as db:
        db.query(StockMaster).filter_by(stock_id="2330").delete()
        add_daily_fixture(db)
        fixed._ensure_day(db, basis, fixed_roster.Roster(stocks=[{"stock_id": "2330"}]),
                          observation_screening.read_settings(db), now)
        db.commit()
    monkeypatch.setattr(scheduler, "SessionLocal", wal)
    read_inputs = Mock(wraps=repository.read_price_map_dependency_fingerprint)
    monkeypatch.setattr(repository, "read_price_map_dependency_fingerprint", read_inputs)
    memo = {}
    def versions(day, symbols):
        return scheduler._taiwan_swing_source_versions(day, symbols, timeframes=("daily", "weekly", "monthly"),
                                                       fixed_scope=True, cached_inputs=memo)
    def publish(own, other):
        _cash_write(monkeypatch, settings.tw_corporate_event_cache_path, date(2026, 1, 1), basis, [
            ["115年07月03日", "2330", "TSMC", "100", str(100-own), str(own), "息"],
            ["115年07月03日", "3711", "ASE", "100", str(100-other), str(other), "息"],
        ])

    publish(2, 3)
    original_hint = repository.read_price_map_external_revision()
    original = versions(basis, ["2330"])
    assert original == versions(basis, ["2330"]) and read_inputs.call_count == 3
    def mid_evaluation_correction(db, *, stock_id, **kwargs):
        publish(3 if own_change else 2, 4)
        assert repository.read_price_map_external_revision() != original_hint
        return snapshot(stock_id, basis)
    monkeypatch.setattr(fixed_postclose, "evaluate", mid_evaluation_correction)
    key = basis, "2330"
    actual = fixed.evaluate_obligation(factory=wal, key=key, scheduled=True, force=False,
                                      clock=lambda: now, source_versions=versions)
    assert actual["status"] == ("DATA_BLOCKED" if own_change else "NO_SETUP")
    with wal() as db:
        row = db.get(Result, key)
        assert row.status == actual["status"] and row.attempts == 1
        assert ("RESEARCH_INPUT_CHANGED" in json.loads(row.result_json)["reason_codes"]) is own_change
    assert read_inputs.call_count == 6
    assert {call.kwargs["stock_id"] for call in read_inputs.call_args_list} == {"2330"}


def test_blocked_dispatch_matches_the_workers_token_and_wakes_on_selected_correction(wal, tmp_path, monkeypatch):
    from app.db.models import FixedResearchResult as Result, StockMaster
    from app.settings.store import save_setting_payload
    basis = date(2026, 8, 6)
    key = basis, "2330"
    now = datetime.now(timezone.utc)
    roster = fixed_roster.Roster(stocks=[{"stock_id": key[1]}])
    with wal() as db:
        db.query(StockMaster).filter_by(stock_id=key[1]).delete()
        add_daily_fixture(db)
        save_setting_payload(db, fixed_roster.KEY, {"changes": [{"day": str(basis), "roster": roster.model_dump()}]})
        fixed._ensure_day(db, basis, roster, observation_screening.read_settings(db), now)
        db.commit()
    monkeypatch.setattr(scheduler, "SessionLocal", wal)
    monkeypatch.setattr(fixed_postclose, "evaluate", lambda db, **kw: {
        **snapshot(key[1], basis), "status": "DATA_BLOCKED", "reason_codes": ["MISSING_INPUT"],
    })
    monkeypatch.setattr(fixed, "_prepare", lambda **kw: {})
    evaluated = fixed.evaluate_obligation(factory=wal, key=key, scheduled=True, force=False,
                                          clock=lambda: now, source_versions=fixed._fixed_source_versions)
    with wal() as db:
        row = db.get(Result, key)
        summary = json.loads(row.summary_json)
        assert evaluated["status"] == row.status == "DATA_BLOCKED" and summary["input_token"]
        assert not fixed._repair_due(summary, now, set())
    admit = Mock(return_value=1)
    monkeypatch.setattr(fixed, "dispatch_one", admit)
    monkeypatch.setattr(fixed, "_dispatch_monthly_reports", lambda *args: 0)
    def tick():
        return fixed.dispatch_day(factory=wal, basis=basis, now=now, directory=tmp_path,
                                  scheduled=True, write_checkpoint=scheduler._write_taiwan_swing_checkpoint)
    assert tick()["dispatched"] == 0
    _cash_write(monkeypatch, settings.tw_corporate_event_cache_path, date(2026, 1, 1), basis, [
        ["115年07月03日", "2330", "TSMC", "100", "97", "3", "息"],
    ])
    assert tick()["dispatched"] == 1
    admit.assert_called_once_with(wal, key, now=now, scheduled=True)
