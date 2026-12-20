"""Offline regional owner, production HTTP/control and SDK-shaped callbacks."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from fastapi import FastAPI
import json

from offline_plan_http import OfflineClient
import g3_offline_guard

g3_offline_guard.install()

from app.research.exit_plan_service import ExitPlanService
from app.routers.conditional_candidates import router
from execution_runtime.application import ExecutionApplication
from execution_runtime.headless import dispatch
from execution_runtime.market_routing import route
from execution_runtime.runtime import ExecutionRuntime
from execution_runtime.tests.fake_sdk import Frame
from execution_runtime.tests.fake_us_sdk import DualFactory, US_ACCOUNT, SYMBOL
from execution_runtime.tests.test_us_quote_observation import Quote


class Desk:
    def __init__(self, path):
        self.path = path
        self.clock = datetime(2026, 10, 29, 14, tzinfo=timezone.utc)
        self.factory = DualFactory()
        self.shares = 0
        self.quote = Quote()
        self.broker = self.factory.us
        self.broker.StockPositionReport = lambda: Frame(
            [
                dict(
                    symbol=SYMBOL,
                    Qty=self.shares,
                    market="US",
                    currency="USD",
                    customer_id=US_ACCOUNT,
                )
            ],
            {"symbol", "Qty", "currency"},
        )
        self.broker.get_position = lambda: Frame(
            [dict(symbol=SYMBOL, market="US", quantity_td=self.shares)],
            {"symbol", "market", "quantity_td"},
        )

    def open(self, *, worker=False, clock=None):
        day = self.clock.date().isoformat()
        self.factory.us_day = self.factory.tw_day = day

        def binding():
            b = self.factory()
            b.api.USQuote = self.quote
            return replace(
                b,
                account_id=US_ACCOUNT,
                us=replace(b.us, environment="PRODUCTION", report_timezone=None),
                native_session=True,
            )

        self.rt = ExecutionRuntime(
            self.path,
            market="US",
            account_id=US_ACCOUNT,
            trade_date=day,
            session_factory=binding,
            clock=clock or (lambda: self.clock),
            strategy_effects=False,
            native_prices=True,
        )
        # The test advances the real coordinator at exact broker event boundaries.
        with (
            nullcontext() if worker else patch("execution_runtime.runtime.Thread.start")
        ):
            self.rt.start()
        if not worker:
            self.rt._strategy_worker = None

        def control(request):
            return route(
                request,
                lambda market, r: dispatch(
                    ExecutionApplication(self.rt),
                    r["request"],
                    selected_account=US_ACCOUNT,
                ),
                ("US",),
                state_path=self.path.parent,
                simulation=False,
            )

        self.service = ExitPlanService(control=control)
        app = FastAPI()
        app.include_router(router, prefix="/api/research/conditional-candidates")
        self.http = OfflineClient(app)
        self.rt._watch_strategy_prices()

    def api(self, method, path="", payload=None):
        url = "/api/research/conditional-candidates/trade-plans" + path + "?market=US"
        with patch("app.routers.exit_plans.ExitPlanService", return_value=self.service):
            response = self.http.request(method, url, payload)
        result = response.json()
        assert 200 <= response.status_code < 300, result
        return result

    def arm(self, *, pump=True, targets=True, quantity=20, after_tp1_stop=None):
        catalog = self.api("GET")
        assert (catalog["market"], catalog["contract"]) == ("US", "omi.trade-plans.v1")
        plan = dict(
            plan_id="same-id",
            market="US",
            venue="US",
            lot="Shares",
            position_type="cash",
            settlement_mode="MUT",
            account_ref=catalog["account_ref"],
            symbol=SYMBOL,
            valid_from=self.clock.date().isoformat(),
            entry_limit="100",
            quantity=quantity,
            stop_loss="95",
            targets=[
                dict(limit_price="110", quantity=10),
                dict(limit_price="115", quantity=10),
            ],
        )
        if not targets:
            plan["targets"] = []
        if after_tp1_stop:
            plan["after_tp1_stop"] = after_tp1_stop
        draft = self.api("POST", payload=plan)
        assert draft["plan"]["market"] == "US" and not self.broker.attempts
        result = self.api(
            "POST",
            "/same-id/arm",
            dict(
                request_id="arm-one",
                expected_revision=draft["revision"],
                expected_digest=draft["digest"],
            ),
        )
        assert result["plan"]["market"] == "US"
        if pump:
            self.pump()
        return self.api("GET", "/same-id")

    def pump(self):
        with self.rt.operation("_coordinate_strategies"):
            self.rt._coordinate_strategies(
                priority_stop=self.rt._protection_pending.is_set()
            )
            self.rt._protection_pending.clear()
        self.rt._watch_strategy_prices()

    def report(self, row, filled, balance):
        self.broker.rows[row]["exe_qty"] = str(filled)
        self.shares = balance
        self.rt.reconcile()

    def tick(self, price, total, at=None, bid="93.50"):
        self.quote.tick(
            dict(
                symbol=SYMBOL,
                close=price,
                volume=1,
                total_volume=total,
                delay_time=0,
                datetime=at or self.clock,
                best_bid_price=bid,
                best_bid_volume="5",
            )
        )


@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path / "isolated.us.sqlite")
    d.open()
    try:
        yield d
    finally:
        d.rt.close()


def offline_draft(d, **overrides):
    d.rt.session.disconnected.set()
    plan = dict(plan_id="offline", market="US", venue="US", lot="Shares",
                position_type="cash", settlement_mode="TWD", symbol=SYMBOL,
                account_ref=d.api("GET")["account_ref"], quantity=2,
                valid_from=d.clock.date().isoformat(), entry_limit="715.00",
                stop_loss="645.00", targets=[dict(limit_price=p, quantity=1)
                                            for p in ("850.00", "900.00")])
    draft = d.api("POST", payload={**plan, **overrides})
    return dict(request_id="offline-arm", expected_revision=draft["revision"],
                expected_digest=draft["digest"])


@pytest.mark.parametrize("currency", ["TWD", "MUT"])
def test_disconnected_entry_authorization(desk, currency):
    d = desk
    d.clock = d.clock.replace(hour=9)
    consent = offline_draft(d, settlement_mode=currency)
    armed = d.api("POST", "/offline/arm", consent)
    assert armed["state"] == "ARMED" and not armed["orders"]
    assert "SESSION_UNAVAILABLE" in armed["reasons"] and not armed["protection_ready"]
    assert d.api("POST", "/offline/arm", consent)["revision"] == armed["revision"]
    d.clock = d.clock.replace(hour=10)
    assert d.rt.connection_status()["schedule"]["markets"]["US"]["reason"] == "US_PLAN_PREORDER"
    d.pump()
    assert not d.broker.attempts
    d.rt.close()
    d.open()
    d.pump()
    d.pump()
    assert [(a["currency"], a["qty"], a["price"], a["action"]) for a in d.broker.attempts] == [
        (currency, 2, 715.0, "Buy")]
    assert d.rt.verify()


def test_disconnected_resume_and_inventory_conflict(desk):
    from execution.contracts import ExecutionRejected

    d = desk
    consent = offline_draft(d)
    with patch.object(d.rt, "_current_inventory", return_value={"account_ref": "other"}):
        with pytest.raises(ExecutionRejected, match="TRADE_SCOPE_MISMATCH"):
            d.rt.trade_change("offline", "arm", consent)
    row = d.api("POST", "/offline/arm", consent)
    for action, state in [("pause", "PAUSED"), ("resume", "ARMED")]:
        row = d.api("POST", "/offline/" + action, dict(
            request_id=action, expected_revision=row["revision"], expected_digest=row["digest"]))
        assert row["state"] == state
    assert not d.broker.attempts


@pytest.mark.parametrize("case", ["held", "wrong_account", "missing_account", "stale"])
def test_disconnected_arm_rejects_invalid_scope_or_consent(desk, case):
    from execution.contracts import ExecutionRejected

    d = desk
    consent = offline_draft(d, **(dict(position_id="held", entry_limit=None) if case == "held" else {}))
    if case == "stale":
        consent["expected_digest"] = "0" * 64
    account = {"wrong_account": "different", "missing_account": None}.get(case, US_ACCOUNT)
    code = "STALE_TRADE_REVISION" if case == "stale" else "TRADE_SCOPE_MISMATCH"
    with patch.object(d.rt, "account_id", account), pytest.raises(ExecutionRejected, match=code):
        d.rt.trade_change("offline", "arm", consent)
    assert d.api("GET", "/offline")["state"] == "DRAFT" and not d.broker.attempts


def test_qualified_report_customer_and_plan_desk_lineage(tmp_path, monkeypatch):
    import sys
    from execution_runtime.tests import fake_us_sdk

    account, branch = "0123456", "9876"
    monkeypatch.setattr(fake_us_sdk, "US_ACCOUNT", account)
    monkeypatch.setattr(sys.modules[__name__], "US_ACCOUNT", account)
    d = Desk(tmp_path / "rtx.us.sqlite")
    d.open()
    try:
        p = d.arm(targets=False)
        eid = p["orders"][0]["execution_id"]
        row = d.broker.rows[0]
        row.update(customer_id=branch + account, trade_date="2026/10/29 00:00:00")
        def bind():
            b = d.rt.session._binding
            d.rt.session._binding = replace(b, us=replace(b.us, report_customer_id=branch + account))
        bind()
        original = dict(row)
        assert d.api("GET","/same-id")["entry_state"] == "RECONCILING"
        for changes in (dict(customer_id="9999" + account), dict(trade_date="2026/10/28 00:00:00"),
                        dict(orig_seqnum="different"), dict(price=101)):
            row.update(changes)
            d.rt.reconcile()
            assert d.api("GET","/same-id")["orders"][0]["filled_shares"] is None
            row.update(original)
        d.rt.reconcile()
        d.pump()
        detail = d.rt.desk_order("US", eid)
        assert detail["trade_plan_id"] == "same-id" and detail["protection"] is None
        assert (detail["execution"]["state"],detail["execution"]["confirmed_filled_shares"]) == ("ACCEPTED",0)
        assert d.rt.readback()["broker_orders"][0]["execution_id"] == eid
        assert d.rt.readback()["broker_orders"][0]["account_basis"] == "BOUND_BROKER_AND_ACCOUNT"
        assert d.api("GET","/same-id")["entry_state"] == "WAITING_FILL"
        with pytest.raises(ValueError, match="TRADE_PLAN_ORDER_USE_PLAN_CONTROL"):
            d.rt.desk_cancel("US", eid)
        row.update(exe_qty="8")
        d.report(0,8,8)
        d.rt.close()
        d.open()
        bind()
        d.rt.reconcile()
        d.pump()
        assert d.api("GET","/same-id")["entry_filled"] == 8
        assert len(d.broker.attempts) == 1 and d.broker.cancels == []
        d.rt.verify()
    finally:
        d.rt.close()


def test_failed_new_order_report_does_not_retry_same_revision(desk):
    d = desk
    eid = d.arm(targets=False)["orders"][0]["execution_id"]
    d.broker.rows[0].update(order_err_code="1564", sales_status_code="3", exe_qty="0")
    d.rt.reconcile()
    d.pump()
    assert d.rt.desk_order("US",eid)["execution"]["state"] == "REJECTED"
    assert d.rt.readback()["broker_orders"][0]["broker_status"] == "REJECTED"
    assert len(d.broker.attempts) == 1


def test_discovery_uses_the_same_full_report_identity_as_the_sdk():
    from types import SimpleNamespace as NS
    from execution_runtime.native import NativeSessionFactory
    from execution_runtime.tests.fake_us_sdk import FakeUs, US_SDK
    factory = object.__new__(NativeSessionFactory)
    factory.settings = NS(us_account="1234567")
    factory._selected_us_account = None
    sub = FakeUs()
    seen = []
    api = NS(set_SubAccount=seen.append, SubOrder=sub, SubAccount=sub)
    chosen = dict(account="1234567", account_flag="複委託", broker_id="9876")
    binding = factory._bind_us(api, US_SDK, [chosen])
    assert seen == ["1234567"]
    assert binding.report_account_matches("98761234567")
    assert not binding.report_account_matches("00001234567")
    assert not binding.report_account_matches("1234567")
    with pytest.raises(ValueError,match="AMBIGUOUS"):
        factory._bind_us(api, US_SDK, [chosen, dict(chosen, broker_id="0000")])
    assert len(seen) == 1


def test_monitor_includes_held_shares_net_of_working_sells(desk):
    d = desk
    d.arm()
    d.report(0, 20, 20)
    d.pump()
    d.shares = 0
    d.rt.reconcile()
    d.rt._watch_strategy_prices()
    pos, = d.api("GET")["positions"]
    assert (pos["broker_raw_quantity"], pos["included_sell_quantity"], pos["executable_quantity"]) == (0, 20, 0)
    monitor = d.rt.holding_monitor(details=True)
    assert monitor["observed_held_quote_count"] == monitor["registered_held_quote_count"] == 1
    assert monitor["qualified_held_quote_count"] == 0
    assert not monitor["inventory_complete"]
    d.tick("100", 99)
    d.tick("100", 100)
    assert d.rt.holding_monitor()["qualified_held_quote_count"] == 1
    assert len(d.broker.attempts) == 3 and not d.broker.cancels
    # A later ambiguous order report cannot inherit the previous balance.
    d.broker.rows.append(dict(d.broker.rows[1], qty=9))
    d.clock += timedelta(seconds=1)
    d.rt.reconcile()
    d.rt._watch_strategy_prices()
    assert d.rt.holding_monitor()["observed_held_quote_count"] == 0


def test_net_qty_with_manual_shares_restart_and_stop(desk):
    d = desk
    d.arm()
    d.broker.rows.append(dict(d.broker.rows[0], orderno="manual", orig_seqnum="buy", exe_qty="20"))
    d.report(0, 20, 40)
    d.pump()
    assert len(d.broker.attempts) == 3
    d.shares = 20
    d.rt.reconcile()
    pos, = d.api("GET")["positions"]
    assert (pos["broker_raw_quantity"], pos["broker_reported_quantity"],
            pos["managed_quantity"], pos["unmanaged_quantity"],
            pos["open_order_reserved_quantity"], pos["executable_quantity"]) == (20, 40, 20, 20, 20, 20)
    d.rt.close()
    d.open()
    d.rt.reconcile()
    d.pump()
    assert len(d.broker.attempts) == 3
    d.broker.rows.append(dict(d.broker.rows[0], orderno="outside", orig_seqnum="sell", BuySell="S"))
    d.shares = 0
    d.rt.reconcile()
    d.tick("100", 99)
    d.tick("100", 100)
    catalog = d.api("GET")
    pos, = catalog["positions"]
    assert (pos["broker_reported_quantity"], pos["managed_quantity"], pos["executable_quantity"]) == (20, 20, 0)
    assert catalog["plans"][0]["stop_monitoring_ready"]
    d.report(2, 3, 0)
    assert d.api("GET", "/same-id")["managed_quantity"] == 17
    d.tick("94", 101)

    def cancel(origin):
        row = next(r for r in d.broker.rows if r["orig_seqnum"] == origin)
        row["action"] = "1"
        d.shares += int(row["qty"]) - int(row["exe_qty"])
        d.broker.cancels.append(origin)
        return d.broker.trades[origin]

    d.broker.cancel_order = cancel
    d.pump()
    assert len(d.broker.cancels) == 2 and len(d.broker.attempts) == 4
    assert (d.broker.attempts[-1]["action"], d.broker.attempts[-1]["qty"]) == ("Sell", 17)
    d.rt.verify()


@pytest.mark.parametrize("issue", ["quantity", "duplicate", "invalid", "wrong_day", "stale_release"])
def test_reserved_shares_not_retired_on_inconsistent_reads(desk, issue):
    d = desk
    d.arm()
    d.report(0, 20, 20)
    d.pump()
    d.shares = 0
    d.rt.reconcile()
    assert d.api("GET", "/same-id")["managed_quantity"] == 20
    if issue == "quantity":
        d.broker.get_position = lambda: Frame([], {"symbol", "market", "quantity_td"})
    elif issue == "duplicate":
        d.broker.rows.append(dict(d.broker.rows[1], qty=9))
    elif issue == "invalid":
        d.broker.rows.append(dict(d.broker.rows[1], orderno=""))
    elif issue == "wrong_day":
        d.broker.rows[1]["trade_date"] = "2026/10/28 10:00:00"
    else:
        for row in d.broker.rows[1:]:
            row["action"] = "1"
    d.rt.reconcile()
    pos, = d.api("GET")["positions"]
    assert pos["broker_reported_quantity"] is None and pos["executable_quantity"] is None
    assert pos["last_verified_quantity"] == 20 and not any(pos["retired"].values())
    assert len(d.broker.attempts) == 3


def test_us_tp1_full_fill_moves_protection(desk):
    desk.arm(after_tp1_stop="104")
    desk.report(0, 20, 20)
    desk.pump()
    desk.report(1, 5, 15)
    assert desk.api("GET", "/same-id")["effective_stop_loss"] == "95"
    desk.report(1, 10, 10)
    assert desk.api("GET", "/same-id")["effective_stop_loss"] == "104"
    desk.tick("108", 100)
    desk.tick("103", 101)
    desk.pump()
    assert desk.api("GET", "/same-id")["stop_triggered"]


def test_http_to_partial_protection_and_stop(desk):
    d = desk
    p = d.arm()
    assert [(x["action"], x["qty"], x["price"]) for x in d.broker.attempts] == [
        ("Buy", 20, 100)
    ], p
    d.report(0, 8, 8)
    d.pump()
    assert [(x["qty"], x["price"]) for x in d.broker.attempts[1:]] == [(8, 110)]
    d.report(0, 20, 20)
    d.pump()
    assert [(x["qty"], x["price"]) for x in d.broker.attempts[1:]] == [
        (8, 110),
        (2, 110),
        (10, 115),
    ]
    delayed = d.clock - timedelta(seconds=60)
    d.tick("100", 100, delayed)
    d.tick("94", 101, delayed, bid=None)

    def cancel(original):
        # Book update while priority cancellation owns the lane.
        d.quote.tick(dict(symbol=SYMBOL, datetime=delayed, delay_time=60, volume=0,
                          total_volume=101, best_bid_price="93.50", best_bid_volume=5))
        i = int(original.split("-")[-1]) - 1
        if i == 1:
            d.broker.rows[i]["exe_qty"] = "3"
            d.shares = 17
        d.broker.rows[i]["action"] = "1"
        d.broker.cancels.append(original)
        return d.broker.trades[original]

    d.broker.cancel_order = cancel
    d.pump()
    result = d.api("GET", "/same-id")
    assert result["stop_triggered"] and result["plan"]["market"] == "US"
    assert len(d.broker.cancels) == 3 and len(d.broker.attempts) == 5
    assert d.broker.attempts[-1] == dict(
        action="Sell",
        symbol=SYMBOL,
        qty=17,
        price=93.5,
        currency="MUT",
        name="omi_execution_us",
    )
    assert result["entry_filled"] == 20 and all(
        not o["fills"] for o in result["orders"]
    )
    d.rt.verify()
    d.rt.close()
    d.open()
    d.pump()
    assert len(d.broker.attempts) == 5


@pytest.mark.parametrize("filled", [0, 1, 2])
def test_us_local_expiry_and_taipei_preorder(desk, monkeypatch, filled):
    d = desk
    d.arm(targets=False, quantity=2)
    d.report(0, filled, filled)
    d.clock = d.clock.replace(hour=20, minute=59, second=59)
    before = d.api("GET", "/same-id")
    assert not before["orders"][0]["rod_expired"]
    assert before["entry_reserved"] == 2 - filled
    d.clock += timedelta(seconds=1)
    d.pump()
    view = d.api("GET", "/same-id")
    order, = view["orders"]
    assert order["rod_expired"] and order["rollover_fill_gap"] is None
    assert order["rod_local_release"] == (filled < 2)
    assert order["terminal_proven"] == (filled == 2)
    assert view["entry_reserved"] == 0 and view["entry_remaining"] == 2 - filled
    assert view["entry_filled"] == view["managed_quantity"] == filled
    assert len(d.broker.attempts) == 1 and not d.broker.cancels
    d.rt.close()
    d.clock = d.clock.replace(day=30, hour=9, minute=59, second=59)
    d.broker.rows.clear()
    d.broker.trades.clear()
    monkeypatch.setattr("execution_runtime.tests.fake_us_sdk.DAY", "2026-10-30")
    d.open()
    d.pump()
    assert not d.rt.connection_status()["schedule"]["required_online"]
    assert d.rt._next_protection_wake() == 1
    assert len(d.broker.attempts) == 1
    d.clock += timedelta(seconds=1)
    if filled < 2:
        assert d.rt.connection_status()["schedule"]["markets"]["US"]["reason"] == "US_PLAN_PREORDER"
    d.pump()
    d.rt.reconcile()
    d.pump()
    d.rt.verify()
    d.rt.close()
    d.open()
    d.clock = d.clock.replace(hour=14)
    d.pump()
    assert [(o["action"], o["qty"], o["price"]) for o in d.broker.attempts] == (
        [("Buy", 2, 100)] + ([("Buy", 2 - filled, 100)] if filled < 2 else []))
    assert not d.broker.cancels


def test_late_us_fill_reduces_next_entry_before_preorder(desk, monkeypatch):
    d = desk
    d.arm(targets=False, quantity=2)
    d.report(0, 0, 0)
    d.clock = d.clock.replace(hour=21)
    assert d.api("GET", "/same-id")["entry_remaining"] == 2
    d.report(0, 1, 1)
    assert d.api("GET", "/same-id")["entry_remaining"] == 1
    d.rt.close()
    d.clock = d.clock.replace(day=30, hour=10)
    monkeypatch.setattr("execution_runtime.tests.fake_us_sdk.DAY", "2026-10-30")
    d.broker.rows.clear()
    d.broker.trades.clear()
    d.open()
    d.pump()
    assert [o["qty"] for o in d.broker.attempts] == [2, 1]
    assert not d.broker.cancels


def test_conflicting_new_order_status_survives_empty_next_day(desk):
    d = desk
    d.arm(targets=False, quantity=2)
    d.report(0, 0, 0)
    d.broker.rows[0].update(sales_status_code="3", order_err_code="1564")
    d.rt.reconcile()
    d.rt.close()
    d.clock = d.clock.replace(day=30, hour=10)
    d.broker.rows.clear()
    d.broker.trades.clear()
    d.open()
    d.pump()
    view = d.api("GET", "/same-id")
    assert view["entry_state"] == "RECONCILING"
    assert view["entry_reserved"] == 2 and not view["orders"][0]["rod_local_release"]
    assert len(d.broker.attempts) == 1


def test_preorder_calendar_and_rod_cutoff():
    from execution_runtime.us_plan import preorder_open, rod_release_at
    from market_sessions.us import regular_window

    for day, cutoff in (("2026-10-29", 21), ("2026-12-15", 22), ("2026-12-24", 19)):
        when = datetime.fromisoformat(day).date()
        assert preorder_open(when).astimezone(timezone.utc).hour == 10
        assert rod_release_at(day) == datetime.fromisoformat(f"{day}T{cutoff}:00:00+00:00")
        assert preorder_open(when) < regular_window(when)[0]
    assert rod_release_at("2026-12-25") is None


def test_preorder_paused_and_holiday_never_rebuy(desk):
    d = desk
    old = d.arm(targets=False, quantity=2)
    d.report(0, 0, 0)
    d.api("POST", "/same-id/pause", dict(request_id="pause",
          expected_revision=old["revision"], expected_digest=old["digest"]))
    d.rt.close()
    d.broker.rows.clear()
    d.broker.trades.clear()
    d.clock = d.clock.replace(day=30, hour=10)
    d.open()
    d.pump()
    assert not d.rt.connection_status()["schedule"]["required_online"]
    view = d.api("GET", "/same-id")
    assert view["entry_state"] == "PAUSED" and view["entry_reserved"] == 0
    d.rt.close()
    d.clock += timedelta(days=1)
    d.open()
    d.api("POST", "/same-id/resume", dict(request_id="resume",
          expected_revision=view["revision"], expected_digest=view["digest"]))
    d.pump()
    assert not d.rt.connection_status()["schedule"]["required_online"]
    assert len(d.broker.attempts) == 1 and not d.broker.cancels


@pytest.mark.parametrize("final", [0, 10])
def test_overnight_missing_or_conflicting_total_requires_reconciliation(desk, final):
    d = desk
    d.arm(targets=False)
    first = 8 if final else 0
    original = dict(d.broker.rows[0])
    if first:
        d.broker.deals = [dict(customer_id=US_ACCOUNT, market="US", symbol=SYMBOL,
                              orderno=original["orderno"], trade_date="2026/10/29 15:55:00",
                              exe_qty=10, exe_price="100")]
        d.report(0, first, first)
        d.broker.deals.clear()
    else:
        # No accepted cumulative evidence, even if the SDK returned an order number.
        d.broker.rows.clear()
    d.rt.close()
    d.clock += timedelta(days=1)
    d.broker.rows.clear()
    d.broker.trades.clear()
    d.open()
    d.pump()
    view = d.api("GET", "/same-id")
    assert len(d.broker.attempts) == 1
    assert view["orders"][0]["rollover_fill_gap"] == "US_FINAL_QUANTITY_UNVERIFIED"
    # Same original row's date is its order timestamp, not its terminal as-of.
    if final:
        deals = [
            dict(
                customer_id=US_ACCOUNT,
                market="US",
                symbol=SYMBOL,
                orderno=original["orderno"],
                trade_date="2026/10/29 " + at,
                exe_qty=5,
                exe_price="100",
            )
            for at in ("10:00:00", "15:55:00")
        ]
        d.broker.deals = [*deals, deals[-1]]
        d.broker.rows.append(dict(original, sales_status_code="4"))
        d.rt.reconcile()
        d.pump()
        assert d.api("GET", "/same-id")["orders"][0]["rollover_fill_gap"]
        assert len(d.broker.attempts) == 1
        d.broker.rows.clear()
        d.broker.deals.clear()
    original.update(sales_status_code="4", exe_qty=str(final))
    d.shares = final
    d.broker.rows.append(original)
    d.rt.reconcile()
    d.pump()
    view = d.api("GET", "/same-id")
    assert view["orders"][0]["rollover_fill_gap"] is None
    assert view["entry_filled"] == final
    assert [(r["action"], r["qty"]) for r in d.broker.attempts] == [
        ("Buy", 20),
        ("Buy", 20 - final),
    ]
    d.rt.close()
    d.open()
    d.pump()
    assert len(d.broker.attempts) == 2


@pytest.mark.parametrize("initial_bid", [None, "93.50"])
def test_open_timer_callback_and_stop_without_manual_pump(tmp_path, initial_bid):
    d = Desk(tmp_path / "worker.us.sqlite")
    d.clock = d.clock.replace(hour=9, minute=59, second=58)
    start = monotonic()

    def clock():
        return d.clock + timedelta(seconds=monotonic() - start)

    def until(condition):
        deadline = monotonic() + 10
        while not condition() and monotonic() < deadline:
            sleep(0.02)
        assert condition(), (
            d.rt.strategy_error,
            d.rt.callback_error,
            d.broker.attempts,
        )

    d.open(worker=True, clock=clock)
    try:
        d.arm(pump=False)
        assert not d.broker.attempts
        until(lambda: len(d.broker.attempts) == 1)
        d.broker.rows[0]["exe_qty"] = "8"
        d.shares = 8
        d.broker.event(d.broker.order_event())
        until(lambda: len(d.broker.attempts) == 2)
        assert d.broker.attempts[1]["qty"] == 8
        d.clock += timedelta(hours=4)

        def cancel(origin):
            i = int(origin.split("-")[-1]) - 1
            if i == 0:
                d.broker.rows[i]["action"] = "1"
            d.broker.cancels.append(origin)
            d.broker.event(d.broker.order_event(origin, task="CancelOrder"))
            return d.broker.trades[origin]

        d.broker.cancel_order = cancel
        until(lambda: hasattr(d.quote, "tick"))
        d.tick("100", 100, clock())
        d.tick("94", 101, clock(), bid=initial_bid)
        until(lambda: len(d.broker.cancels) == 2)
        d.clock += timedelta(seconds=8)
        assert len(d.broker.attempts) == 2
        d.broker.rows[1]["action"] = "1"
        d.broker.event(d.broker.order_event("original-2", task="CancelOrder"))
        until(
            lambda: "US_STOP_FRESH_BID_REQUIRED" in d.api("GET", "/same-id")["reasons"]
        )
        assert len(d.broker.attempts) == 2
        # A valid book-only update prices the already latched STOP. No new trade
        # is needed to release a stale/missing bid after the cancellations.
        d.quote.tick(
            dict(
                symbol=SYMBOL,
                datetime=clock(),
                delay_time=0,
                close=99,
                volume=0,
                total_volume=101,
                best_bid_price="93.50",
                best_bid_volume=5,
            )
        )
        until(lambda: len(d.broker.attempts) == 3)
        assert d.broker.attempts[-1]["price"] == 93.5
        assert d.broker.attempts[-1]["qty"] == 8 and len(d.broker.cancels) == 2
    finally:
        d.rt.close()


def test_regular_receipt_due_second_replay(tmp_path):
    path = (
        Path(__file__).resolve().parents[2]
        / "docs/exec-plans/active/us-stop-quote-evidence-20261204/REGULAR.json"
    )
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/us_trade_plan/regular_nvda.json").read_text()
    )
    fields = fixture["fields"][1:]
    records = fixture["callbacks"]
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8-sig"))["sample"]["callbacks"]
        assert records == [
            [r["normalized"]["received_at"], *(r["raw"][k] for k in fields)]
            for r in raw
        ]
    rows = [
        (datetime.fromisoformat(r[0]), dict(zip(fields, r[1:], strict=True)))
        for r in records
    ]
    d = Desk(tmp_path / "quote.us.sqlite")
    d.clock = rows[0][0]
    d.open()
    try:
        qualified = set()
        for received, raw in rows:
            if d.rt._deferred_ticks and d.rt._deferred_ticks[0][0] <= received:
                d.clock = d.rt._deferred_ticks[0][0]
                d.rt._release_due_ticks()
            d.clock = received
            d.rt._native_price(raw, d.rt.session.generation)
            tick = d.rt._prices.get(("NVDA", False))
            if d.rt._fresh_native_trade(tick, received):
                qualified.add(tick["total_volume"])
        d.clock += timedelta(seconds=1)
        d.rt._release_due_ticks()
        tick = d.rt._prices[("NVDA", False)]
        assert d.rt._fresh_native_trade(tick, d.clock)
        qualified.add(tick["total_volume"])
        assert len(rows) == 121 and len(qualified) == 60
        assert tick["time_qualification"] == "RECHECKED_AT_SOURCE_SECOND"
        assert datetime.fromisoformat(tick["received_at"]) < datetime.fromisoformat(
            tick["qualified_at"]
        )
    finally:
        d.rt.close()


def test_manual_shares_protected_separately_from_prior_unresolved_entry(desk, monkeypatch):
    d = desk
    d.arm()
    original = d.broker.rows[0]
    d.rt.close()
    d.clock += timedelta(days=1)
    d.broker.trades.clear()
    day = d.clock.date().isoformat()
    # New TP/STOP reports must belong to today's session, not the fixture's first day.
    monkeypatch.setattr("execution_runtime.tests.fake_us_sdk.DAY", day)
    d.broker.rows = [
        dict(original, trade_date=day.replace("-", "/") + " 00:00:00",
             orderno=f"manual-{n}", orig_seqnum=f"manual-origin-{n}",
             qty=n, exe_qty=str(n), settle_currency="TWD")
        for n in (2, 1)
    ]
    d.shares = 3
    d.open()
    d.rt.reconcile()
    d.pump()
    catalog = d.api("GET")
    old, = catalog["plans"]
    pos, = catalog["positions"]
    assert old["entry_state"] == "RECONCILING" and old["managed_quantity"] == 0
    assert pos["unmanaged_quantity"] == pos["executable_quantity"] == 3
    d.api("POST", "/same-id/pause", dict(request_id="pause-old",
          expected_revision=old["revision"], expected_digest=old["digest"]))
    spec = dict(old["plan"], plan_id="held", position_id=pos["position_id"],
                quantity=3, valid_from=day, entry_limit=None, until_cancelled=True,
                valid_until=None, stop_loss="194.50", settlement_mode="TWD",
                targets=[dict(quantity=2, limit_price="206.20"),
                         dict(quantity=1, limit_price="209.50")])
    draft = d.api("POST", payload=spec)
    d.pump()
    assert len(d.broker.attempts) == 1 and not draft["protection_enabled"]
    d.api("POST", "/held/arm", dict(request_id="arm-held",
          expected_revision=draft["revision"], expected_digest=draft["digest"]))
    d.pump()
    assert [(x["action"], x["qty"], x["price"], x["currency"])
            for x in d.broker.attempts[1:]] == [
        ("Sell", 2, 206.2, "TWD"), ("Sell", 1, 209.5, "TWD")]
    d.rt.reconcile()
    d.tick("195", 100, bid="194.95")
    d.tick("194.50", 100, bid="194.49")
    assert not d.api("GET", "/held")["stop_triggered"]
    d.tick("194.50", 101, bid="194.49")

    def cancel(origin):
        row = next(r for r in d.broker.rows if r["orig_seqnum"] == origin)
        row["action"] = "1"
        d.broker.cancels.append(origin)
        return d.broker.trades[origin]

    d.broker.cancel_order = cancel
    d.pump()
    held = d.api("GET", "/held")
    assert held["stop_triggered"] and held["managed_quantity"] == 3
    assert len(d.broker.cancels) == 2
    assert d.broker.attempts[-1] == dict(action="Sell", symbol=SYMBOL, qty=3,
        price=194.49, currency="TWD", name="omi_execution_us")
    d.rt.verify()
    d.rt.close()
    d.open()
    d.pump()
    assert len(d.broker.attempts) == 4
    assert d.api("GET", "/same-id")["state"] == "PAUSED"


@pytest.mark.parametrize("broker_expiry", [False, True])
def test_partial_tp_renews_only_after_expiry_and_shared_reservation(desk, broker_expiry):
    d = desk
    d.arm()
    d.report(0, 20, 20)
    external = dict(
        d.broker.rows[0],
        BuySell="S",
        qty=6,
        exe_qty=0,
        orig_seqnum="external",
        orderno="outside",
    )
    d.broker.rows.append(external)
    d.rt.reconcile()
    d.pump()
    assert [o["qty"] for o in d.broker.attempts] == [20, 10, 4]
    d.report(2, 3, 17)
    d.rt.close()
    d.clock += timedelta(days=1)
    if broker_expiry:
        for row in d.broker.rows[1:]:
            row["sales_status_code"] = "4"
    else:
        d.broker.rows.clear()
        d.broker.trades.clear()
        d.clock = d.clock.replace(hour=10)
    d.open()
    d.pump()
    assert [(o["qty"], o["price"]) for o in d.broker.attempts[3:]] == [
        (7, 110),
        (10, 115),
    ]
    d.rt.reconcile()
    d.pump()
    assert len(d.broker.attempts) == 5


def test_unknown_or_original_only_restart_keeps_one_exposure(desk):
    d = desk
    d.broker.mode = "pending"
    view = d.arm(targets=False)
    assert view["orders"][0]["broker_order_id"] is None
    d.broker.rows[0]["orderno"] = "broker-after-reconnect"
    d.broker.trades.clear()
    d.rt.close()
    d.open()
    d.pump()
    assert (
        d.api("GET", "/same-id")["orders"][0]["broker_order_id"]
        == "broker-after-reconnect"
    )
    assert len(d.broker.attempts) == 1


def test_due_breach_survives_rebound_but_not_disconnect(desk):
    d = desk
    d.arm(targets=False)
    d.report(0, 20, 20)
    d.pump()
    d.tick("100", 300)
    d.clock += timedelta(milliseconds=950)
    due = "20261029100001"
    d.tick("94", 301, due)
    d.tick("99", 302, due)
    assert not d.api("GET", "/same-id")["stop_triggered"]
    d.rt.session.disconnected.set()
    d.clock += timedelta(milliseconds=50)
    d.rt._release_due_ticks()
    assert not d.api("GET", "/same-id")["stop_triggered"]
    d.rt.session.disconnected.clear()
    d.clock += timedelta(milliseconds=950)
    d.tick("94", 303, "20261029100002")
    d.tick("99", 304, "20261029100002")
    d.clock += timedelta(milliseconds=50)
    d.rt._release_due_ticks()
    view = d.api("GET", "/same-id")
    assert view["trigger"]["price"] == "94" and view["stop_triggered"]
    assert d.rt._prices[(SYMBOL, False)]["price"] == "99"
    d.pump()
    assert [(x["action"], x["qty"]) for x in d.broker.attempts] == [
        ("Buy", 20),
        ("Sell", 20),
    ]


def test_us_regular_calendar_and_price_negatives():
    from datetime import date
    from market_sessions.us import regular_window
    from execution_runtime.kgi import price_observation
    from execution_runtime.us_plan import sell_limit

    assert regular_window(date(2026, 11, 26)) is None
    assert regular_window(date(2026, 11, 27))[1].hour == 13
    assert [
        regular_window(day)[0].astimezone(timezone.utc).hour
        for day in (date(2026, 10, 30), date(2026, 11, 2))
    ] == [13, 14]
    now = datetime(2026, 11, 27, 18, tzinfo=timezone.utc)
    raw = dict(symbol="NVDA", close="95", volume=1, total_volume=11, delay_time=0)
    for observed, received, fields in [
        (now, now, {}),
        (now - timedelta(hours=1), now, {}),
        (now - timedelta(seconds=10), now - timedelta(seconds=2), {}),
        (now - timedelta(seconds=1), now - timedelta(seconds=3), {}),
        (
            now - timedelta(seconds=2),
            now - timedelta(seconds=2),
            {"trading_session": "PRE"},
        ),
    ]:
        with pytest.raises(ValueError):
            price_observation(
                dict(raw, datetime=observed, **fields), received, market="US"
            )
    assert (
        sell_limit(
            {"price": "0.75"}, {"observed_at": now.isoformat(), "price": "0.00003"}, now
        )
        == "0.0001"
    )
    assert (
        sell_limit(
            {"price": "1"}, {"observed_at": now.isoformat(), "price": "0.22"}, now
        )
        == "0.50"
    )


def test_http_scoped_revision_pause_resume_and_unknown_restart(desk):
    d = desk
    view = d.arm(pump=False)

    def action(name, view, **extra):
        value = {
            "expected_digest": view["digest"],
            "expected_revision": view["revision"],
            "request_id": "same-id-" + name,
            **extra,
        }
        result = d.api("POST", "/same-id/" + name, value)
        assert (
            result["plan"]["market"] == "US"
            and result["requests"][-1]["request_id"] == value["request_id"]
        )
        return result

    paused = action("pause", view)
    revised = action(
        "revise",
        paused,
        plan=dict(paused["plan"], entry_limit="99", quantity=21),
        reason="reprice",
    )
    d.pump()
    assert not d.broker.attempts
    d.broker.mode = "timeout"
    action("resume", revised)
    d.pump()
    assert [(o["qty"], o["price"]) for o in d.broker.attempts] == [(21, 99)]
    d.broker.rows.clear()
    d.broker.trades.clear()
    d.rt.close()
    d.open()
    d.pump()
    order = d.api("GET", "/same-id")["orders"][0]
    assert order["state"] == "UNKNOWN" and order["filled_shares"] is None
    assert len(d.broker.attempts) == 1


def test_missing_position_or_unscoped_sell_keeps_exit_capacity_unknown(desk):
    d = desk
    d.arm()
    d.broker.rows[0]["exe_qty"] = "8"
    d.shares = 8
    d.broker.StockPositionReport = lambda: Frame([], {"symbol", "Qty", "currency"})
    d.rt.reconcile()
    d.pump()
    assert len(d.broker.attempts) == 1
    d.broker.StockPositionReport = lambda: Frame(
        [dict(symbol=SYMBOL, Qty=8, currency="USD")], {"symbol", "Qty", "currency"}
    )
    d.broker.rows.append(
        dict(
            d.broker.rows[0], BuySell="S", orderno="", orig_seqnum="", qty=8, exe_qty=0
        )
    )
    d.rt.reconcile()
    d.pump()
    catalog = d.api("GET")
    assert (
        catalog["positions"][0]["executable_quantity"] is None
        and len(d.broker.attempts) == 1
    )


def test_existing_tw_spec_keeps_published_digest():
    from execution_runtime.contracts import digest
    from execution_runtime.trade_plan import normalize

    spec = normalize(
        dict(
            plan_id="same-id",
            account_ref="offline",
            symbol="2330",
            venue="TWSE",
            lot="Odd",
            quantity=20,
            position_type="cash",
            entry_limit="100",
            valid_from="2026-12-15",
        )
    )
    assert "market" not in spec and "settlement_mode" not in spec
    assert (
        digest(spec)
        == "258f05901ebf50fa8206585da0cc8102f5a0dd73520ff61bc51e18833fde7131"
    )


@pytest.mark.parametrize("seconds", [5.027, 15, 30, 60, 125])
@pytest.mark.parametrize("delay", ["source", "sdk", "both"])
def test_delayed_us_stop(desk, seconds, delay):
    d = desk
    d.arm(targets=False)
    d.report(0, 20, 20)
    d.pump()
    source = d.clock - timedelta(seconds=seconds if delay != "sdk" else 0)
    sdk = seconds if delay != "source" else 0

    def raw(total, price, **kwargs):
        return dict(symbol=SYMBOL, close=price, volume=1, total_volume=total, delay_time=sdk,
                    datetime=source, best_bid_price="93.50", best_bid_volume=5) | kwargs

    d.quote.tick([raw(100, "94"), raw(100, "94"), raw(101, "94", volume=0),
                  raw(101, "94", trading_session="PRE"), raw(101, "94", suspend=1),
                  raw(101, "94", simtrade=1), raw(101, "94", datetime=source-timedelta(days=1)),
                  raw(101, "94", datetime=source-timedelta(seconds=1)), raw(101, "99")])
    d.pump()
    before = d.api("GET", "/same-id")
    assert not before["stop_triggered"] and len(d.broker.attempts) == 1
    d.quote.tick(raw(102, "95"))
    assert d.rt._protection_pending.is_set()
    d.pump()
    view = d.api("GET", "/same-id")
    assert view["trigger"]["price"] == "95" and view["trigger"]["total_volume"] == 102
    assert view["trigger"]["age_seconds"] == (seconds if delay != "sdk" else 0)
    assert float(view["trigger"]["delay_time"]) == sdk
    assert before["stop_monitoring_ready"]
    assert not before["stop_monitoring_evidence"]["qualified_within_5s"]
    assert not d.rt.price_source_status(SYMBOL, False)["native_qualified"]
    d.rt.reconcile()
    assert d.api("GET", "/same-id")["orders"][-1]["state"] == "ACCEPTED"
    d.quote.tick([raw(102, "95"), raw(103, "100")])
    d.pump()
    assert d.broker.attempts[1:] == [dict(action="Sell", symbol=SYMBOL, qty=20, price=93.5,
                                         currency="MUT", name="omi_execution_us")]
    with d.rt._journal.connection(readonly=True) as con:
        assert sum(e["action"] == "stop" for _, e in d.rt._trade_records(con)) == 1
        assert con.execute("SELECT count(*) FROM journal WHERE kind='PROTECTION_COORDINATION_STARTED'").fetchone()[0] == 1
    assert d.rt.verify()


def test_delayed_stop_waits_for_new_book_after_restart(desk):
    d = desk
    d.arm(targets=False)
    d.report(0, 20, 20)
    d.pump()
    source = d.clock - timedelta(seconds=125)
    d.tick("100", 501, source)
    d.tick("94", 502, source, bid=None)
    trigger = d.api("GET", "/same-id")["trigger"]
    assert trigger["age_seconds"] == 125
    d.pump()
    assert "US_STOP_FRESH_BID_REQUIRED" in d.api("GET", "/same-id")["reasons"]
    assert len(d.broker.attempts) == 1
    d.rt.close()
    d.clock += timedelta(seconds=20)
    d.open()
    d.pump()
    assert d.api("GET", "/same-id")["trigger"] == trigger
    assert len(d.broker.attempts) == 1
    book = dict(symbol=SYMBOL, close="105", volume=0, total_volume=502, delay_time=60,
                datetime=source + timedelta(seconds=1), best_bid_price="92.32", best_bid_volume=5)
    d.quote.tick(book)
    d.clock += timedelta(seconds=8)
    d.quote.tick(book)  # replay must not renew expired pricing
    d.pump()
    assert len(d.broker.attempts) == 1
    d.quote.tick(dict(book, datetime=source + timedelta(seconds=2)))
    d.pump()
    d.rt.reconcile()
    view = d.api("GET", "/same-id")
    assert view["trigger"] == trigger and view["orders"][-1]["state"] == "ACCEPTED"
    assert [(x["action"], x["qty"], x["price"]) for x in d.broker.attempts[1:]] == [("Sell", 20, 92.32)]
    d.rt.close()
    d.open()
    d.pump()
    assert len(d.broker.attempts) == 2 and d.rt.verify()
