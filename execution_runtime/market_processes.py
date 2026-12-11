"""Persistent Native composition: one public endpoint, independent TW/US owners."""
from datetime import datetime, timezone
import json
import multiprocessing as mp
from multiprocessing.connection import Listener
import os
from pathlib import Path
import sys
from threading import Event, Lock, Thread
import time
from uuid import uuid4

from execution.contracts import ExecutionRejected
from execution.validation import require
from .application import ExecutionApplication
from .cli import json_value
from .headless import MAX_LINE
from .ipc import ADDRESS, ROOT, authenticate, exchange
from .market_health import unavailable_snapshot
from .process_tree import WorkerTree
from .service import record_state, record_startup, serve_runtime, source_identity
from .storage import OwnerLease


def _compose(market, state, lease, **kwargs):
    from .native import NativeSettings, market_runtime
    return market_runtime(NativeSettings.from_environment(market=market), market, state, lease, **kwargs)


def _child(market, state, address, identity, pin, simulation, effects, parent_pid,
           admitted, shutdown, channel, compose):
    from .__main__ import private_sdk_output
    # Spawn has its own import graph. Compare before even constructing an SDK.
    # An unassigned process abandoned between spawn and attach must never log in.
    parent = mp.parent_process()
    while not admitted.wait(0.1):
        if parent is None or not parent.is_alive() or shutdown.is_set():
            return
    def report(kind, value):
        channel.send_bytes(json.dumps([kind, value], ensure_ascii=True).encode())
    runtime = factory = None
    lease = OwnerLease(state / ("native-" + market.lower() + "-session"))
    try:
        with private_sdk_output(process_lifetime=True):
            require(parent is not None and parent.pid == parent_pid and parent.is_alive(), "CONTROL_OWNER_MISMATCH")
            loaded = source_identity()
            require(pin == loaded, "MARKET_SOURCE_MISMATCH")
            if shutdown.is_set():
                return
            lease.acquire()
            try:
                if shutdown.is_set():
                    return
                runtime, factory = compose(market, state, lease, strategy_effects=effects[0],
                    exit_plan_effects=effects[1], startup_id=identity)
                if shutdown.is_set():
                    return
                runtime.start_managed(shutdown=shutdown)
                serve_runtime(runtime, ExecutionApplication(runtime), simulation, state / market.lower(),
                    address=address, parent_pid=parent_pid, loaded=loaded, shutdown=shutdown,
                    heartbeat=lambda value: report("health", value))
            finally:
                try:
                    if runtime is not None:
                        require(not runtime.session.close_unverified, "KGI_SESSION_CLOSE_UNVERIFIED")
                        runtime.close()
                finally:
                    if factory is not None:
                        factory.close_unclaimed()
                    lease.release()
    except BaseException as exc:
        # Fixed code only: SDK exception messages can contain credentials.
        report("failure", exc.code if isinstance(exc, ExecutionRejected) else "MARKET_PROCESS_FAILED")
        raise SystemExit(2) from None
    finally:
        channel.close()


def _failure(code, error_type="ExecutionRejected"):
    return {"ok": False, "error_type": error_type, "code": code,
            "retry_policy": "CHECK_STATUS_DO_NOT_RESEND"}


class MarketProcess:
    def __init__(self, market, state, address, simulation, effects, loaded, tree, stop, compose,
                 retry_base=5., retry_cap=300.):
        self.market, self.state, self.address = market, state, address
        self.simulation, self.effects, self.loaded = simulation, effects, loaded
        self.tree, self.stop, self.compose = tree, stop, compose
        self.retry_base, self.retry_cap = retry_base, retry_cap
        self.lock = Lock()
        self.restart = Event()
        self.current = None
        self.shutdown = None
        self.terminal = None
        self.identity = self.health = self.error = None
        self.seen = 0.
        self.restarts = 0
        self.phase = "STARTING"
        self.thread = Thread(target=self.run, name="native-owner-" + market)

    def request_shutdown(self):
        with self.lock:
            if self.shutdown is not None:
                self.shutdown.set()

    def stop_receipt(self):
        with self.lock:
            return self.terminal or {"pid": self.current.pid if self.current else None,
                "process_generation": self.identity, "state": "STOPPING" if self.current else "INACTIVE"}

    def snapshot(self):
        with self.lock:
            proc, phase, h = self.current, self.phase, self.health
            live = proc is not None and proc.is_alive()
            if h and live and time.monotonic() - self.seen <= 5 and not self.stop.is_set():
                value = dict(h)
            else:
                reason = self.error or ("MARKET_HEARTBEAT_STALE" if live and h else "MARKET_" + phase)
                state = "STOPPING" if self.stop.is_set() else phase if not h or not live else "UNVERIFIED"
                value = unavailable_snapshot(self.market, reason, proc.pid if live else None, state, self.simulation)
            return {**value, "market": self.market, "pid": proc.pid if live else None,
                    "process_generation": self.identity, "restart_count": self.restarts,
                    "last_worker_error": self.error, "heartbeat_at": (h or {}).get("observed_at")}

    def call(self, request, expected_pid=None):
        with self.lock:
            p = self.current
            if (not self.stop.is_set() and p is None and self.phase == "BLOCKED"
                    and request == {"operation": "reconnect"} and expected_pid is None):
                self.restart.set()
                return {"ok": True, "result": {"status": "STARTING", "market": self.market, "resend": False}}
            if self.stop.is_set() or not p or not p.is_alive() or not self.health:
                return _failure("MARKET_WORKER_UNAVAILABLE")
            pid, address = p.pid, self.address + "-" + self.identity
            if expected_pid is not None and expected_pid != pid:
                return _failure("CONTROL_MARKET_OWNER_MISMATCH")
        try:
            duration = request.get("seconds", 0) if request.get("operation") == "us-quote-observe" else 0
            timeout = max(60, duration + 30) if type(duration) in (float, int) else 60
            return exchange(address, request, expected_pid=pid, timeout=timeout)
        except Exception:
            return _failure("MARKET_RESPONSE_UNKNOWN_DO_NOT_RESEND", "ConnectionError")

    def run(self):
        ctx = mp.get_context("spawn")
        delay = self.retry_base
        while not self.stop.is_set():
            identity = uuid4().hex
            reader, writer = ctx.Pipe(duplex=False)
            admitted, shutdown = ctx.Event(), ctx.Event()
            p = ctx.Process(target=_child, args=(self.market, self.state, self.address + "-" + identity,
                identity, self.loaded, self.simulation, self.effects, os.getpid(),
                admitted, shutdown, writer, self.compose), name="OMI-Native-" + self.market)
            began = time.monotonic()
            failed = None
            try:
                p.start()
                writer.close()
                self.tree.attach(p)
                with self.lock:
                    self.current, self.identity, self.health = p, identity, None
                    self.shutdown, self.terminal = shutdown, None
                    self.phase, self.error = "STARTING", None
                    if self.stop.is_set():
                        shutdown.set()
                    else:
                        admitted.set()
                while p.is_alive():
                    if self.stop.is_set():
                        shutdown.set()
                    try:
                        if reader.poll(0.1):
                            kind, value = json_value(reader.recv_bytes())
                        else:
                            continue
                    except (EOFError, BrokenPipeError):
                        p.join(0.1)
                        continue
                    if kind == "failure":
                        failed = value
                    elif kind == "health" and value["pid"] == p.pid and value["loaded_source"] == self.loaded:
                        with self.lock:
                            self.health, self.seen, self.phase = value, time.monotonic(), "RUNNING"
                p.join()
                # A failure record can arrive between the last poll and exit.
                try:
                    while reader.poll():
                        kind, value = json_value(reader.recv_bytes())
                        if kind == "failure":
                            failed = value
                except (EOFError, BrokenPipeError):
                    pass
                if not self.stop.is_set() and (failed or p.exitcode in (0, 1, 2) or self.health is None):
                    failed = failed or "MARKET_EXIT_REQUIRES_OPERATOR"
            except Exception:
                failed = "MARKET_LAUNCH_UNVERIFIED"
            finally:
                shutdown.set()
                if p.pid is not None:
                    p.join()  # no replacement until the exact owner has exited
                reader.close()
                writer.close()
                with self.lock:
                    self.terminal = {"pid": p.pid, "process_generation": identity,
                        "state": "EXITED", "exit_code": p.exitcode,
                        "error": failed or ("MARKET_EXIT_UNVERIFIED" if p.exitcode != 0 else None)}
                    self.shutdown = None
                    self.current, self.health = None, None
                    self.phase = "STOPPED" if self.stop.is_set() else "BLOCKED" if failed else "RECOVERING"
                    self.error = None if self.stop.is_set() else failed or "MARKET_PROCESS_EXITED"
                p.close()
            if self.stop.is_set():
                return
            if failed:
                while not self.stop.is_set() and not self.restart.wait(0.1):
                    pass
                self.restart.clear()
                self.restarts += 1
                continue
            # Same recovery backoff/classification used by the deployment supervisor.
            if time.monotonic() - began >= 60:
                delay = self.retry_base
            if self.stop.wait(delay):
                return
            self.restarts += 1
            delay = min(self.retry_cap, 2 * delay)


class MarketGateway:
    def __init__(self, markets, state, simulation, loaded, stop, *, acknowledge_stop=None):
        self.markets, self.state, self.simulation = markets, state, simulation
        self.loaded, self.stop = loaded, stop
        self.acknowledge_stop = acknowledge_stop or stop.set

    def status(self, market=None):
        disk = source_identity()
        views = {}
        for name, worker in self.markets.items():
            v = worker.snapshot()
            views[name] = {**v, "gateway_pid": os.getpid(), "gateway_loaded_source": self.loaded,
                           "source_matches": bool(v.get("source_matches") and disk == v["loaded_source"])}
        if "US" not in views:
            views["US"] = unavailable_snapshot("US", "US_DISABLED", None, "DISABLED", self.simulation)
        us = views["US"]
        uc = us.get("connection", {})
        sub = dict(uc.get("us") or {})
        us_ready = bool(sub.get("ready") and uc.get("actual") == "ONLINE")
        us_view = {"timezone": "America/New_York", "account_bound": False,
                   "callback_registered": False, "date_ready": False, "live_execution": "NOT_BOUND",
                   "date_basis": "CLIENT_SUBMISSION_UTC", "broker_business_date": None,
                   **sub, "market": "US", "ready": us_ready,
                   "connected": us.get("broker_session") == "CONNECTED",
                   "reason": sub.get("reason") or uc.get("last_error") or (None if us else "US_DISABLED")}
        if market:
            if market not in views:
                return _failure("US_DISABLED" if market == "US" else "INVALID_CONTROL_MARKET")
            value = views[market]
            # Supply the previous connection.us contract on both market views.
            return {"ok": True, "result": {**value, "connection": {**value["connection"], "us": us_view}}}
        tw = views["TW"]
        return {"ok": True, "result": {**tw, "status": "RUNNING", "pid": os.getpid(),
                "interpreter": sys.executable, "project_root": str(ROOT),
                "environment": "SIMULATION" if self.simulation else "PRODUCTION",
                "topology": "MARKET_PROCESSES", "loaded_source": self.loaded,
                "source_matches": disk == self.loaded, "markets": views,
                "connection": {**tw["connection"], "us": us_view}}}

    def dispatch(self, request):
        from .market_routing import route
        require(type(request) is dict, "INVALID_CONTROL_REQUEST")
        if request == {"operation": "stop"}:
            self.acknowledge_stop()
            return {"ok": True, "result": {"status": "STOPPING", "pid": os.getpid()}}
        pin = request.get("expected_market_pid")
        if "expected_market_pid" in request:
            require(type(pin) is int and pin > 0 and request.get("market") in self.markets,
                    "INVALID_CONTROL_MARKET_IDENTITY")
            request = {k: v for k, v in request.items() if k != "expected_market_pid"}
        if request.get("operation") == "status":
            require(not (set(request) - {"operation", "market"}), "INVALID_CONTROL_REQUEST")
            market = request.get("market")
            require("market" not in request or market in ("TW", "US"), "INVALID_CONTROL_MARKET")
            response = self.status(market)
            if pin is not None:
                require(response["ok"] and response["result"]["pid"] == pin, "CONTROL_MARKET_OWNER_MISMATCH")
            return response
        def call(market, payload):
            return self.markets[market].call(payload, pin)
        return route(request, call, tuple(self.markets), state_path=self.state, simulation=self.simulation)


def serve_markets(state, startup_id, simulation, us_enabled, *, address=ADDRESS,
                  strategy_effects=False, exit_plan_effects=False, compose=_compose,
                  supervisor=None, retry_base=5.):
    """The caller holds the original global Native lease through child cleanup."""
    state, loaded = Path(state), source_identity()
    stop, tree = Event(), WorkerTree()
    workers = {m: MarketProcess(m, state, address + "-" + m.lower(), simulation,
                   (strategy_effects, exit_plan_effects), loaded, tree, stop, compose, retry_base=retry_base)
               for m in (("TW", "US") if us_enabled else ("TW",))}
    publication = Lock()

    def answer(conn):
        with conn:
            try:
                authenticate(conn, server=True)
                require(conn.poll(5), "CONTROL_READ_TIMEOUT")
                request = json_value(conn.recv_bytes(MAX_LINE).decode())
                response = gateway.dispatch(request)
            except Exception as exc:
                response = _failure(exc.code if isinstance(exc, ExecutionRejected) else "CONTROL_FAILED")
            try:
                conn.send_bytes(json.dumps(response, ensure_ascii=True).encode())
            except (OSError, EOFError):
                pass  # no retry or effect inference after response loss

    def publish(status, **fields):
        v = dict(status=status, pid=os.getpid(), topology="MARKET_PROCESSES", loaded_source=loaded,
                 observed_at=datetime.now(timezone.utc).isoformat(), **fields)
        with publication:
            if stop.is_set() and status != "STOPPING":
                return
            if status == "STOPPING":
                # Withdraw admission before any receipt IO. Acknowledge to the
                # supervisor only after both durable writes return.
                stop.set()
                for worker in workers.values():
                    worker.request_shutdown()
            record_state(state, v)
            if startup_id:
                record_startup(state, startup_id, v)

    def acknowledge_stop():
        publish("STOPPING", desired="OFFLINE", reason="OPERATOR_STOP", service_ready=False, broker_ready=False,
                markets={m: w.stop_receipt() for m, w in workers.items()})

    gateway = MarketGateway(workers, state, simulation, loaded, stop, acknowledge_stop=acknowledge_stop)
    exit_reason = "OPERATOR_STOP"

    try:
        with Listener(address, family="AF_PIPE", authkey=None) as listener:
            def accept():
                while not stop.is_set():
                    try:
                        conn = listener.accept()
                    except (OSError, EOFError, TypeError):
                        return
                    Thread(target=answer, args=(conn,), daemon=True).start()
            Thread(target=accept, daemon=True, name="native-market-router").start()
            publish("STARTING", service_ready=True, broker_ready=False)
            for worker in workers.values():
                worker.thread.start()
            last = None
            while not stop.wait(0.1):
                if supervisor is not None and not supervisor.alive():
                    exit_reason = "SUPERVISOR_EXITED"
                    publish("STOPPING", desired="OFFLINE", reason=exit_reason, service_ready=False, broker_ready=False)
                    tree.close()  # deployment owner disappeared; revoke owned worker tree
                    break
                views = {m: w.snapshot() for m, w in workers.items()}
                summary = {m: {k: v.get(k) for k in ("pid", "process_generation", "loaded_source", "restart_count")}
                              | {"actual": v["connection"]["actual"], "error": v["connection"].get("last_error"),
                                 "broker_ready": v["connection"]["actual"] == "ONLINE" and
                                     v["connection"]["date_ready"] and v["broker_session"] == "CONNECTED"}
                           for m, v in views.items()}
                actual = {v["actual"] for v in summary.values()}
                status = "READY" if any(v["broker_ready"] for v in summary.values()) else next(
                    (s for s in ("CONNECTING", "RECOVERING", "BACKOFF", "WAITING_WINDOW", "STARTING", "BLOCKED")
                     if s in actual), "RECOVERING")
                if (summary, status) != last:
                    code = ("WAITING_FOR_TRADING_WINDOW" if status == "WAITING_WINDOW" else
                            next((v["error"] for v in summary.values() if v["actual"] == status and v["error"]), None))
                    publish(status, markets=summary, service_ready=True, broker_ready=status == "READY",
                            connection=views["TW"]["connection"], code=code)
                    last = summary, status
    finally:
        with publication:
            requested = stop.is_set()
            stop.set()
        previous = None
        while any(w.thread.is_alive() for w in workers.values()):
            for w in workers.values():
                if w.thread.is_alive():
                    w.thread.join(0.1)
            if supervisor is not None and not supervisor.alive():
                tree.close()
            closing = {m: w.stop_receipt() for m, w in workers.items()}
            if requested and closing != previous:
                publish("STOPPING", desired="OFFLINE", reason=exit_reason, service_ready=False,
                        broker_ready=False, markets=closing)
                previous = closing
        tree.close()
    terminal = {m: w.stop_receipt() for m, w in workers.items()}
    failed = exit_reason == "OPERATOR_STOP" and any(v.get("error") for v in terminal.values())
    return {"status": "BLOCKED" if failed else "STOPPED", "reason": exit_reason,
            "code": "MARKET_SHUTDOWN_UNVERIFIED" if failed else None, "desired": "OFFLINE",
            "logout_verified": exit_reason == "OPERATOR_STOP" and not failed, "markets": terminal}
