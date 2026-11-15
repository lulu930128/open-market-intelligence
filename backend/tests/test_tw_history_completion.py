"""Single admission completion and seed coverage; isolated DB, no provider IO."""
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from app.jobs import taiwan_historical_input_repair as repair
from app.jobs import tw_technical_input_readiness as readiness
from app.jobs.cooperative import JobStopToken, current_job_stop
from app.market.technical_indicator_gateway import DAILY_INDICATOR_INPUT_BARS
from app.market.trading_calendar import is_taiwan_trading_day
from test_taiwan_historical_input_repair import (
    sessions, quality, NOW, BASIS, step, mock_price_range_from_step,
)


@pytest.mark.parametrize("scope", ["daily", "mid_swing"])
def test_twelve_months_complete_in_one_job_and_replay_does_not_fetch(sessions, monkeypatch, scope):
    pending = [f"2025-{month:02}-20" for month in range(1, 13)]
    calls = []
    mock_price_range_from_step(monkeypatch)
    def read(*args, **kwargs):
        return {**quality(pending, unknown=False), "repair_scope": scope,
            "earliest_available_trade_date": "2025-01-01", "repair_from_date": "2025-01-01",
            "history_coverage": {"missing_trading_day_count": len(pending)},
            "technical_reasons": ["TW_TECHNICAL_SEED_GAP"] if pending else []}
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input", read)
    def execute(db, **kw):
        assert not db.in_transaction()
        calls.extend(kw["days"])
        for day in kw["days"]:
            pending.remove(day)
        return {"status": "success", "months": [{"inserted_count": len(kw["days"])}]}
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", execute)
    submit = Mock()
    monkeypatch.setattr(repair.jobs, "submit_job_task", submit)
    args = dict(stock_id="2330", basis=BASIS, input_revision=1, now=NOW,
                repair_scope=scope, operation_budget=64)
    with sessions() as db:
        admission = repair.admit_taiwan_historical_input_repair(db, **args)
    result = step(sessions, admission["job_id"])
    assert result["status"] == "repaired" and not result["remaining"]["dates"]
    assert result["dispatch"]["charged_operations"] == len(calls) == 12
    assert submit.call_count == 1  # No scheduler revisit or worker chain.
    with sessions() as db:
        replay = repair.admit_taiwan_historical_input_repair(db, **args)
    assert not replay["submitted"] and len(calls) == 12


def test_seed_gap_is_admitted_and_not_trimmed_to_recent_ninety_sessions():
    day = (BASIS - timedelta(days=400)).isoformat()
    value = quality([day], unknown=False)
    value.update(earliest_available_trade_date=day,
        technical_reasons=["TW_TECHNICAL_SEED_GAP"],
        history_coverage={"missing_trading_day_count": 1})
    value["day_states"] += [{"trade_date": (BASIS - timedelta(days=n)).isoformat(),
        "market_open": True, "expected_session": True, "blockers": []} for n in range(120)]
    assert repair.historical_repair_candidate({"missing": ["TW_TECHNICAL_SEED_GAP"]})
    plan = readiness.plan_taiwan_historical_input_repair(value, to_date=BASIS)
    assert plan["dates"] == {day: ["daily_backfill"]}


def test_requirement_includes_report_seed_and_full_weekly_calculation():
    from app.market.technical_evidence import period_research_input_requirement
    from app.market.technical_parameters import get_technical_analysis_parameters
    requirement = readiness.mid_swing_history_requirement(date(2026, 11, 13))
    assert requirement["required_daily_bars"] >= DAILY_INDICATOR_INPUT_BARS
    start, end = requirement["from_date"], requirement["to_date"]
    sessions = [start + timedelta(days=n) for n in range((end - start).days + 1)
                if is_taiwan_trading_day(start + timedelta(days=n))]
    assert len(sessions) >= requirement["required_daily_bars"]
    weeks = {day - timedelta(days=day.weekday()) for day in sessions
             if day < end - timedelta(days=end.weekday())}
    assert len(weeks) >= period_research_input_requirement(get_technical_analysis_parameters())["read_limit"]


def test_completion_releases_history_worker_on_drain_at_next_month(sessions, monkeypatch):
    pending = ["2026-07-20", "2026-08-20"]
    token = JobStopToken()
    mock_price_range_from_step(monkeypatch)
    monkeypatch.setattr(readiness, "read_taiwan_historical_repair_input",
        lambda *a, **kw: {**quality(pending, unknown=False), "repair_scope": "mid_swing"})
    def execute(db, **kw):
        pending.remove(kw["days"][0])
        token.requested.set()
        return {"status": "success"}
    monkeypatch.setattr(readiness, "execute_taiwan_historical_input_step", execute)
    monkeypatch.setattr(repair.jobs, "submit_job_task", Mock())
    with sessions() as db:
        admission = repair.admit_taiwan_historical_input_repair(db, stock_id="2330", basis=BASIS,
            input_revision=1, now=NOW, repair_scope="mid_swing", operation_budget=64)
    context = current_job_stop.set(token)
    try:
        result = step(sessions, admission["job_id"])
    finally:
        current_job_stop.reset(context)
    assert result["dispatch"]["charged_operations"] == 1
    assert result["dispatch"]["stop_requested"] and len(pending) == 1
    assert result["next_action"] == "NEXT_PRODUCER_VISIT_CONTINUES_SAME_JOB"
