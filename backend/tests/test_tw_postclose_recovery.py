"""Post-close recovery keeps selected evidence clocks and bounded work."""
from types import SimpleNamespace

import pytest

from app.ai.market_context.taiwan_projection import _compact_index_quote
from app.jobs import taiwan_price_map_snapshot_scheduler as producer
from test_ai_implemented_feature_contracts import public, response_for
from test_tw_corporate_required_scope import cache  # noqa: F401
from test_tw_index_truth_convergence import _calendar, _snapshot
from test_tw_price_map_screening import NOW, payload, seed, sessions


def test_official_index_quote_clock_does_not_borrow_intraday_candidate():
    quote = _compact_index_quote(index_id="TAIEX", index_snapshot=_snapshot(),
        intraday={"points": [{"time": "2026-09-01T13:25:00+08:00", "price": 46200}],
                  "source": "twse_mis", "provider": "twse_mis"},
        calendar_status=_calendar())
    assert quote["quote_time"] == "2026-09-01T13:30:00+08:00"
    assert quote["last_trade_time"] == "2026-09-01T13:25:00+08:00"
    assert quote["latest_price"] == 46164.72
    response = response_for(["quote.snapshot"])
    response["result"]["data"]["compact"]["quote"] = quote
    result = public(response)
    assert result["evidence"]["capability_status"]["quote.snapshot"]["event_time"] == quote["quote_time"]
    assert result["evidence"]["data"]["quote.snapshot"]["last_trade_time"] == quote["last_trade_time"]


@pytest.mark.parametrize("seconds_per_build,expected_first", [(0, 50), (10, 5)])
def test_scheduled_rollover_uses_capacity_and_resumes_with_deadline(
        sessions, monkeypatch, cache, seconds_per_build, expected_first):
    # The synthetic sequence includes real delisted symbols. Keep all 60 in this capacity test.
    scheduled = []
    scheduler = SimpleNamespace(add_job=lambda func, **kw: scheduled.append((func, kw)))
    monkeypatch.setattr(producer.settings, "enable_taiwan_price_map_snapshot_scheduler", True)
    monkeypatch.setattr(producer.settings, "taiwan_price_map_snapshot_stock_ids", "")
    monkeypatch.setattr(producer.settings, "taiwan_price_map_snapshot_timeframes", "daily")
    assert producer.add_taiwan_price_map_snapshot_jobs(scheduler)
    func, kwargs = scheduled[0]
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True
    with sessions() as db:
        seed(db, 60)
    elapsed = [0]
    calls = []
    monkeypatch.setattr(producer, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    def build(**kw):
        calls.append(kw["stock_id"])
        elapsed[0] += seconds_per_build
        return payload(stock_id=kw["stock_id"])
    first = func(session_factory=sessions, builder=build, clock=lambda: NOW, **kwargs["kwargs"])
    assert first["published"] == first["attempted"] == expected_first
    second = func(session_factory=sessions, builder=build, clock=lambda: NOW, **kwargs["kwargs"])
    assert second["published"] == min(expected_first, 60 - expected_first)
    assert len(calls) == len(set(calls))
    assert first["repair_inspected"] == 0  # All newly produced maps were ready.


def test_existing_history_repair_continues_before_its_stale_snapshot_is_built(sessions, monkeypatch):
    with sessions() as db:
        seed(db, 3)
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(producer, "_repair_after_stock", "")
    monkeypatch.setattr(producer, "read_pending_historical_repair_stocks", lambda *a, **kw: {"2332"})
    resumed = []
    def resume(db, *, stock_id, now):
        resumed.append(stock_id)
        return {"submitted": True}
    monkeypatch.setattr(producer, "continue_existing_historical_input_repair", resume)
    elapsed = [0]
    monkeypatch.setattr(producer, "monotonic", lambda: elapsed[0])
    def build(**kw):
        assert resumed == ["2332"]
        assert kw["stock_id"] == "2330"
        elapsed[0] += 4  # Admission must already have completed.
        return payload(stock_id=kw["stock_id"])
    result = producer.produce_taiwan_price_map_snapshots(session_factory=sessions, builder=build,
        clock=lambda: NOW, batch_size=1)
    assert result["published"] == 1
    assert result["repair_inspected"] == result["repair_submitted"] == 1
    assert resumed == ["2332"]
