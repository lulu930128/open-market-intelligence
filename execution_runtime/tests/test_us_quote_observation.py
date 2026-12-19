import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from threading import Thread
from time import perf_counter
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from execution_runtime import service
from execution_runtime.kgi import KgiSessionOwner
from execution_runtime.us_quote_observation import observe
from scripts import observe_us_quote as collector


class Quote:
    def __init__(self):
        self.labels = {"qtTickv1.US.NVDA"}
        self.sent, self.removed, self.attached = [], [], 0

    def set_cb_all(self, cb):
        self.tick = cb
        self.attached += 1

    def set_cb_event(self, cb):
        self.event = cb

    def get_subscriptions(self):
        return list(self.labels)

    def subscribe_all(self, symbol):
        self.sent.append(symbol)
        self.labels.add("qtAllv1.US." + symbol)
        self.event(NS(event_code="EVENT_SUBSCRIBE_OK", respond_code="Q000", api_id="private",
                      info={"sub_id": "qtAll." + symbol + ".v1", "msg": "private"}))

    def unsubscribe(self, label):
        self.labels.remove(label)
        self.removed.append(label)


def setup():
    q = Quote()
    owner = KgiSessionOwner(None, None, "2026-12-04", None)
    owner._binding = NS(api=NS(USQuote=q), us=True)
    delivered = []
    owner._us_on_price = lambda event, generation: delivered.append(event["close"])
    return NS(session=owner, foreground_operation=lambda _: nullcontext(), _started=True), q, delivered


def row(total, **extra):
    return dict(dict(symbol="NVDA", close="100", volume=1, total_volume=total, suspend=0,
                     delay_time=0, datetime=datetime.now(timezone.utc), best_bid_price="99",
                     best_ask_price="101", account="private"), **extra)


def test_us_sdk_replay_before_subscription_audit_and_transport_loss():
    rt, q, _ = setup()
    replay = [(0, "IDLE")]
    with patch("execution_runtime.kgi.kgi_quote.enable_reconnect", return_value=lambda: replay[0]) as attach:
        desired = [("NVDA", False)]
        assert rt.session.sync_us_prices(desired) == ([], set(desired))
        attach.assert_called_once_with(q, market="US")
        q.event(NS(event_code="EVENT_DISCONNECTED"))
        replay[0] = (1, "PENDING")
        q.event(NS(event_code="EVENT_RECONNECTED"))
        assert rt.session.us_subscription_replay() == "NATIVE_SUBSCRIPTION_REPLAY_PENDING"
        q.labels.remove("qtAllv1.US.NVDA")
        failures, registered = rt.session.sync_us_prices(desired)
        assert not registered and failures[0]["reason"] == "NATIVE_SUBSCRIPTION_REPLAY_PENDING"
        assert q.sent == ["NVDA"]
        q.labels.add("qtAllv1.US.NVDA")
        replay[0] = (1, "COMPLETE")
        assert rt.session.us_subscription_replay() == "NATIVE_SUBSCRIPTION_REPLAY_PENDING"
        assert rt.session.sync_us_prices(desired) == ([], set(desired))
        assert rt.session.us_subscription_replay() is None
        replay[0] = (2, "REJECTED")
        failures, registered = rt.session.sync_us_prices(desired)
        assert not registered and failures[0]["reason"] == "NATIVE_SUBSCRIPTION_TRANSPORT_REJECTED"
        assert q.sent == ["NVDA"] and not q.removed


def test_mixed_batch_inflight_promotion_and_lock():
    rt, q, delivered = setup()
    rt.session.watch_us_price("AAPL")

    def during(_):
        def other():
            rt.session.watch_us_price("AAPL")
            q.tick([row(1), row(2, symbol="AAPL", close="80"), row(2),
                    row(3, symbol="AAPL", close="120")])
        t = Thread(target=other)
        t.start()
        t.join(2)
        assert not t.is_alive()
        assert delivered == ["80", "120"]
        rt.session.watch_us_price("NVDA")
        q.tick(row(3))
    result = observe(rt, "NVDA", 1, wait=during)
    assert result["release"] == "RETAINED_FOR_STRATEGY"
    assert result["callback_count"] == 3 and result["qualified_count"] == 2
    assert result["eligible_regular_stop_count"] == 0
    assert result["subscription_ok_event"] and "private" not in json.dumps(result)
    assert delivered == ["80", "120", "100"] and q.sent == ["AAPL", "NVDA"]
    assert not q.removed and q.attached == 1


def test_book_activity_time_and_release():
    rt, q, delivered = setup()
    t = datetime.now(timezone.utc) - timedelta(seconds=1)

    def during(_):
        q.tick([row(10, volume=0, datetime=t), row(10, datetime=t),
                row(11, datetime=t, suspend=None), row(12, datetime=t, delay_time=900),
                row(13, datetime=t - timedelta(milliseconds=1)), row(14, datetime=t),
                row(15, datetime=t.replace(tzinfo=None)), row(16, datetime=t + timedelta(days=1)),
                row(17, datetime=t, simtrade=1), row(18, datetime=t, suspend=1)])
    result = observe(rt, "NVDA", 1, wait=during)
    assert not delivered and q.removed == ["qtAllv1.US.NVDA"] and q.labels == {"qtTickv1.US.NVDA"}
    assert result["book_count"] == 10 and result["trade_activity_count"] == 8
    assert result["qualified_count"] == 2
    assert result["callbacks"][2]["normalized"]["reason"] == "FRESH_TRADE_PROGRESS"
    assert set(result["callbacks"][6]["normalized"]["candidate_age_seconds"]) == {
        "America/New_York", "UTC", "Asia/Taipei"}
    assert result["callbacks"][4]["normalized"]["reason"] == "SOURCE_BASELINE_OR_REGRESSION"


def test_no_data_is_unknown_and_denial_requires_scope():
    rt, q, _ = setup()
    def event(label):
        q.event(NS(event_code="EVENT_SUBSCRIBE_FAIL", respond_code="S004", info={"sub_id": label}))
    a = observe(rt, "NVDA", 1, wait=lambda _: event("qtAllv1.US.AAPL"))
    b = observe(rt, "NVDA", 1, wait=lambda _: event("qtAllv1.US.NVDA"))
    assert not a["raw_quote_observed"] and a["entitlement"] == "UNKNOWN"
    assert b["entitlement"] == "DENIAL_OBSERVED" and not b["handshake_observed"]


def test_stale_generation_and_borrowed_label():
    rt, q, _ = setup()
    q.labels.add("qtAllv1.US.NVDA")
    def during(_):
        rt.session.generation += 1
        q.tick(row(1))
    result = observe(rt, "NVDA", 1, wait=during)
    assert not result["same_session"] and not result["callback_count"]
    assert not q.sent and not q.removed


def test_late_callback_after_disconnect_is_raw_only():
    rt, q, _ = setup()
    def during(_):
        q.tick(row(1))
        rt.session.disconnected.set()
        q.tick(row(2))
    result = observe(rt, "NVDA", 1, wait=during)
    assert result["callback_count"] == 2 and result["trade_activity_count"] == 1
    assert result["native_count"] == result["qualified_count"] == 0
    assert result["release"] == "SESSION_DISCONNECTED" and not q.removed


def test_control_and_unknown_receipt(tmp_path):
    rt, q, _ = setup()
    req = dict(operation="us-quote-observe", symbol="NVDA", seconds=1)
    assert not service.requires_effect_slot(req)
    with pytest.raises(ValueError):
        service.handle(rt, None, dict(req, action="Sell"), simulation=True, loaded="fixture")
    path = tmp_path / "sample.json"
    s = dict(pid=2, gateway_pid=1, environment="PRODUCTION", source_matches=True, desired="ONLINE",
             actual="ONLINE", connected=True, scheduled_online=True, strategy_effects=False)
    now = datetime.now(timezone.utc)
    with patch.object(collector, "status", return_value=s), patch.object(
            collector, "ledger", return_value=({}, {"NVDA"})), patch.object(
            collector, "rpc", side_effect=TimeoutError) as rpc:
        for _ in range(2):
            collector.collect(now, now + timedelta(seconds=10), 1, path)
        pinned = tmp_path / "pinned.json"
        collector.collect(now, now + timedelta(seconds=10), 1, pinned, only_symbol="NVDA")
        assert json.loads(pinned.read_text())["reason"] == "STRATEGY_CONFLICT"
        late = tmp_path / "late.json"
        collector.collect(now, now + timedelta(seconds=10), 120, late, only_symbol="AAPL")
        assert json.loads(late.read_text())["reason"] == "WINDOW_MISSED"
        rpc.assert_called_once_with("us-quote-observe", 1, expected_market_pid=2, symbol="AAPL", seconds=1)
    assert json.loads(path.read_text())["state"] == "RESULT_UNKNOWN"


def test_callback_cost_and_order():
    rt, q, delivered = setup()
    rt.session.watch_us_price("AAPL")
    batch = [r for i in range(2000) for r in (row(i, symbol="AAPL", close=str(i)), row(i))]
    def run():
        start = perf_counter()
        q.tick(batch)
        return perf_counter() - start
    baseline = run()
    elapsed = []
    result = observe(rt, "NVDA", 1, wait=lambda _: elapsed.append(run()))
    assert delivered == [str(i) for i in range(2000)] * 2
    assert result["callback_count"] == 2000 and result["volume_advances"] == 1999
    print("4000 mixed callbacks seconds", baseline, elapsed[0], "snapshot ns", result["snapshot_ns"])
