"""Thin persistent transport over the existing Runtime, not a second manager."""

from datetime import datetime, timezone
import hashlib
import json
from multiprocessing.connection import Listener
import os
import sys
import time
from threading import BoundedSemaphore, Event, Lock, Thread

from execution.validation import require
from execution.contracts import ExecutionRejected
from .cli import json_value
from .headless import MAX_LINE, dispatch, public_result
from .ipc import ADDRESS, ROOT, authenticate
from .research_management import CONTRACTS as RESEARCH_MANAGEMENT_CONTRACTS


def source_identity():
    paths = sorted((ROOT / "execution_runtime").glob("*.py"))
    paths += [ROOT / "execution" / name for name in ("contracts.py", "order_reducer.py", "validation.py")]
    paths += sorted((ROOT / "market_sessions").glob("*.py"))
    body = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def receipt(runtime, simulation, loaded, *, disk=None):
    return {"status": "RUNNING", "pid": os.getpid(), "interpreter": sys.executable,
            "project_root": str(ROOT), "loaded_source": loaded,
            "source_matches": (source_identity() if disk is None else disk) == loaded,
            "environment": "SIMULATION" if simulation else "PRODUCTION",
            "trade_date": runtime.trade_date, "session_date_matches": runtime.session.date_matches(),
            "strategy_effects": runtime.strategy_effects, "callback_registered": runtime.session.order_callback_registered,
            "callback_error": runtime.callback_error, "strategy_error": runtime.strategy_error,
            "broker_session": "CONNECTED" if runtime.session.connected else "DISCONNECTED",
            "draft_revision_contract": "omi.draft-revisions.v1",
            "research_management_contracts": list(RESEARCH_MANAGEMENT_CONTRACTS),
            "protection_contracts": ["omi.protection-market.v1", "PRIORITY_STOP_V1"],
            "callback_counts": dict(runtime.session.callback_counts),
            "price_source": runtime.price_source_status(),
            "cash_inventory": runtime.cash_inventory_status(),
            "connection": runtime.connection_status(),
            "observed_at": datetime.now(timezone.utc).isoformat()}


def record_state(state_path, value):
    # Sanitized process receipt only. All trading facts remain in Runtime/Journal.
    state_path.mkdir(parents=True, exist_ok=True)
    temporary = state_path / "process-status.tmp"
    temporary.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
    replace_receipt(temporary, state_path / "process-status.json")


def replace_receipt(temporary, target):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as W
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.ReplaceFileW.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.DWORD, W.LPVOID, W.LPVOID]
        kernel.ReplaceFileW.restype = W.BOOL
        # MoveFileEx (os.replace) rejects an existing open destination even with
        # shared deletion. ReplaceFile preserves atomicity for our shared readers.
        deadline = time.monotonic() + 0.5
        while True:
            if kernel.ReplaceFileW(os.path.abspath(target), os.path.abspath(temporary), None, 0, None, None):
                return
            error = ctypes.get_last_error()
            if error == 2:  # Only a first publication has no target to replace.
                break
            # ERROR_UNABLE_TO_REMOVE_REPLACED (1175) leaves both original names
            # intact, so retry the same publication as for a sharing violation.
            # Access denial and partial-move failures must still fail closed.
            if error not in {32, 1175} or time.monotonic() >= deadline:
                raise ctypes.WinError(error)
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
    temporary.replace(target)


def record_startup(state_path, startup_id, value):
    require(len(startup_id) == 32 and all(c in "0123456789abcdef" for c in startup_id), "INVALID_STARTUP_ID")
    state_path.mkdir(parents=True, exist_ok=True)
    target = state_path / ("startup-" + startup_id + ".json")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps({**value, "startup_id": startup_id}, ensure_ascii=True), encoding="utf-8")
    replace_receipt(temporary, target)


def journal_command(request):
    """These fixed commands only read/write the original Journal and wake its pump."""
    value = request.get("request") if isinstance(request, dict) else None
    argv = value.get("argv") if isinstance(value, dict) else None
    return (request.get("operation") == "command" and isinstance(argv, list) and bool(argv)
        and argv[0] in {"protection-catalog", "protection-market", "desk-stage-executions",
                        "trade-status", "trade-change", "trade-market"}) if isinstance(request, dict) else False


def requires_effect_slot(request):
    return (isinstance(request, dict) and request.get("operation") not in {"status", "stop", "inventory-snapshot", "us-quote-observe", "us-status"}
            and not journal_command(request))


def handle(runtime, application, request, *, simulation, loaded):
    require(type(request) is dict, "INVALID_CONTROL_REQUEST")
    if "market" in request:
        require(request["market"] == runtime.market, "CONTROL_MARKET_MISMATCH")
        request = {k: v for k, v in request.items() if k != "market"}
    operation = request.get("operation")
    if operation == "us-quote-observe":
        from .us_quote_observation import observe
        require(set(request) == {"operation", "symbol", "seconds"}, "INVALID_CONTROL_REQUEST")
        require(runtime._started, "EXECUTOR_NOT_READY")
        result = observe(runtime, request["symbol"], request["seconds"])
        return dict(result, pid=os.getpid(), loaded_source=loaded,
                    environment="SIMULATION" if simulation else "PRODUCTION"), False
    if operation in {"inventory-snapshot", "inventory-refresh"}:
        require(set(request) == {"operation"}, "INVALID_CONTROL_REQUEST")
        if operation == "inventory-snapshot":
            value = application.inventory_snapshot()
        else:
            with runtime.foreground_operation(operation):
                require(runtime._started, "EXECUTOR_NOT_READY")
                value = application.refresh_inventory()
        return {**value, "environment": "SIMULATION" if simulation else "PRODUCTION",
                "loaded_source": loaded}, False
    if operation == "status" and set(request) == {"operation"}:
        return receipt(runtime, simulation, loaded), False
    if operation == "stop" and set(request) == {"operation"}:
        runtime.request_offline(reason="OPERATOR_STOP")
        return {"status": "STOPPING", "pid": os.getpid()}, True
    if operation == "reconnect" and set(request) == {"operation"} and runtime._managed:
        # Cold start has no Journal/session yet. Register demand without waiting
        # on the SDK lane; only the managed worker may actually recover it.
        return runtime.request_reconnect(), False
    if operation == "us-status" and getattr(runtime, "_market_scope", None) == "US":
        if "request_id" in request:
            require(runtime._started, "EXECUTOR_NOT_READY")
        return _command(runtime, application, request, operation)
    if journal_command(request):
        require(runtime._started, "EXECUTOR_NOT_READY")
        return _command(runtime, application, request, operation)
    # Foreground reads and commands share bounded FIFO admission. Waiting never
    # replays a request; a transport timeout after dispatch still has UNKNOWN effects.
    with runtime.foreground_operation(str(operation)):
        require(runtime.connection_status()["desired"] == "ONLINE", "EXECUTOR_OFFLINE")
        require(runtime._started, "EXECUTOR_NOT_READY")
        return _command(runtime, application, request, operation)


def _command(runtime, application, request, operation):
    if operation == "us-status" and set(request) == {"operation"}:
        return application.manual_us_status(), False
    if operation == "us-order" and set(request) == {"operation", "request_id", "symbol", "action", "quantity", "price", "settlement_mode"}:
        return application.manual_us_order(**{k: v for k, v in request.items() if k != "operation"}), False
    if operation in {"us-status", "us-cancel"} and set(request) == {"operation", "request_id"}:
        method = application.manual_us_status if operation == "us-status" else application.manual_us_cancel
        return method(request["request_id"]), False
    if operation == "us-probe" and set(request) == {"operation", "symbol"}:
        return runtime.probe_us(request["symbol"]), False
    if operation == "query" and set(request) == {"operation"}:
        result = application.query()
        return {"status": result["status"], "fill_history_complete": result.get("fill_history_complete", False),
                "callback_counts": dict(runtime.session.callback_counts), "order_effects": "NOT_REQUESTED"}, False
    if operation == "readback" and set(request) == {"operation"}:
        # Private audits are always redacted here. Do not build them while
        # holding the same foreground lane used by protection and recovery.
        return public_result(application.readback(include_audit=False)), False
    if operation == "reconnect" and set(request) == {"operation"}:
        result = runtime.reconnect()
        return {"status": result["status"], "resend": False}, False
    require(operation == "command" and set(request) == {"operation", "request"}, "INVALID_CONTROL_REQUEST")
    return dispatch(application, request["request"], selected_account=runtime.account_id), False


def serve_runtime(runtime, application, simulation, state_path, *, startup=None, address=None,
                  parent_pid=None, shutdown=None, heartbeat=None, loaded=None):
    loaded = loaded or source_identity()
    stopping = Event()
    slots = BoundedSemaphore(8)
    effects = BoundedSemaphore(4)  # Leave room for status/stop while SDK calls wait.
    startup_lock = Lock()

    def publish(value, *, stop=False):
        # Connection updates can never overwrite an accepted durable stop.
        with startup_lock:
            if stopping.is_set() and not stop:
                return
            if startup is not None:
                startup(value)
            if stop:
                stopping.set()  # Only after the durable OFFLINE receipt.

    def respond(connection):
        effect_slot = False
        with connection:
            try:
                peer = authenticate(connection, server=True)
                require(parent_pid is None or peer == parent_pid, "CONTROL_OWNER_MISMATCH")
                require(connection.poll(5), "CONTROL_READ_TIMEOUT")
                request = json_value(connection.recv_bytes(MAX_LINE).decode("utf-8"))
                if requires_effect_slot(request):
                    effect_slot = effects.acquire(blocking=False)
                    require(effect_slot, "EXECUTOR_BUSY")
                result, stop = handle(runtime, application, request, simulation=simulation, loaded=loaded)
                if stop:
                    publish({"status": "STOPPING", "pid": os.getpid(), "reason": "OPERATOR_STOP",
                             "desired": "OFFLINE", "loaded_source": loaded}, stop=True)
                response = {"ok": True, "result": result}
            except Exception as exc:
                response = {"ok": False, "error_type": type(exc).__name__,
                            "code": exc.code if isinstance(exc, ExecutionRejected) else "CONTROL_FAILED",
                            "retry_policy": "CHECK_STATUS_DO_NOT_RESEND"}
            try:
                connection.send_bytes(json.dumps(response, ensure_ascii=True).encode("utf-8"))
            except (OSError, EOFError):
                pass  # A lost response never rolls back/replays a Runtime claim.
            finally:
                if effect_slot:
                    effects.release()
                slots.release()

    with Listener(address or ADDRESS, family="AF_PIPE", authkey=None) as listener:
        record_state(state_path, receipt(runtime, simulation, loaded))
        publish({"status": "STARTING", "pid": os.getpid(), "loaded_source": loaded})
        def accept():
            while True:
                try:
                    connection = listener.accept()
                except (OSError, EOFError, TypeError):
                    return
                if not slots.acquire(blocking=False):
                    connection.close()
                    continue
                Thread(target=respond, args=(connection,), name="execution-control", daemon=True).start()
        Thread(target=accept, name="execution-pipe", daemon=True).start()
        last_connection = None
        last_beat = 0.
        while True:
            if shutdown is not None and shutdown.is_set() and not stopping.is_set():
                runtime.request_offline(reason="OPERATOR_STOP")
                stopping.set()
            state = runtime.connection_status()
            if heartbeat is not None and time.monotonic() - last_beat >= 1:
                # Gateway performs disk comparison on read. A heartbeat never
                # fetches quotes, calls an SDK, or takes an operation slot.
                heartbeat(receipt(runtime, simulation, loaded, disk=loaded))
                last_beat = time.monotonic()
            status = state["actual"]
            if status == "ONLINE":
                status = "READY"
            if (startup is not None and state["desired"] == "ONLINE"
                    and (state["actual"] != "ONLINE" or state["ready"])
                    and status in {"READY", "WAITING_WINDOW", "BLOCKED", "CONNECTING", "RECOVERING", "BACKOFF"}):
                # Publish lifecycle changes, not every health read/age tick. A
                # bound control pipe is distinct from a ready broker session.
                # Let the worker classify disconnects; ONLINE/ready=false during
                # a callback/heartbeat race is not a classified BLOCKED outcome.
                connection = (status, state["last_error"], state["session_generation"],
                              state["trade_date"], state["date_ready"],
                              tuple(state.get("schedule", {}).get("active_windows", ())))
                if connection != last_connection:
                    publish({"status": status, "pid": os.getpid(), "service_ready": True,
                             "broker_ready": status == "READY", "loaded_source": loaded,
                             "code": "WAITING_FOR_TRADING_WINDOW" if status == "WAITING_WINDOW" else state["last_error"],
                             "connection": state, "observed_at": datetime.now(timezone.utc).isoformat()})
                    last_connection = connection
            # Leave the pipe observable while an uncancellable SDK call finishes.
            if stopping.is_set() and state["busy"] is None and (not runtime._managed or state["actual"] == "OFFLINE"):
                break
            if (stopping.is_set() and runtime._managed
                    and runtime._lifecycle_worker is not None and not runtime._lifecycle_worker.is_alive()):
                # The previous snapshot may predate logout by one instruction.
                # Read the terminal outcome only after observing worker exit.
                final = runtime.connection_status()
                require(final["actual"] == "OFFLINE", "KGI_SESSION_CLOSE_UNVERIFIED")
                if final["busy"] is None:
                    break
            time.sleep(0.1)
        record_state(state_path, {"status": "STOPPING", "pid": os.getpid(), "loaded_source": loaded})
