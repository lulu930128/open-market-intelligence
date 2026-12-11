"""Spawn-safe fake broker at the SDK boundary of the normal two-process host."""
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace as NS

from execution_runtime.market_processes import serve_markets
from execution_runtime.native import NativeSettings, market_runtime
from .fake_sdk import ACCOUNT, DAY, NOW, FakeBroker, FakeSession, Frame
from .fake_us_sdk import US_ACCOUNT, US_SDK, FakeUs
from .test_native_prices import tick


def isolated():
    for key in tuple(os.environ):
        if key.startswith("KGI_SUPERPY_"):
            del os.environ[key]
    def no_network(event, args):
        if event in {"socket.connect", "socket.bind"} or (event == "import" and args[0].startswith("kgisuperpy")):
            raise AssertionError("external SDK/network forbidden")
    sys.addaudithook(no_network)


def fixture_gateway(state, address):
    isolated()
    assert "omi-test-split-" in address and (state / "fixture-only").is_file()
    def fail_parent():
        while not (state / "crash-gateway").exists():
            time.sleep(.02)
        os._exit(31)
    threading.Thread(target=fail_parent, daemon=True).start()
    from functools import partial
    from execution_runtime import __main__ as entry, native, market_processes
    entry.STATE = state
    native.deployment_modes = lambda: (False, True)
    market_processes.serve_markets = partial(serve_markets, address=address, compose=compose, retry_base=.05)
    if (state / "hold-attach").exists():
        attach = market_processes.WorkerTree.attach
        def held(tree, process):
            attach(tree, process)
            (state / "attached").touch()
            while (state / "hold-attach").exists():
                time.sleep(.02)
        market_processes.WorkerTree.attach = held
    entry.native_run(None, persistent=True, startup_id="a" * 32)


def compose(market, state, lease, **options):
    isolated()
    assert (state / "fixture-only").is_file()
    (state / ("composing-" + market)).touch()
    while (state / "hold-compose").exists():
        time.sleep(.02)
    lock = threading.Lock()
    def log(event, **fields):
        with lock, (state / (market + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps(dict(pid=os.getpid(), event=event, **fields)) + "\n")
    def sdk():
        def bind(account):
            log("bind", account=account)
            while (state / ("hold-" + market)).exists():
                time.sleep(.02)
        if market == "TW":
            session = FakeSession(FakeBroker(state / "tw-broker.json"), callback_before_return=True)
            row = dict(Symbol="2345", NETQTY0=23, NETQTY9=0, QUNIT=1000,
                       SALEQTY0=23, AORDQTY0=23, SALEQTY9=23, AORDQTY9=23)
            owner = NS(_account=ACCOUNT, _broker_id="fixture-branch")
            def summary(obj, mode):
                rows = [row, dict(row, Symbol="2330")]
                obj._p = [{"Code": "MS0000", "Detail": rows}]
                return Frame(rows, row)
            session.Account.InventorySum = summary.__get__(owner)
            session.Account.ExecReport = session.ExecReport
            session.Account.OrderReport = lambda: Frame(session.broker.order_rows,
                ["OrderNo", "TradeDate", "StockID", "Qty", "Side"])
            cb = {}
            watched = set()
            def subscribe(symbol, *, odd_lot):
                watched.add((symbol, odd_lot))
                log("subscribe", symbol=symbol, odd_lot=odd_lot)
            def drive():
                while not session.closed:
                    if (state / "breach").exists() and ("2345", False) in watched:
                        for total in (100, 101, 102):
                            cb["all"](tick(symbol="2345", odd_lot=False, datetime=NOW, close="1595", total_volume=total))
                        log("ticks")
                        return
                    time.sleep(.02)
            threading.Thread(target=drive, daemon=True).start()
            quote = NS(subscribe_all=subscribe, set_cb_all=lambda f: cb.update(all=f))
            def create(**args):
                log("create", **args)
                return session.create_order(**args)
            api = NS(Order=NS(set_event=session.set_event, create_order=create,
                              cancel_order=session.cancel_order, get_trades=session.get_trades),
                     Account=session.Account, Quote=quote, set_Account=bind, logout=session.logout,
                     set_disconnect_cb=session.set_disconnect_cb,
                     show_account=lambda: [{"account_flag": "證券", "account": ACCOUNT}])
        else:
            sub = FakeUs()
            report = sub.OrderReport
            def blocked_report():
                if (state / "hold-read").exists():
                    (state / "reading").touch()
                    while (state / "hold-read").exists():
                        time.sleep(.02)
                return report()
            sub.OrderReport = blocked_report
            create_us = sub.create_order
            def create(**args):
                log("create", **args)
                return create_us(**args)
            sub.create_order = create
            def logout():
                log("logout")
                if (state / "fail-logout").exists():
                    raise RuntimeError("synthetic logout failure")
            api = NS(SubOrder=sub, SubAccount=sub, set_SubAccount=bind, logout=logout,
                     set_disconnect_cb=lambda f: None,
                     show_account=lambda: [{"account_flag": "複委託", "account": US_ACCOUNT}])
        def login(*args):
            log("login")
            return api
        return NS(**vars(US_SDK), login=login)
    def crash():
        f = state / ("crash-" + market + "-" + str(os.getpid()))
        while not f.exists():
            time.sleep(.02)
        os._exit(29)
    threading.Thread(target=crash, daemon=True).start()
    clock = lambda: NOW if market == "TW" else NOW + timedelta(hours=12)
    runtime, factory = market_runtime(NativeSettings(False, "fixture", "fixture", us_enabled=True), market,
                                     state, lease, sdk_loader=sdk, clock=clock, current_day=lambda: DAY, **options)
    if market == "TW" and (state / "fail-logout").exists():
        # Deterministically expose the real race: one in-flight status read
        # reports STOPPING but the successful worker exits before is_alive().
        status = runtime.connection_status
        marker = state / "stale-stop-snapshot"
        def racing_status():
            value = status()
            if runtime.stop_reason == "OPERATOR_STOP" and not marker.exists():
                runtime._lifecycle_worker.join(3)
                assert not runtime._lifecycle_worker.is_alive() and status()["actual"] == "OFFLINE"
                marker.touch()
                return {**value, "actual": "STOPPING"}
            return value
        runtime.connection_status = racing_status
    return runtime, factory
