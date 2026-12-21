"""Real APScheduler state machine, fake time/execution; no running scheduler threads."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_SUBMITTED
from apscheduler.executors.base import BaseExecutor
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers import base as aps_base

from app.jobs import scheduler as owner
from app.market import indices, tw_current_market_operations, tw_current_market_platform


T0 = datetime(2026, 10, 15, 1, 0, tzinfo=timezone.utc)
JOB = "taiwan_market_breadth_summary_collector"


class HeldExecutor(BaseExecutor):
    def __init__(self):
        super().__init__()
        self.submitted = []

    def _do_submit_job(self, job, run_times):
        self.submitted.append((job.id, run_times))


class ManualScheduler(BaseScheduler):
    def wakeup(self):
        pass

    def shutdown(self, wait=True):
        super().shutdown(wait)


@pytest.fixture
def scheduler_case(monkeypatch):
    created = []

    def make(interval):
        monkeypatch.setattr(owner.settings, "enable_taiwan_market_breadth_scheduler", True)
        monkeypatch.setattr(owner.settings, "enable_taiwan_market_index_scheduler", False)
        monkeypatch.setattr(owner.settings, "scheduler_taiwan_market_breadth_interval_seconds", interval)
        executor = HeldExecutor()
        scheduler = ManualScheduler(executors={"default": executor}, timezone=timezone.utc)
        assert owner._add_taiwan_market_index_collector_job(scheduler)
        other = scheduler.get_job(JOB + "_tpex")
        assert other.kwargs == {"venue": "TPEX"}
        assert other.next_run_time - scheduler.get_job(JOB).next_run_time == timedelta(seconds=interval / 2)
        for job in scheduler.get_jobs():
            if job.id != JOB:
                scheduler.remove_job(job.id)
        job = scheduler.get_job(JOB)
        assert job.func is owner.collect_taiwan_market_breadth_summary
        assert job.max_instances == 1 and job.coalesce is True
        assert job.trigger.interval.total_seconds() == max(interval, 30)
        job.modify(next_run_time=T0)
        events = []
        scheduler.add_listener(events.append, EVENT_JOB_MAX_INSTANCES | EVENT_JOB_SUBMITTED)
        scheduler.start()
        created.append(scheduler)

        def tick(seconds):
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return (T0 + timedelta(seconds=seconds)).astimezone(tz)
            monkeypatch.setattr(aps_base, "datetime", Clock)
            scheduler._process_jobs()

        return scheduler, executor, events, tick

    yield make
    for scheduler in created:
        scheduler.shutdown()


@pytest.mark.parametrize("interval,skipped", [(30, 1), (60, 0)])
def test_40_second_sequential_pair_skips_30_tick_but_not_60(scheduler_case, interval, skipped):
    scheduler, executor, events, tick = scheduler_case(interval)
    tick(0)
    tick(30)  # Pair is still executing; executor holds its one instance.
    executor._run_job_success(JOB, [])  # Pair finishes before next 60-second tick.
    tick(60)
    assert [times for _, times in executor.submitted] == [[T0], [T0 + timedelta(seconds=60)]]
    assert sum(e.code == EVENT_JOB_MAX_INSTANCES for e in events) == skipped
    assert scheduler.get_job(JOB).next_run_time == T0 + timedelta(seconds=60 + interval)


@pytest.mark.parametrize("interval,last_due", [(30, 90), (60, 60)])
def test_delayed_scheduler_wakeup_coalesces_due_times_without_overlap(scheduler_case, interval, last_due):
    _, executor, events, tick = scheduler_case(interval)
    tick(95)  # Scheduler itself was delayed; no job was previously submitted.
    assert executor.submitted == [(JOB, [T0 + timedelta(seconds=last_due)])]
    assert [e.code for e in events] == [EVENT_JOB_SUBMITTED]


@pytest.mark.parametrize("interval,maximum,expected", [
    (None, 60, 60), (60, 60, 45), (30, 60, 15), (60, 20, 20), (120, 60, 60),
])
def test_scheduled_scan_leaves_time_for_publication(monkeypatch, interval, maximum, expected):
    ops = tw_current_market_operations
    monkeypatch.setattr(ops, "read_breadth_price_states", lambda *a, **k: {})
    monkeypatch.setattr(ops, "read_twse_mis_current_breadth", lambda venue, budget, **k: budget)
    _, executor = ops.build_current_market_executors(
        object(), clock=lambda: T0, breadth_interval_seconds=interval)
    adapter, = executor._adapters.values()
    assert adapter._reader("TWSE", maximum) == expected


def test_direct_collector_serializes_venues_then_persists(monkeypatch):
    phases = []

    class LockTrace:
        def __enter__(self):
            phases.append("summary_lock_enter")
        def __exit__(self, *args):
            phases.append("summary_lock_exit")

    db = SimpleNamespace(info={}, commit=lambda: phases.append("derived_commit"),
                         rollback=lambda: pytest.fail("unexpected rollback"),
                         close=lambda: phases.append("close"))
    monkeypatch.setattr(owner, "SessionLocal", lambda: db)
    monkeypatch.setattr(owner, "is_taiwan_index_live_refresh_window", lambda now: True)
    monkeypatch.setattr(indices, "_SUMMARY_REFRESH_LOCK", LockTrace())
    monkeypatch.setattr(tw_current_market_operations, "build_current_market_executors", lambda *a, **k: (None, object()))

    from app.market.tw_current_market_transaction import TaiwanCurrentMarketTransaction
    monkeypatch.setattr(TaiwanCurrentMarketTransaction, "persist_market_breadth_acquisition",
                        lambda *a: phases.append("callback"))

    def acquire(*args, venue, transaction_port, **kwargs):
        phases.extend([f"{venue}_start", f"{venue}_finish"])
        transaction_port.persist_market_breadth_acquisition(None, None)
        return SimpleNamespace(limitations=[])

    monkeypatch.setattr(tw_current_market_platform, "refresh_taiwan_current_breadth", acquire)
    monkeypatch.setattr(indices, "_shared_current_market_summary", lambda *a, **k: {"warnings": []})
    monkeypatch.setattr(owner, "attach_current_market_lineage_to_stock_rows", lambda *a, **k: [])
    for name in ("stage_taiwan_market_minute_state", "persist_taiwan_intraday_stock_states"):
        monkeypatch.setattr(owner, name, lambda *a, **k: {})
    owner.collect_taiwan_market_breadth_summary()
    assert phases == ["TWSE_start", "TWSE_finish", "summary_lock_enter", "callback", "summary_lock_exit", "TPEX_start", "TPEX_finish", "summary_lock_enter", "callback", "summary_lock_exit", "derived_commit", "close"]


def test_collector_qualifies_derived_views_at_acquisition_completion(monkeypatch):
    clock = [T0]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)
    monkeypatch.setattr(owner, "datetime", Clock)
    monkeypatch.setattr(owner, "is_taiwan_index_live_refresh_window", lambda now: True)
    db = SimpleNamespace(info={}, commit=lambda: None, rollback=lambda: pytest.fail("rollback"), close=lambda: None)
    monkeypatch.setattr(owner, "SessionLocal", lambda: db)
    def acquire(**kwargs):
        clock[0] += timedelta(seconds=80)
        return {}
    monkeypatch.setattr(owner, "refresh_current_market_breadth_snapshots", acquire)
    monkeypatch.setattr(owner, "attach_current_market_lineage_to_stock_rows", lambda **kwargs: [])
    observed = []
    def persist(*args, now, **kwargs):
        observed.append(now)
        return {}
    monkeypatch.setattr(owner, "stage_taiwan_market_minute_state", persist)
    monkeypatch.setattr(owner, "persist_taiwan_intraday_stock_states", persist)
    owner.collect_taiwan_market_breadth_summary()
    assert observed == [T0 + timedelta(seconds=80)] * 2
