"""One execution transaction/session owner, independent of the OMI app lifecycle."""

from contextlib import closing, contextmanager
from collections import deque
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from functools import wraps
import random
import time
import json
from pathlib import Path
from threading import Condition, Event, RLock, Thread

from execution.contracts import EventKind, ExecutionRejected
from execution.order_reducer import OrderFact, OrderProgress, OrderStatus, TERMINAL, reduce_order
from execution.validation import identifier, instant, require
from .contracts import BrokerKey, Command, Observation, QueryBatch, ReportDiagnostic, SessionRecoveryRequired, SessionTransportError, SourceRead, command_from, command_payload, decimal, digest, encoded, observation_from
from market_sessions.us import US_MARKET_TIMEZONE, regular_window
from .contracts import CancelNotSent, CANCEL_NOT_SENT_REASONS, SUBMIT_NOT_SENT_REASONS
from .connection_windows import ConnectionWindows
from .kgi import KgiSessionOwner, UsSessionOwner, UsSessionView, callback_observation, get, price_observation, price_session_flags, rejected_price_time, us_quote_time
from .us_contracts import UsBrokerKey, UsCommand, UsObservation
from .us_plan import current_bid, preorder_open, rod_release_at
from .storage import Journal, OwnerLease, state_from, state_payload
from .review import Draft, draft_payload, REVIEW_VERSION, expected, replay, snapshot, stamp
from .exit_plan import (VERSION as EXIT_PLAN_VERSION, plan_from as exit_plan_from, replay as replay_exit_plans,
    validate_market as validate_exit_market, admission as exit_admission, leg_status as exit_leg_status,
    terminal as exit_terminal, daily_command as exit_daily_command)
from .trade_runtime import TradeLifecycle, pending
from .trade_plan import replay as replay_trade_plans
from .read_projection import deal_echo_key
from .position import scope, exit_side, us_order_balance
from .display_cost import capture_us_cost
from .inventory import us_monitor_receipt
from .candidate import validate_binding
from .strategy import (CONSENT_POLICY, STRATEGY_VERSION, SourceSnapshot, StrategyRules, price_trigger, managed_trigger, exit_unit, holding_status,
                       exit_command, quantities, replay as replay_strategies, source_payload)
from .research_management import position_facts, management_view, effective_rules
from .protection import POLICY as PROTECTION_POLICY, command_for, occupied, rod_expired, validate_market as validate_protection_market


FOREGROUND_WAIT_SECONDS = 15.0


def serialized(operation):
    """Lifecycle/commands share one lane; callbacks never acquire this lock."""
    @wraps(operation)
    def call(self, *args, **kwargs):
        with self.operation(operation.__name__):
            return operation(self, *args, **kwargs)
    return call


class ExecutionRuntime(TradeLifecycle):
    """Explicit operator start + injected session factory only; no live default.

    Normal clients use ExecutionApplication; submit() rejects raw commands.
    _submit_engine is an internal Phase 1 primitive, retained for engine fixtures.
    It cannot bypass a persisted review. Confirmation is workflow state, not auth.
    """

    def __init__(self, journal_path, *, account_id, trade_date, session_factory,
                 clock=None, fault=None, strategy_effects=True, native_prices=False, _parent=None, _session=None,
                 connection_windows=None, monotonic=None, exit_plan_effects=False, startup_id=None, market=None):
        self.path = Path(journal_path).resolve()
        self.account_id, self.trade_date = account_id, trade_date
        self._parent = _parent
        require(market in {None, "US", "TW"} and (market is None or _parent is None), "COMMAND_SESSION_MISMATCH")
        self._market_scope = market
        self.market = market or ("US" if _parent is not None else "TW")
        require((_parent is None) == (_session is None), "INVALID_SHARED_SESSION")
        require(_parent is None or type(_session) is UsSessionView, "INVALID_SHARED_SESSION")
        self.us_runtime = None
        self._us_events = deque(maxlen=256)
        self._us_event_overflow = False
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._connection_windows = connection_windows or ConnectionWindows(market)
        self._monotonic = monotonic or time.monotonic
        self._blocked_windows = set()
        self._blocked_reassessment = None
        self._fault = fault or (lambda stage: None)
        self._mutex = RLock()
        self._workflow_lock = RLock()
        self._committed_workflow = (0, {}, {})
        self._committed_trades = (0, {})
        self._writable_workflows = {}
        self._operation_lock = RLock()
        self._foreground_condition = Condition()
        self._foreground_waiters = deque()
        self._last_foreground_admission = None
        self._connection_intent_lock = RLock()  # Never held across SDK/Journal IO.
        self._manual_demand = None
        self._manual_demand_until = 0.0
        self._busy = None
        self._managed = False
        self._desired = "OFFLINE"
        self._actual = "OFFLINE"
        self._lifecycle_stop = Event()
        self._lifecycle_worker = None
        self._retry_attempt = 0
        self._retry_at = None
        self._last_connection_error = None
        self._login_recovery = None
        self._last_broker_read = None
        self.stop_reason = None
        self._lease = OwnerLease(self.path)
        self._journal = None
        self._started = False
        self.callback_error = None
        self.strategy_error = None
        self._strategy_wake = Event()
        self._strategy_idle = Event()
        self._strategy_idle.set()
        self._strategy_stop = Event()
        self._strategy_worker = None
        require(type(strategy_effects) is bool, "INVALID_STRATEGY_EFFECTS")
        self.strategy_effects = strategy_effects
        require(type(exit_plan_effects) is bool, "INVALID_EXIT_PLAN_EFFECTS")
        self.exit_plan_effects = exit_plan_effects
        self.native_prices = native_prices
        self._prices = {}
        self._deferred_ticks = deque()
        self._us_stop_bid_interest = frozenset()
        self._us_bids = {}
        self._tick_provenance = {}
        self._last_tw_progress = {}
        self._subscription_view = (None, None, ())
        self._price_session_flags = {}
        self._price_error = None
        self._price_rejections = {}
        self._last_rejected_time = None
        self._subscription_failures = []
        self._price_strategies = ()  # immutable projection from the canonical journal; no tick IO
        self._cash_inventory = None  # last read evidence only; never a position ledger
        self._us_inventory = None  # observation only, not sellable or allocated shares
        self._strategy_query_markets = set()
        self._protection_pending = Event()
        self._protection_waiting = False
        self._protection_failures = {}
        self._stop_transactions = set()
        self._transaction_plan_stops = {}
        self._pending_plan_stops = {}
        self._pending_strategy_stop = False
        self._priority_worker_at = None
        self._stop_rule_changes = set()
        self._trade_stop_levels = {}
        self._us_order_snapshot = None
        self._us_preorder_periods = ()
        self._stop_epoch = 0
        self._last_stop_commit = None
        owner_type = UsSessionOwner if market == "US" else KgiSessionOwner
        self.session = _session or owner_type(session_factory, account_id, trade_date, self._callback,
                                       self._native_price if native_prices and market != "US" else None, self._session_bound,
                                       startup_id=startup_id, quote_clock=self._now, market=market)
        self.environment = _session.context.environment if _session is not None else "PRODUCTION" if market == "US" else None
        if market == "US":
            self.session._us_on_event = self._enqueue_us_event
            self.session._us_on_price = self._native_price if native_prices else None

    def _session_bound(self, binding):
        if self._market_scope == "US":
            require(binding.us.environment == self.environment, "US_ENVIRONMENT_MISMATCH")
        if self._managed:
            self.account_id, self.trade_date = binding.account_id, binding.trade_date
            if not self._started:
                self._open_journal()  # Replay before attaching vendor callbacks.
        if self._market_scope:
            return
        if binding.us is not None and binding.us.trade_date is not None:
            if self.us_runtime is None:
                child = ExecutionRuntime(self.path.with_name(self.path.stem + ".us.sqlite"),
                    account_id=binding.us.account_id, trade_date=binding.us.trade_date,
                    session_factory=None, clock=self._clock, fault=self._fault, strategy_effects=False, native_prices=self.native_prices,
                    _parent=self, _session=UsSessionView(self.session))
                child._lease.acquire()
                try:
                    child._open_journal()
                except BaseException:
                    child._lease.release()
                    raise
                self.us_runtime = child
                self.session._us_on_event = child._enqueue_us_event
                self.session._us_on_price = child._native_price
            else:
                require((self.us_runtime.account_id, self.us_runtime.environment) ==
                        (binding.us.account_id, binding.us.environment), "US_CONTEXT_BINDING_CHANGED")
                self.us_runtime.trade_date = binding.us.trade_date
            self.us_runtime._desired, self.us_runtime._actual = "ONLINE", "ONLINE"
            self.us_runtime._prices.clear()

    def _key(self, account_id, trade_date, order_id):
        if self.market == "US":
            return UsBrokerKey(account_id, trade_date, order_id, self.environment)
        return BrokerKey(account_id, trade_date, order_id)

    def _enqueue_us_event(self, value, generation):
        # SDK callback: bounded memory only. No journal, transaction, query or
        # waiting on the command lane; immutable observations were frozen by owner.
        if len(self._us_events) == self._us_events.maxlen:
            self._us_event_overflow = True
        self._us_events.append((value, generation))
        self._wake_strategies(query=True)

    def _drain_us_events(self):
        values = []
        for _ in range(256):
            try:
                values.append(self._us_events.popleft())
            except IndexError:
                break
        if self._us_event_overflow:
            values.append(("US_CALLBACK_QUEUE_OVERFLOW", self.session.generation))
            self._us_event_overflow = False
        deal_hints = []
        for value, generation in values:
            if generation != self.session.generation:
                continue
            if isinstance(value, Observation):
                self._ingest(value)
            else:
                if isinstance(value, ReportDiagnostic):
                    deal_hints.append(value)
                    value = value.reason
                self.callback_error = value
                with self._transaction() as con:
                    con.execute("UPDATE orders SET reconcile_required=1 WHERE submit_stage!='NOT_SENT'")
                    self._append(con, "CALLBACK_UNRESOLVED", None, {"reason": value, "market": "US"})
        if deal_hints:
            self._record_us_execution_minimums(deal_hints)

    @contextmanager
    def operation(self, name, *, blocking=True, background=False):
        wait_started = time.monotonic()
        if self._parent is not None:
            with self._parent.operation("US." + name, blocking=blocking, background=background):
                yield
            return
        if background:
            require(not blocking, "BACKGROUND_OPERATION_MUST_NOT_BLOCK")
            with self._foreground_condition:
                require(not self._foreground_waiters and not self._protection_pending.is_set(), "EXECUTOR_BUSY")
                require(self._operation_lock.acquire(blocking=False), "EXECUTOR_BUSY")
        else:
            if not self._operation_lock._is_owned() and name not in {"_coordinate_strategies", "protection_readback", "close"}:
                with self._foreground_condition:
                    while self._protection_pending.is_set() and not self._strategy_stop.is_set():
                        if not blocking:
                            require(False, "EXECUTOR_BUSY")
                        self._foreground_condition.wait(0.05)
            require(self._operation_lock.acquire(blocking=blocking), "EXECUTOR_BUSY")
        outer = self._busy is None
        if outer:
            self._busy = {"operation": name, "started_at": datetime.now(timezone.utc).isoformat(),
                "wait_seconds": time.monotonic() - wait_started}
        try:
            yield
        finally:
            if outer:
                self._busy = None
            self._operation_lock.release()
            if outer:
                with self._foreground_condition:
                    self._foreground_condition.notify_all()

    @contextmanager
    def foreground_operation(self, name):
        """One bounded admission, never a replay of a dispatched SDK operation."""
        if self._parent is not None:
            with self._parent.foreground_operation("US." + name):
                yield
            return
        token, acquired = object(), False
        started = time.monotonic()
        deadline = started + FOREGROUND_WAIT_SECONDS
        with self._foreground_condition:
            require(len(self._foreground_waiters) < 4, "EXECUTOR_BUSY")
            self._foreground_waiters.append(token)
        outcome = "EXECUTOR_BUSY"
        try:
            while not acquired:
                with self._foreground_condition:
                    if self._desired != "ONLINE" or self._lifecycle_stop.is_set():
                        outcome = "EXECUTOR_OFFLINE"
                        raise ExecutionRejected(outcome)
                    remaining = deadline - time.monotonic()
                    require(remaining > 0, "EXECUTOR_BUSY")
                    if self._foreground_waiters[0] is token and not self._protection_pending.is_set():
                        acquired = self._operation_lock.acquire(blocking=False)
                    if acquired:
                        self._foreground_waiters.popleft()
                        outcome = "ADMITTED"
                        break
                    self._foreground_condition.wait(min(0.05, remaining))
            with self._foreground_condition:
                self._last_foreground_admission = {"outcome": outcome,
                    "wait_seconds": round(time.monotonic() - started, 3)}
            with self.operation(name):
                # Stop may race the last lock acquisition. Never dispatch a queued
                # request after OFFLINE; an in-flight SDK call remains non-abortable.
                require(self._desired == "ONLINE" and not self._lifecycle_stop.is_set(), "EXECUTOR_OFFLINE")
                yield
        finally:
            with self._foreground_condition:
                if token in self._foreground_waiters:
                    self._foreground_waiters.remove(token)
                if acquired:
                    self._operation_lock.release()
                else:
                    self._last_foreground_admission = {"outcome": outcome,
                        "wait_seconds": round(time.monotonic() - started, 3)}
                self._foreground_condition.notify_all()

    def _connection_demand(self):
        now = self._now()
        result = self._connection_windows.evaluate(now)
        if self._market_scope is None:
            return result
        local = result["markets"][self.market]
        if self.market == "US" and not local["required_online"] and self._us_preorder_periods:
            day = now.astimezone(US_MARKET_TIMEZONE).date()
            bounds = regular_window(day)
            if (bounds and preorder_open(day) <= now < bounds[0]
                    and any(start <= day.isoformat() and (not end or day.isoformat() <= end)
                            for start, end in self._us_preorder_periods)):
                local = dict(local, required_online=True, window_id="US:" + day.isoformat(),
                             reason="US_PLAN_PREORDER")
        return {"required_online": local["required_online"], "markets": {self.market: local},
                "active_windows": [local["window_id"]] if local["required_online"] else []}

    def connection_status(self):
        """Memory projection only: no SDK lock, IO, login, Journal or health probe."""
        read = self._last_broker_read
        if read is not None:
            age = max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(read["observed_at"])).total_seconds())
            read = {**read, "age_seconds": age, "stale": age > 120 or
                    read["session_generation"] != self.session.generation}
        owner = self._parent or self
        busy = owner._busy
        result = {"contract": "omi.execution.connection.v1", "market": self.market,
                "timezone": "America/New_York" if self.market == "US" else "Asia/Taipei",
                "desired": self._desired, "actual": self._actual,
                "session_bound": self.session.bound, "disconnect_observed": self.session.disconnected.is_set(),
                "disconnect_callback_registered": self.session.disconnect_callback_registered,
                "session_generation": self.session.generation, "trade_date": self.trade_date,
                "date_ready": self.session.date_matches(),
                "ready": self._desired == "ONLINE" and self._actual == "ONLINE" and
                    self.session.connected and self.session.date_matches() and busy is None,
                "busy": busy, "retry_attempt": self._retry_attempt, "retry_at": self._retry_at,
                "last_error": self._last_connection_error, "last_broker_read": read}
        result["schedule"] = self._connection_demand()
        with owner._foreground_condition:
            pending = len(owner._foreground_waiters)
            capacity = pending < 4 and not owner._protection_pending.is_set()
            waitable = (result["desired"] == "ONLINE" and result["actual"] == "ONLINE"
                and self.session.connected and result["date_ready"] and
                busy is not None and busy["operation"] in {"heartbeat", "query", "US.query", "readback",
                    "_resolve_pending_returns", "_coordinate_strategies", "US._coordinate_strategies",
                    "_watch_strategy_prices"}
                and capacity)
            result["foreground_admission"] = {"contract": "omi.execution.admission.v1",
                "state": "READY" if result["ready"] and capacity else "WAITABLE" if waitable else "BLOCKED",
                "wait_timeout_seconds": FOREGROUND_WAIT_SECONDS, "pending": pending,
                "last_admission": dict(owner._last_foreground_admission) if owner._last_foreground_admission else None}
        with owner._connection_intent_lock:
            result["manual_demand"] = {**(owner._manual_demand or {}),
                "active": owner._manual_connection_required(), "duration_seconds": 900}
        result["blocked_reassessment"] = self._blocked_reassessment
        result["login_recovery"] = dict(self._login_recovery) if self._login_recovery is not None else None
        if self._parent is None:
            result["us"] = self.session.us_status()
            if self.market == "TW" and self.session.bound and self.session._binding.us is not None and not self.session.date_matches():
                result["date_block_reason"] = "TW_MARKET_REBIND_UNQUALIFIED"
        if self.market == "US":
            result.update(live_execution="MANUAL", date_basis="CLIENT_SUBMISSION_UTC"
                          if self.environment == "PRODUCTION" else "FIXTURE", broker_business_date=None)
        return result

    def request_offline(self, *, reason=None):
        # Intent changes immediately even while a vendor call cannot be stopped.
        with self._connection_intent_lock:
            self._desired = "OFFLINE"
            self._manual_demand_until = 0.0
            if self._actual != "OFFLINE" and not (
                    self._actual == "BLOCKED" and self._last_connection_error == "KGI_SESSION_CLOSE_UNVERIFIED"):
                self._actual = "STOPPING"
            self._lifecycle_stop.set()
        if reason is not None:
            self.stop_reason = reason
        self._strategy_stop.set()
        self._strategy_wake.set()
        with self._foreground_condition:
            self._foreground_condition.notify_all()

    def _manual_connection_required(self):
        return (self._desired == "ONLINE" and not self._lifecycle_stop.is_set()
                and self._monotonic() < self._manual_demand_until)

    def request_reconnect(self):
        """Bounded demand only; the existing worker retains all login authority.

        Repeat requests coalesce for 15 minutes, without resetting retry time or
        unknown-login budgets. A healthy session is not deliberately torn down.
        """
        require(self._parent is None and self._managed, "MANAGED_CONNECTION_REQUIRED")
        with self._connection_intent_lock:
            require(self._desired == "ONLINE" and not self._lifecycle_stop.is_set(), "EXECUTOR_OFFLINE")
            require(self._lifecycle_worker is not None and self._lifecycle_worker.is_alive(), "EXECUTOR_NOT_READY")
            require(self._actual != "BLOCKED", "EXECUTOR_NOT_READY")
            if not self._manual_connection_required():
                now = self._now()
                self._manual_demand = {"reason": "OPERATOR_RECOVERY", "requested_at": now.isoformat(),
                    "expires_at": (now + timedelta(seconds=900)).isoformat()}
                self._manual_demand_until = self._monotonic() + 900
        return {"status": "RECOVERY_REQUESTED", "resend": False, "connection": self.connection_status()}

    @serialized
    def probe_us(self, symbol):
        require(self._market_scope != "TW" and self._parent is None and self._started, "US_PROBE_REQUIRES_ROOT_OWNER")
        return {**self.session.us_probe(symbol), "observed_at": self._now().isoformat()}

    def _market_target(self, market):
        require(market in {"TW", "US"} and (self._market_scope is None or self.market == market),
                "COMMAND_SESSION_MISMATCH")
        return self if self.market == market else self.us_runtime

    def _manual_us_context(self):
        require(self._parent is None and self._started, "RUNTIME_NOT_STARTED")
        if self._market_scope == "US":
            self.session._us_active()
            return self
        self.session.ensure_us_execution()
        self.trade_date = self.session.trade_date
        require(self.us_runtime is not None, "US_ACCOUNT_UNAVAILABLE")
        return self.us_runtime

    @staticmethod
    def _manual_us_review(child, request_id):
        identifier(request_id)
        with child._journal.connection(readonly=True) as con:
            matches = [r for r in child._reviews(con).values() if r.draft.command.request_id == request_id]
        require(len(matches) <= 1, "REVIEW_IDEMPOTENCY_CONFLICT")
        return matches[0] if matches else None

    def _manual_us_output(self, child, review, *, read_broker=True):
        command = review.draft.command
        value = child.review_status(review.draft.review_id)
        broker = {"available": False, "reason": "NOT_SUBMITTED", "resend": False}
        if value["execution"] is not None and not read_broker:
            broker["reason"] = "JOURNAL_ONLY"
        if value["execution"] is not None and read_broker:
            execution = value["execution"]
            try:
                broker = self.session.us_order_readback(command, original_id=execution["original_order_id"],
                                                       order_id=execution["broker_order_id"])
                if broker.get("available"):
                    child._record_us_origin(command.execution_id, broker["original_order_id"])
                    if broker["broker_order_id"]:
                        child._bind(command.execution_id, child._key(command.account_id, command.trade_date,
                                                                   broker["broker_order_id"]))
                    if broker["rejected"]:
                        child._rejected_return(command.execution_id)
            except Exception as exc:
                broker = {"available": False, "reason": exc.code if isinstance(exc, ExecutionRejected)
                          else "SDK_READ_FAILED", "resend": False}
            value = child.review_status(review.draft.review_id)
        # One concise local receipt. Full journal/audit stays with its existing owner.
        execution = value["execution"]
        submission_status = "NOT_SUBMITTED" if execution is None else (
            "UNKNOWN" if execution["submit_stage"] == "CLAIMED" or execution["state"] == "UNKNOWN"
            else "REJECTED" if execution["state"] == "REJECTED" else execution["submit_stage"])
        return {"market": "US", "environment": command.environment, "request_id": command.request_id,
                "review_id": value["review_id"], "execution_id": value["execution_id"],
                "symbol": command.symbol, "action": command.action, "quantity": command.quantity,
                "price": command.price, "trade_currency": "USD", "settlement_mode": command.settlement_mode,
                "execution": execution, "submission_status": submission_status, "broker": broker, "resend": False,
                "date_basis": "CLIENT_SUBMISSION_UTC" if command.environment == "PRODUCTION" else "FIXTURE",
                "broker_business_date": None, "observed_at": self._now().isoformat()}

    @serialized
    def manual_us_order(self, *, request_id, symbol, action, quantity, price, settlement_mode):
        """A user's explicit command persists the existing review/claim then sends once."""
        identifier(request_id)
        require(type(quantity) is int and all(type(v) is str for v in (symbol, action, price, settlement_mode)),
                "INVALID_US_COMMAND_FIELD")
        child = self._manual_us_context()
        review = self._manual_us_review(child, request_id)
        requested = (symbol, action, quantity, price, settlement_mode)
        if review is not None:
            c = review.draft.command
            require(requested == (c.symbol, c.action, c.quantity, c.price, c.settlement_mode),
                    "REVIEW_IDEMPOTENCY_CONFLICT")
            if review.execution_id is not None:
                return self._manual_us_output(child, review)  # Includes timeout/crash, across dates/restarts.
        else:
            instrument = self.session.us_instrument(symbol)
            command = UsCommand(child.account_id, child.trade_date, request_id, request_id,
                symbol, action, quantity, price, settlement_mode, child.environment, instrument["revision"])
            draft = Draft(command, "manual-cli", "MANUAL")
            child.create_review(draft)
            review = self._manual_us_review(child, request_id)
        if review.state in {"DRAFT", "PREVIEW"}:
            child.preview_review(review.draft.review_id, expected_revision=review.revision)
            review = self._manual_us_review(child, request_id)
        require(review.snapshot is not None, "REVIEW_NOT_CONFIRMABLE")
        child.confirm_review(review.draft.review_id, expected_revision=review.revision,
                             expected_digest=review.snapshot["digest"])
        return self._manual_us_output(child, self._manual_us_review(child, request_id))

    @serialized
    def manual_us_status(self, request_id=None):
        child = self if self._market_scope == "US" else self._manual_us_context()
        if request_id is None:
            return {"market": "US", "environment": child.environment, "account": "SELECTED_US",
                    **self.session.us_status(), "order_effects": "NOT_REQUESTED"}
        review = self._manual_us_review(child, request_id)
        require(review is not None, "UNKNOWN_US_REQUEST")
        if self._market_scope == "US":
            return self._manual_us_output(child, review, read_broker=False)
        child.query()
        return self._manual_us_output(child, review)

    @serialized
    def manual_us_cancel(self, request_id):
        child = self._manual_us_context()
        review = self._manual_us_review(child, request_id)
        require(review is not None and review.execution_id is not None, "UNKNOWN_US_REQUEST")
        value = self._manual_us_output(child, review)
        execution, command = value["execution"], review.draft.command
        require(execution["broker_order_id"] is not None, "US_ORDER_ID_UNAVAILABLE")
        child.cancel(command.execution_id, child._key(command.account_id, command.trade_date,
                                                     execution["broker_order_id"]))
        return self._manual_us_output(child, review)

    @serialized
    def desk_submit(self, order, selection):
        """One human action over the existing review, selection and claim owner."""
        target = self._manual_us_context() if order.get("market", "TW") == "US" else self._market_target("TW")
        request_id = digest(["desk", selection])
        credit_close = target.market == "TW" and (order["condition"], order["action"]) in {
            ("MARGIN", "Sell"), ("SHORT_SELLING", "Buy")}
        # Closing credit exposure must not create a reversed new-entry strategy.
        require(not credit_close or not order.get("protection") or order["protection"].get("enabled") is False,
                "CREDIT_CLOSE_PROTECTION_UNSUPPORTED")
        rules = StrategyRules(**order["protection"]) if order.get("protection") and not credit_close else None
        if rules:
            rules.validate()
        lineage = {"strategy_id": request_id, "revision": 1} if rules else {}
        if target.market == "US":
            instrument = self.session.us_instrument(order["symbol"])
            value = UsCommand(target.account_id, target.trade_date, request_id, request_id,
                order["symbol"], order["action"], order["quantity_shares"], order["price"],
                order.get("settlement_mode", "MUT"), target.environment, instrument["revision"], **lineage)
        else:
            value = Command(target.account_id, target.trade_date, request_id, request_id,
                order["symbol"], order["action"], order["quantity_shares"], order["price"],
                condition=order["condition"], lot=order["lot"],
                shares_per_unit=1000 if order["lot"] == "Common" else 1, **lineage)
        draft = Draft(value, "MCP", "MANUAL")
        previous = target._manual_us_review(target, request_id)
        if previous is not None and previous.execution_id is not None:
            require(draft_payload(previous.draft) == draft_payload(draft), "REVIEW_IDEMPOTENCY_CONFLICT")
            return target.review_status(previous.draft.review_id)
        if rules and rules.research_management:
            management = rules.research_management
            require(order.get("market", "TW") == "TW", "RESEARCH_MANAGEMENT_MARKET_MISMATCH")
            require(target.trade_date in management["planned_trade_dates"][:management["entry_validity_sessions"]],
                "RESEARCH_ENTRY_WINDOW_EXPIRED")
        preview = target.prepare_candidate(draft, {"selection": selection, "protection": asdict(rules) if rules else None})
        return target.confirm_review(preview["review_id"], expected_revision=preview["review_revision"],
            expected_digest=preview["snapshot"]["digest"], candidate_selection=selection)

    def desk_stage_executions(self, market, intents):
        require(market in {"TW", "US"} and type(intents) is list and 0 < len(intents) <= 100
                and all(type(v) is str and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
                        for v in intents), "INVALID_STAGE_INTENTS")
        target = self._market_target(market)
        require(target is not None, "US_ACCOUNT_UNAVAILABLE")
        result = {}
        with target._journal.connection(readonly=True) as con:
            for intent in intents:
                row = con.execute("SELECT execution_id FROM intents WHERE account_id=? AND intent_id=?",
                    (target.account_id, intent)).fetchone()
                if row and con.execute("SELECT 1 FROM orders WHERE execution_id=?", (row[0],)).fetchone():
                    order = target._status(con, row[0])
                    result[intent] = {key: order[key] for key in ("intent_id", "execution_id", "trade_date",
                        "state", "broker_order_id", "quantity", "filled_shares", "reconcile_required", "submit_stage")}
        return result

    def desk_order(self, market, execution_id):
        target = self._market_target(market)
        require(target is not None, "US_ACCOUNT_UNAVAILABLE")
        with target._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            value = target._status(con, execution_id)
            command = target._command(con, execution_id)
            plan_id = None
            if market == "US" and command.strategy_id:
                claim = con.execute("SELECT payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?",
                                    (execution_id,)).fetchone()
                plan_id = json.loads(claim[0]).get("trade_plan_id")
        strategy = target.strategy_status(command.strategy_id) if command.strategy_id and not plan_id else None
        return {"market": market, "execution": value, "command": command_payload(command), "protection": strategy,
                **({"trade_plan_id": plan_id} if plan_id else {})}

    @serialized
    def desk_cancel(self, market, execution_id):
        value = self.desk_order(market, execution_id)
        require(not value.get("trade_plan_id"), "TRADE_PLAN_ORDER_USE_PLAN_CONTROL")
        target = self._manual_us_context() if market == "US" else self._market_target("TW")
        order = value["execution"]
        require(order["broker_order_id"] is not None, "BROKER_ORDER_ID_UNAVAILABLE")
        target.cancel(execution_id, target._key(target.account_id, order["trade_date"], order["broker_order_id"]))
        return self.desk_order(market, execution_id)

    @serialized
    def desk_protection(self, market, execution_id, rules, request_id, expected_revision):
        value = self.desk_order(market, execution_id)
        require(not value.get("trade_plan_id"), "TRADE_PLAN_ORDER_USE_PLAN_CONTROL")
        target = self._manual_us_context() if market == "US" else self._market_target("TW")
        sid = value["execution"]["strategy_id"]
        require(sid is not None, "ORDER_HAS_NO_PROTECTION")
        target.revise_strategy(sid, StrategyRules(**rules),
            SourceSnapshot(request_id, target._now().isoformat(), {"execution_id": execution_id, "actor": "MCP_USER"}),
            request_id=request_id, expected_revision=expected_revision)
        return self.desk_order(market, execution_id)

    @serialized
    def desk_protection_draft(self, market, execution_id, rules, request_id, expected_revision):
        from execution.validation import integer

        integer(expected_revision, positive=True)
        target = self._market_target(market)
        require(target is not None and target.market == market, "COMMAND_SESSION_MISMATCH")
        require(rules.get("enabled") is False, "DISABLED_PROTECTION_REQUIRED")
        if market == "US":
            require(not self.desk_order(market, execution_id).get("trade_plan_id"), "TRADE_PLAN_ORDER_USE_PLAN_CONTROL")
        proposed = StrategyRules(**rules)
        proposed.validate()
        # Exit requests can change without a strategy revision. Inspect them in
        # the same transaction as replay. No login, price evaluation or pump wake.
        with target._transaction() as con:
            sid = target._command(con, execution_id).strategy_id
            require(sid is not None, "ORDER_HAS_NO_PROTECTION")
            strategy = target._strategy(target._strategies(con), sid)
            require(not target.strategy_effects and not strategy.rules.enabled
                    and strategy.target_position is None and strategy.exit_reason is None,
                    "INACTIVE_PROTECTION_REQUIRED")
            for child in strategy.exits:
                order = target._exit_order_status(con, child.execution_id)
                require(not pending(child, order) and not order["reconcile_required"],
                        "INACTIVE_PROTECTION_REQUIRED")
            prior = strategy.requests.get(request_id)
            # Reuse only the recorded timestamp. _strategy_request still compares
            # the complete original identity, revision, rules and source on replay.
            at = (prior[1]["source_snapshot"]["observed_at"]
                  if prior and prior[0] == "STRATEGY_REVISED" else target._now().isoformat())
            source = SourceSnapshot(request_id, at, {"execution_id": execution_id, "action": "protection-draft"})
            target._strategy_request(con, sid, "STRATEGY_REVISED", expected_revision + 1,
                {"request_id": request_id, "rules": asdict(proposed), "source_snapshot": source_payload(source)})
        return self.desk_order(market, execution_id)

    def start_managed(self, *, retry_base=5.0, retry_cap=300.0, heartbeat=60.0, shutdown=None):
        """One shared lifecycle worker. Native composition holds its process lease.

        Account discovery may precede Journal opening, as in native prepare();
        no command is admitted until replay has verified the existing Journal.
        No persisted trading intent is dispatched by this worker.
        """
        require(self._parent is None, "SHARED_CONTEXT_LIFECYCLE_OWNED")
        require(not self._started and self._lifecycle_worker is None, "RUNTIME_ALREADY_STARTED")
        require(0 < retry_base <= retry_cap and heartbeat > 0, "INVALID_RECOVERY_POLICY")
        self._lease.acquire()
        try:
            if self._market_scope and self.path.exists():
                # Journal replay is independent of login windows and broker availability.
                import sqlite3
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as con:
                    account = con.execute("SELECT value FROM metadata WHERE key='account_id'").fetchone()
                require(account is not None, "JOURNAL_IDENTITY_MISMATCH")
                settings = getattr(self.session._factory, "settings", None)
                configured = getattr(settings, "us_account" if self.market == "US" else "account", None)
                require(configured in {None, "", account[0]}, "JOURNAL_IDENTITY_MISMATCH")
                self.account_id = self.session.account_id = account[0]
                self._open_journal()
        except BaseException:
            self._lease.release()
            raise
        self._managed = True
        self._desired, self._actual = "ONLINE", "STARTING"
        self._lifecycle_stop.clear()
        self._lifecycle_worker = Thread(target=self._connection_loop,
            args=(retry_base, retry_cap, heartbeat, shutdown), name="execution-connection", daemon=True)
        self._lifecycle_worker.start()

    def _connection_loop(self, retry_base, retry_cap, heartbeat, shutdown=None):
        due, healthy_since = 0.0, None
        while not self._lifecycle_stop.is_set() and not (shutdown is not None and shutdown.is_set()):
            now = self._monotonic()
            demand = self._connection_demand()
            windows = set(demand["active_windows"])
            if not demand["required_online"] and not self._manual_connection_required():
                # No scheduled/manual demand: keep healthy sessions, no login/probe.
                self._retry_at = None
                if not self.session.connected and self._actual != "BLOCKED":
                    self._actual = "WAITING_WINDOW"
                self._lifecycle_stop.wait(0.1)
                continue
            recovering = self.session.needs_reconnect()
            if self._actual == "ONLINE" and recovering:
                self._actual = "RECOVERING"
                due = now + retry_base
            if self._actual == "BLOCKED":
                if windows - self._blocked_windows:
                    try:
                        with self.operation("reassess_connection", blocking=False, background=True):
                            if self._lifecycle_stop.is_set():
                                break
                            allowed = (not (self._login_recovery is not None and self._login_recovery["state"] == "BLOCKED")
                                       and self.session.reassess_blocked(self._last_connection_error))
                            self._blocked_windows.update(windows)
                            self._blocked_reassessment = {"windows": sorted(windows),
                                "outcome": "RETRY_ALLOWED" if allowed else "STILL_BLOCKED",
                                "reason": self._last_connection_error}
                            if allowed:
                                self._actual, due = "RECOVERING", now
                                recovering = self.session.needs_reconnect()
                    except ExecutionRejected as exc:
                        if exc.code != "EXECUTOR_BUSY":
                            self._blocked_windows.update(windows)
                            self._last_connection_error = exc.code
                            self._blocked_reassessment = {"windows": sorted(windows),
                                "outcome": "STILL_BLOCKED", "reason": exc.code}
                    except Exception:
                        self._blocked_windows.update(windows)
                        self._last_connection_error = "KGI_SESSION_CLOSE_UNVERIFIED" if self.session.close_unverified else "CONNECTION_REASSESSMENT_FAILED"
                        self._blocked_reassessment = {"windows": sorted(windows),
                            "outcome": "STILL_BLOCKED", "reason": self._last_connection_error}
                if self._actual == "BLOCKED":
                    self._lifecycle_stop.wait(0.1)
                    continue
            if now < due:
                self._lifecycle_stop.wait(0.1)
                continue
            try:
                with self.operation("recover" if recovering else "heartbeat", blocking=False, background=True):
                    if self._lifecycle_stop.is_set():
                        break
                    if (not self._connection_demand()["required_online"]
                            and not self._manual_connection_required()):
                        continue
                    previous_day = self.trade_date
                    self.session.refresh_market_dates()
                    self.trade_date = self.session.trade_date
                    if self.trade_date != previous_day:
                        with self._mutex:
                            self._prices.clear()
                            self._cash_inventory = None
                    if recovering:
                        self._actual = "RECOVERING" if self._started else "CONNECTING"
                        if self.session.bound:
                            self.session.close()  # Must finish before a second login.
                        self.session.trade_date = self.session.current_day()
                        if self._login_recovery is not None and self._login_recovery["state"] == "RETRY_PENDING":
                            self._login_recovery = {**self._login_recovery, "state": "RETRYING", "retry_attempts": 1}
                        # Replay or previous logout can finish after a gateway Stop.
                        if self._lifecycle_stop.is_set() or (shutdown is not None and shutdown.is_set()):
                            break
                        self.session.start()
                        self.account_id, self.trade_date = self.session.account_id, self.session.trade_date
                        if not self._started:
                            self._open_journal()
                        else:
                            with self._mutex:
                                self._prices.clear()
                                self._cash_inventory = None
                            with self._transaction() as con:
                                self._append(con, "RECONNECT", None, {"resend": False})
                        self._watch_strategy_prices()
                    if self._market_scope:
                        health = self.reconcile(include_us=False)
                    elif not recovering and self.us_runtime and not demand["markets"]["TW"]["required_online"] and demand["markets"]["US"]["required_online"]:
                        health = self.us_runtime.reconcile()
                    else:
                        health = self.reconcile(include_us=recovering or demand["markets"]["US"]["required_online"])
                    if self._login_recovery is not None and self._login_recovery["state"] == "RETRYING":
                        require(health.get("status") in {"AVAILABLE", "PARTIAL"}, "KGI_RECOVERY_READBACK_UNVERIFIED")
                    if health.get("failure_kind") == "TRANSPORT":
                        raise ConnectionError("BROKER_READ_TRANSPORT_FAILED")
                    if self._strategy_worker is None:
                        self._strategy_stop.clear()
                        self._strategy_worker = Thread(target=self._strategy_loop, name="execution-strategy", daemon=True)
                        self._strategy_worker.start()
                        self._wake_strategies()
                    if self._lifecycle_stop.is_set():
                        break
                    if self.session.needs_reconnect():
                        raise ConnectionError("SESSION_RECOVERY_REQUIRED")
                    self._actual = "ONLINE"
                    if self._login_recovery is not None and self._login_recovery["state"] == "RETRYING":
                        self._login_recovery = {**self._login_recovery, "state": "RECOVERED", "readback_status": health["status"]}
                    self._retry_at = None
                    self._last_connection_error = None
                    healthy_since = self._monotonic() if healthy_since is None else healthy_since
                    if self._monotonic() - healthy_since >= heartbeat:
                        self._retry_attempt = 0
                    due = self._monotonic() + heartbeat
            except SessionRecoveryRequired as exc:
                if self._lifecycle_stop.is_set():
                    break
                self._last_connection_error = exc.code
                if self._login_recovery is not None:
                    self._actual, self._retry_at = "BLOCKED", None
                    self._blocked_windows = windows
                    self._login_recovery = {**self._login_recovery, "state": "BLOCKED", "error_code": exc.code}
                else:
                    self._login_recovery = {"code": exc.code, "state": "RETRY_PENDING", "retry_attempts": 0,
                        "retry_limit": 1, "budget_scope": "NATIVE_OWNER_LIFETIME", "initial_cleanup_verified": True}
                    self._actual = "BACKOFF"
                    self._retry_attempt += 1
                    healthy_since = None
                    due = self._monotonic() + retry_base
                    self._retry_at = (self._now() + timedelta(seconds=retry_base)).isoformat()
            except ExecutionRejected as exc:
                if exc.code == "EXECUTOR_BUSY":
                    self._lifecycle_stop.wait(0.1)
                    continue
                self._actual, self._last_connection_error = "BLOCKED", exc.code
                self._retry_at = None
                self._blocked_windows = windows
                if self._login_recovery is not None:
                    self._login_recovery = {**self._login_recovery, "state": "BLOCKED", "error_code": exc.code}
            except Exception as exc:
                self._last_connection_error = (exc.code if isinstance(exc, SessionTransportError) else
                    "CONNECTION_TRANSPORT_FAILED" if isinstance(exc, (TimeoutError, ConnectionError)) else
                    "CONNECTION_FAILED_UNCLASSIFIED")
                bounded_recovery = self._login_recovery is not None and self._login_recovery["state"] in {"RETRY_PENDING", "RETRYING"}
                if bounded_recovery or self.session.close_unverified or not isinstance(exc, (TimeoutError, ConnectionError)):
                    self._actual = "BLOCKED"
                    self._retry_at = None
                    self._blocked_windows = windows
                    if bounded_recovery:
                        self._login_recovery = {**self._login_recovery, "state": "BLOCKED",
                                                "error_code": self._last_connection_error}
                else:
                    self._actual = "BACKOFF"
                    self._retry_attempt += 1
                    healthy_since = None
                    delay = min(retry_cap, retry_base * 2 ** min(self._retry_attempt - 1, 16))
                    delay = min(retry_cap, random.uniform(delay * 0.8, delay * 1.2))
                    due = self._monotonic() + delay
                    self._retry_at = (self._now() + timedelta(seconds=delay)).isoformat()
            # Observe disconnect/date rollover promptly, but never retry inside a
            # callback. A minimum delay also bounds repeated disconnect storms.
            self._lifecycle_stop.wait(0.1)
        self._actual = "STOPPING"
        try:
            with self.operation("logout"):
                self.session.close()
            with self._connection_intent_lock:
                self._actual = "OFFLINE"
        except Exception:
            with self._connection_intent_lock:
                self._actual, self._last_connection_error = "BLOCKED", "KGI_SESSION_CLOSE_UNVERIFIED"

    def _record_broker_read(self, status, sources=(), *, failure_kind=None):
        self._last_broker_read = {"status": status, "observed_at": datetime.now(timezone.utc).isoformat(),
            "session_generation": self.session.generation, "sources": [asdict(s) for s in sources],
            "failure_kind": failure_kind}

    def start(self):
        require(self._parent is None, "SHARED_CONTEXT_LIFECYCLE_OWNED")
        require(not self._started, "RUNTIME_ALREADY_STARTED")
        self._lease.acquire()
        try:
            self._open_journal()
            self._desired = "ONLINE"
            self.session.start()
            self._actual = "ONLINE"
            result = self.reconcile()
            self._watch_strategy_prices()
            if self._strategy_worker is None:
                self._strategy_stop.clear()
                self._strategy_worker = Thread(target=self._strategy_loop, name="execution-strategy", daemon=True)
                self._strategy_worker.start()
                self._wake_strategies()
            return result
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _install_journal_indexes(con):
        con.execute("CREATE INDEX IF NOT EXISTS journal_trade_plan_seq ON journal(seq) WHERE kind='TRADE_PLAN'")
        con.execute("CREATE INDEX IF NOT EXISTS journal_kind_execution_seq ON journal(kind,execution_id,seq)")
        con.execute("CREATE INDEX IF NOT EXISTS journal_quarantined_order ON journal("
                    "json_extract(payload,'$.fields.OrderNo'),seq) WHERE kind='REPORT_ROW_QUARANTINED'")

    def _open_journal(self):
        self._journal = Journal(self.path, self.account_id, scope=
            {"market": "US", "environment": self.environment} if self.market == "US" else None)
        self.verify()
        self._started = True
        # Acquiring the OS lease proves the previous owner has exited. An
        # abandoned claim is uncertainty, never permission to dispatch again.
        with self._transaction() as con:
            # Both regional journals replay the same Trade Plan event stream.
            self._install_journal_indexes(con)
            self._stop_rule_changes.add(con)
            for row in con.execute("SELECT * FROM orders").fetchall():
                state = state_from(json.loads(row["state"]))
                if state.state in {OrderStatus.PENDING, OrderStatus.CANCEL_PENDING, OrderStatus.RECONCILING}:
                    state = self._reduce(state, EventKind.TIMEOUT)
                    self._save(con, row["execution_id"], state)
                con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=? AND submit_stage!='NOT_SENT'", (row["execution_id"],))
            self._append(con, "STARTUP", None, {"replay_send": False})

    def close(self):
        require(self._parent is None, "SHARED_CONTEXT_LIFECYCLE_OWNED")
        self.request_offline()
        if self._lifecycle_worker is not None:
            self._lifecycle_worker.join(timeout=5)
            require(not self._lifecycle_worker.is_alive(), "LIFECYCLE_BUSY_CLOSE_UNVERIFIED")
            self._lifecycle_worker = None
        self._strategy_stop.set()
        self._strategy_wake.set()
        if self._strategy_worker is not None:
            self._strategy_worker.join(timeout=5)
            require(not self._strategy_worker.is_alive(), "STRATEGY_WORKER_NOT_STOPPED")
            self._strategy_worker = None
        # An unconfirmed logout must not release ownership to a second session.
        self.session.close()
        if self.us_runtime is not None:
            self.us_runtime._started = False
            self.us_runtime._desired, self.us_runtime._actual = "OFFLINE", "OFFLINE"
            self.us_runtime._lease.release()
        self._started = False
        self._lease.release()
        self._actual = "OFFLINE"

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def _transaction(self):
        require(self._started, "RUNTIME_NOT_STARTED")
        queued_at = time.monotonic()
        with self._mutex, self._journal.connection() as con:
            con.execute("BEGIN IMMEDIATE")
            acquired_at = time.monotonic()
            with self._workflow_lock:
                self._writable_workflows[con] = None
            try:
                yield con
                levels = self._stop_levels(con) if con in self._stop_rule_changes else None
                periods = (self._preorder_periods(con) if self.market == "US" and levels is not None else None)
                con.commit()
                if periods is not None:
                    self._us_preorder_periods = periods
                # Publish only committed rules, under the same mutex as ticks.
                if levels is not None:
                    self._trade_stop_levels = levels
                with self._workflow_lock:
                    self._publish_workflow(self._writable_workflows[con])
                if con in self._stop_transactions:
                    self._last_stop_commit = {"committed_at": self._now().isoformat(),
                        "lock_wait_seconds": acquired_at - queued_at,
                        "transaction_seconds": time.monotonic() - acquired_at}
                    if not self._protection_pending.is_set():
                        self._pending_plan_stops.clear()
                        self._pending_strategy_stop = False
                    plans = self._transaction_plan_stops.get(con, {})
                    if plans and self.market == "US":
                        # Keep accepting book updates while the priority pass
                        # cancels TP, before the next subscription refresh.
                        self._us_stop_bid_interest = self._us_stop_bid_interest.union(plans.values())
                    self._pending_plan_stops.update(dict.fromkeys(plans, time.perf_counter()))
                    self._pending_strategy_stop |= not bool(plans)
                    self._stop_epoch += 1
                    self._protection_pending.set()
                    self._strategy_idle.clear()
                    self._strategy_wake.set()
                    with self._foreground_condition:
                        self._foreground_condition.notify_all()
            except BaseException:
                con.rollback()
                raise
            finally:
                self._transaction_plan_stops.pop(con, None)
                self._stop_transactions.discard(con)
                self._stop_rule_changes.discard(con)
                with self._workflow_lock:
                    del self._writable_workflows[con]

    def _now(self):
        value = self._clock()
        instant(value)
        return value

    def _append(self, con, kind, execution_id, payload, event_key=None, *, occurred_at=None):
        now = occurred_at or self._now().isoformat()
        if event_key is None:
            sequence = con.execute("SELECT coalesce(max(seq),0)+1 FROM journal").fetchone()[0]
            event_key = f"local-{sequence}"
        con.execute("INSERT INTO journal(event_key,execution_id,kind,occurred_at,payload) VALUES (?,?,?,?,?)",
                    (event_key, execution_id, kind, now, encoded(payload)))

    def _reduce(self, state, kind, *, total=0, price=None):
        now = self._now()
        # Local processing order is not a claim about broker chronology.
        if state.events:
            now = max(now, state.events[-1].occurred_at)
        control = kind in {EventKind.TIMEOUT, EventKind.RECONCILE, EventKind.CANCEL_REQUESTED}
        fact = OrderFact(f"local-{len(state.events)+1}", state.order_id, kind, now,
                         None if control else state.last_report_sequence + 1, total, price)
        return reduce_order(state, fact, now)[0]

    def _save(self, con, execution_id, state):
        previous = state_from(json.loads(self._row(con, execution_id)["state"]))
        if previous.cumulative_filled != state.cumulative_filled:
            self._stop_rule_changes.add(con)
        require(state.events[:len(previous.events)] == previous.events, "NON_APPEND_REDUCTION")
        con.execute("UPDATE orders SET state=? WHERE execution_id=?", (state_payload(state), execution_id))
        self._append(con, "ORDER_REDUCED", execution_id,
                     {"events": json.loads(state_payload(state))["events"][len(previous.events):]})

    @staticmethod
    def _row(con, execution_id):
        row = con.execute("SELECT * FROM orders WHERE execution_id=?", (execution_id,)).fetchone()
        require(row is not None, "UNKNOWN_EXECUTION")
        return row

    @staticmethod
    def _command(con, execution_id):
        return command_from(json.loads(con.execute("SELECT payload FROM intents WHERE execution_id=?", (execution_id,)).fetchone()[0]))

    def _status(self, con, execution_id, *, command=None):
        row = self._row(con, execution_id)
        command = command or self._command(con, execution_id)
        state = state_from(json.loads(row["state"]))
        fills = [dict(f) for f in con.execute("SELECT fill_id,quantity,price,source_time FROM fills WHERE execution_id=? ORDER BY fill_id", (execution_id,))]
        result = {"execution_id": execution_id, "intent_id": command.intent_id,
                "request_id": command.request_id, "space_id": command.space_id,
                "strategy_id": command.strategy_id, "revision": command.revision,
                "broker_order_id": row["broker_id"], "trade_date": row["trade_date"],
                "state": state.state.value, "filled_shares": state.cumulative_filled,
                "quantity": command.quantity, "submit_claims": 1,
                "price": command.price, "price_type": getattr(command, "price_type", "LIMIT"),
                "broker_attempts_max": 0 if row["submit_stage"] == "NOT_SENT" else 1,
                "submit_stage": row["submit_stage"], "cancel_stage": row["cancel_stage"],
                "reconcile_required": bool(row["reconcile_required"]), "fills": fills}
        for operation in ("submit", "cancel"):
            if row[f"{operation}_stage"] == "NOT_SENT":
                proof = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind=? ORDER BY seq DESC LIMIT 1",
                    (execution_id, f"{operation.upper()}_NOT_SENT")).fetchone()
                detail = json.loads(proof[0]) if proof else {}
                result[f"{operation}_error"] = detail.get("reason")
                if operation == "submit" and detail.get("capacity_block"):
                    result["submit_capacity_block"] = detail["capacity_block"]
        if self.market == "US":
            aggregate = con.execute("SELECT payload FROM journal WHERE kind='US_ORDER_TOTAL_OBSERVED' AND execution_id=? ORDER BY seq DESC LIMIT 1", (execution_id,)).fetchone()
            result.update(market="US", environment=self.environment, settlement_mode=command.settlement_mode,
                          original_order_id=self._us_origin(con, execution_id), fill_history_complete=False,
                          confirmed_filled_shares=state.cumulative_filled,
                          filled_shares=state.cumulative_filled if aggregate else None,
                          fill_status="BROKER_CUMULATIVE" if aggregate else "UNQUALIFIED")
        return result

    def status(self, execution_id):
        require(self._journal is not None, "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            return self._status(con, execution_id)

    def submit(self, command: Command):
        """Retired client entry: new exposure requires the canonical confirm path."""
        require(False, "CONFIRMED_REVIEW_REQUIRED")

    @serialized
    def _submit_engine(self, command: Command, *, review_id=None):
        require(type(command) is (UsCommand if self.market == "US" else Command), "INVALID_COMMAND")
        command.validate()
        require((command.account_id, command.trade_date) == (self.account_id, self.trade_date), "COMMAND_SESSION_MISMATCH")
        if self.market == "US":
            self.session.admit(command)
        execution_id = command.execution_id
        if command.action == "Sell" and command.condition == "CASH":
            with self._journal.connection(readonly=True) as con:
                if any(p.state == "ARMED" for p in self._exit_plans(con).values()):
                    self._refresh_cash_inventory()
        with self._transaction() as con:
            reviews = self._reviews(con)
            strategy = self._strategies(con).get(command.strategy_id)
            require(strategy is None or strategy.entry == command, "STRATEGY_ENTRY_ALREADY_BOUND")
            if review_id is None:
                require(not any(r.draft.command.account_id == command.account_id and
                    (r.draft.command.request_id == command.request_id or
                     r.draft.command.intent_id == command.intent_id) for r in reviews.values()),
                    "CONFIRMED_REVIEW_REQUIRED")
            else:
                review = self._review(reviews, review_id)
                require(review.state in {"CONFIRMED", "EXECUTION"} and
                        command_payload(review.draft.command) == command_payload(command), "CONFIRMED_REVIEW_REQUIRED")
            claimed = self._claim_command(con, command, {"review_id": review_id} if review_id else {})
            if claimed and review_id is not None:
                self._review_append(con, "REVIEW_EXECUTION_CLAIMED", review_id, review.revision,
                                    {"digest": review.snapshot["digest"], "execution_id": execution_id})
                binding = self._candidate_binding(con, execution_id)
                if binding and binding["protection"] is not None:
                    self._strategy_append(con, "STRATEGY_CREATED", command.strategy_id, command.revision,
                        {"review_id": review_id, "review_digest": review.snapshot["digest"],
                         "rules": asdict(StrategyRules(**binding["protection"])), "consent_policy": CONSENT_POLICY,
                         "source_snapshot": source_payload(SourceSnapshot(binding["selection"]["pending_id"],
                             self._now().isoformat(), binding["selection"]))})
            if claimed:
                self._fault("before_claim_commit")
        if not claimed:
            return self.status(execution_id)
        if review_id is not None and binding and binding["protection"] is not None:
            self._watch_strategy_prices()
        return self._dispatch_claimed(command)

    def _claim_command(self, con, command, lineage):
        """Only called inside this owner's transaction, for review or consent exit."""
        command.validate()
        require((command.account_id, command.trade_date) == (self.account_id, self.trade_date),
                "COMMAND_SESSION_MISMATCH")
        execution_id = command.execution_id
        existing = con.execute("SELECT * FROM intents WHERE account_id=? AND (request_id=? OR intent_id=?)",
                               (command.account_id, command.request_id, command.intent_id)).fetchall()
        if existing:
            require(len(existing) == 1 and existing[0]["payload"] == encoded(command_payload(command)), "IDEMPOTENCY_CONFLICT")
            return False
        if command.action == "Sell" and command.condition == "CASH" and not lineage.get("trade_plan_id") and (lineage.get("exit_plan_id")
                or any(p.state == "ARMED" for p in self._exit_plans(con).values())):
            capacity = self._cash_exit_view(con, command.symbol, exclude_execution_id=execution_id,
                                           exclude_exit_plan_id=lineage.get("exit_plan_id"),
                                           exclude_strategy_id=lineage.get("strategy_id"),
                                           incremental=bool(lineage.get("strategy_id")))
            require(capacity["executable_quantity"] >= command.quantity, "EXIT_PLAN_INVENTORY_RESERVED")
        con.execute("INSERT INTO intents VALUES (?,?,?,?,?)", (execution_id, command.account_id,
                    command.request_id, command.intent_id, encoded(command_payload(command))))
        state = OrderProgress(execution_id, command.quantity, OrderStatus.PENDING, self._now())
        con.execute("INSERT INTO orders(execution_id,account_id,trade_date,state,submit_stage) VALUES (?,?,?,?,?)",
                    (execution_id, command.account_id, command.trade_date, state_payload(state), "CLAIMED"))
        self._append(con, "SUBMIT_CLAIMED", execution_id,
                     {"command": command_payload(command), "initial_state": json.loads(state_payload(state)), **lineage})
        return True

    def _dispatch_claimed(self, command, *, cash_guard=False, readback=True, before_send=None):
        # The caller owns a newly committed claim. Never scan/replay claims here.
        execution_id = command.execution_id
        self._fault("after_claim")
        capacity_block = {}
        if (before_send is None and self.market == "TW" and self.session.cash_inventory_required
                and (command.action, command.condition) == exit_side(command.condition.lower())
                and command.condition in ("CASH", "SHORT_SELLING")):
            before_send = lambda: self._manual_capacity(command, capacity_block)
        if before_send is None and self.market == "US" and command.action == "Sell":
            with self._journal.connection(readonly=True) as con:
                if any(t.authorized and t.key == scope(command) and self._plan_lineage(con, t)
                       for t in self._trades(con).values()):
                    before_send = lambda: self._manual_capacity(command, capacity_block)
        if before_send is None and command.action == "Sell" and command.condition == "CASH":
            with self._journal.connection(readonly=True) as con:
                cash_guard = cash_guard or any(p.state == "ARMED" for p in self._exit_plans(con).values())
        sdk_started = time.perf_counter()
        timing = {}
        timing_args = {"timing": timing} if self.market == "TW" else {}
        try:
            if before_send is not None or cash_guard:
                returned = self.session.submit(command, before_send=lambda:
                    (before_send is None or before_send()) and (not cash_guard or self._check_cash_exit(command)), **timing_args)
            else:
                returned = self.session.submit(command, **timing_args)  # deliberately outside SQLite/mutex
        except Exception:
            self._uncertain(execution_id, "SUBMIT_UNKNOWN")
            return self.status(execution_id)
        finally:
            with self._transaction() as con:
                self._append(con, "SDK_OPERATION_TIMING", execution_id,
                    {"operation": "submit", "elapsed_seconds": time.perf_counter() - sdk_started, **timing})
        if returned.not_sent is not None:
            self._not_sent(command, returned.not_sent, capacity_block=capacity_block)
            return self.status(execution_id)
        self._fault("after_effect")
        broker_id = returned.order_id
        if self.market == "US":
            self._record_us_origin(execution_id, returned.original_id)
        if broker_id:
            self._bind(execution_id, self._key(command.account_id, command.trade_date, broker_id))
        if returned.rejected:
            self._rejected_return(execution_id)
        with self._transaction() as con:
            con.execute("UPDATE orders SET submit_stage='RETURNED' WHERE execution_id=?", (execution_id,))
            self._append(con, "SUBMIT_RETURNED", execution_id, {"broker_id": broker_id or None})
        if not broker_id and not returned.rejected:
            self._uncertain(execution_id, "SUBMIT_RESULT_UNKNOWN")
        self._fault("after_binding")
        if not readback:
            self._wake_strategies(query=True)
            return self.status(execution_id)
        self.query()  # one readback; Pending/timeout never causes another submit
        if self.status(execution_id)["state"] == "PENDING":
            self._uncertain(execution_id, "SUBMIT_RESULT_UNKNOWN")
        return self.status(execution_id)

    @staticmethod
    def _review_records(con):
        return [(r["kind"], r["occurred_at"], json.loads(r["payload"])) for r in con.execute(
            "SELECT kind,occurred_at,payload FROM journal WHERE kind LIKE 'REVIEW_%' ORDER BY seq")]

    def _reviews(self, con):
        return self._workflow(con)[1]

    def _publish_workflow(self, projection):
        if projection is not None and projection[0] >= self._committed_workflow[0]:
            self._committed_workflow = projection

    def _workflow(self, con):
        """Replay only the immutable Journal suffix visible to this connection."""
        with self._workflow_lock:
            through = con.execute("SELECT coalesce(max(seq),0) FROM journal").fetchone()[0]
            writable = con in self._writable_workflows
            cached = self._writable_workflows.get(con) or self._committed_workflow
            after, reviews, strategies = cached if cached[0] <= through else (0, {}, {})
            if after == through:
                return after, reviews, strategies
            review_records, strategy_records = [], []
            for row in con.execute(
                    "SELECT kind,occurred_at,payload FROM journal WHERE seq>? AND seq<=? "
                    "AND (kind LIKE 'REVIEW_%' OR kind LIKE 'STRATEGY_%') ORDER BY seq", (after, through)):
                records = review_records if row["kind"].startswith("REVIEW_") else strategy_records
                records.append((row["kind"], row["occurred_at"], json.loads(row["payload"])))
            if review_records:
                reviews = replay(review_records, initial=reviews)
            if strategy_records:
                strategies = replay_strategies(strategy_records, reviews, initial=strategies)
            projection = through, reviews, strategies
            if writable:
                self._writable_workflows[con] = projection
            else:
                self._publish_workflow(projection)
            return projection

    @staticmethod
    def _review(reviews, review_id):
        from execution.validation import identifier
        identifier(review_id)
        require(review_id in reviews, "UNKNOWN_REVIEW")
        return reviews[review_id]

    def _review_append(self, con, kind, review_id, revision, extra):
        now = self._now().isoformat()
        payload = {"review_version": REVIEW_VERSION, "review_id": review_id,
                   "review_revision": revision, **extra}
        # The same pure replay validates writes and startup before session IO.
        reviews = replay([(kind, now, payload)], initial=self._reviews(con))
        execution_id = reviews[review_id].draft.command.execution_id
        self._append(con, kind, execution_id, payload, occurred_at=now)

    def _validate_draft(self, draft):
        require(self.session.date_matches(), "SESSION_DATE_EXPIRED")
        require(type(draft) is Draft, "INVALID_DRAFT")
        draft.validate()
        require(type(draft.command) is (UsCommand if self.market == "US" else Command), "COMMAND_MARKET_MISMATCH")
        require((draft.command.account_id, draft.command.trade_date) ==
                (self.account_id, self.trade_date), "COMMAND_SESSION_MISMATCH")
        if self.market == "US":
            self.session.admit(draft.command)

    @serialized
    def create_review(self, draft: Draft):
        self._validate_draft(draft)
        with self._transaction() as con:
            self._ensure_review(con, draft)
        return self.review_status(draft.review_id)

    def _ensure_review(self, con, draft):
        existing = self._reviews(con).get(draft.review_id)
        if existing is not None:
            require(existing.draft == draft, "REVIEW_IDEMPOTENCY_CONFLICT")
        else:
            command = draft.command
            require(not con.execute("SELECT 1 FROM intents WHERE account_id=? AND (request_id=? OR intent_id=?)",
                    (command.account_id, command.request_id, command.intent_id)).fetchone(), "IDENTITY_ALREADY_EXECUTED")
            self._review_append(con, "REVIEW_DRAFTED", draft.review_id, 1, {"draft": draft_payload(draft)})

    @staticmethod
    def _candidate_binding(con, execution_id):
        rows = con.execute("SELECT payload FROM journal WHERE kind='CANDIDATE_REVIEW_BOUND' AND execution_id=?",
                           (execution_id,)).fetchall()
        require(len(rows) <= 1, "CANDIDATE_BINDING_CONFLICT")
        return json.loads(rows[0][0]) if rows else None

    @serialized
    def prepare_candidate(self, draft, binding):
        self._validate_draft(draft)
        validate_binding(binding, draft)
        with self._transaction() as con:
            self._ensure_review(con, draft)
            previous = self._candidate_binding(con, draft.command.execution_id)
            if previous is None:
                require(self._reviews(con)[draft.review_id].state == "DRAFT", "CANDIDATE_BINDING_TOO_LATE")
                self._append(con, "CANDIDATE_REVIEW_BOUND", draft.command.execution_id, binding)
            else:
                require(previous == binding, "CANDIDATE_BINDING_CONFLICT")
        return self.preview_review(draft.review_id, expected_revision=1)

    def preview_review(self, review_id, *, expected_revision):
        from execution.validation import integer
        integer(expected_revision, positive=True)
        with self._transaction() as con:
            review = self._review(self._reviews(con), review_id)
            require(review.revision == expected_revision, "STALE_REVIEW_REVISION")
            require(review.state in {"DRAFT", "PREVIEW"}, "REVIEW_NOT_PREVIEWABLE")
            if review.state == "DRAFT":
                value = snapshot(review.draft, review.revision, self._now().isoformat())
                self._review_append(con, "REVIEW_PREVIEWED", review_id, review.revision, {"snapshot": value})
        return self.review_status(review_id)

    @serialized
    def revise_review(self, review_id, draft: Draft, *, expected_revision):
        from execution.validation import integer
        integer(expected_revision, positive=True)
        self._validate_draft(draft)
        with self._transaction() as con:
            review = self._review(self._reviews(con), review_id)
            require(self._candidate_binding(con, review.draft.command.execution_id) is None, "CANDIDATE_REVISE_AT_OWNER")
            require(review.revision == expected_revision, "STALE_REVIEW_REVISION")
            self._review_append(con, "REVIEW_REVISED", review_id, review.revision + 1, {"draft": draft_payload(draft)})
        return self.review_status(review_id)

    def reject_review(self, review_id, *, expected_revision, reason="USER_REJECTED"):
        from execution.validation import integer
        integer(expected_revision, positive=True)
        with self._transaction() as con:
            review = self._review(self._reviews(con), review_id)
            require(review.revision == expected_revision, "STALE_REVIEW_REVISION")
            self._review_append(con, "REVIEW_REJECTED", review_id, review.revision, {"reason": reason})
        return self.review_status(review_id)

    @serialized
    def confirm_review(self, review_id, *, expected_digest, expected_revision, candidate_selection=None):
        expected(expected_revision, expected_digest)
        with self._transaction() as con:
            review = self._review(self._reviews(con), review_id)
            require(review.revision == expected_revision, "STALE_REVIEW_REVISION")
            require(review.state in {"PREVIEW", "CONFIRMED", "EXECUTION"}, "REVIEW_NOT_CONFIRMABLE")
            require(review.snapshot is not None and review.snapshot["digest"] == expected_digest,
                    "REVIEW_DIGEST_MISMATCH")
            binding = self._candidate_binding(con, review.draft.command.execution_id)
            require((binding is None and candidate_selection is None) or
                    (binding is not None and binding["selection"] == candidate_selection), "CANDIDATE_SELECTION_REQUIRED")
            self._validate_draft(review.draft)
            strategy = self._strategies(con).get(review.draft.command.strategy_id)
            require(strategy is None or strategy.entry == review.draft.command, "STRATEGY_ENTRY_ALREADY_BOUND")
            if review.state == "PREVIEW":
                self._review_append(con, "REVIEW_CONFIRMED", review_id, review.revision, {"digest": expected_digest})
                self._fault("before_confirmation_commit")
        # No background replay. An explicit repeat confirm can continue only if
        # no submit claim exists; the engine atomically claims at most once.
        self._fault("after_confirmation")
        self._submit_engine(review.draft.command, review_id=review_id)
        return self.review_status(review_id)

    def _review_output(self, con, review_id, review, *, include_audit=True):
        result = {"review_id": review_id, "review_revision": review.revision, "state": review.state,
                "created_at": review.created_at, "updated_at": review.updated_at,
                "draft": draft_payload(review.draft), "snapshot": deepcopy(review.snapshot),
                "confirmed_at": review.confirmed_at, "execution_id": review.execution_id,
                "execution": self._status(con, review.execution_id) if review.execution_id else None}
        if include_audit:
            self._include_review_audits(con, [result], [review.draft.command.execution_id])
        return result

    @staticmethod
    def _include_review_audits(con, outputs, execution_ids):
        # Private details only. Group a single ordered Journal read instead
        # of scanning the complete history twice per review.
        audits = {key: {"audit": [], "execution_audit": []} for key in execution_ids}
        if not audits:
            return
        query = ("SELECT seq,execution_id,kind,occurred_at,payload,kind LIKE 'REVIEW_%' AS is_review "
                 "FROM journal WHERE execution_id ")
        where, args = ("=?", (execution_ids[0],)) if len(audits) == 1 else ("IS NOT NULL", ())
        for row in con.execute(query + where + " ORDER BY seq", args):
            if row["execution_id"] in audits:
                events = audits[row["execution_id"]]["audit" if row["is_review"] else "execution_audit"]
                events.append({"seq": row["seq"], "kind": row["kind"], "occurred_at": row["occurred_at"],
                               "payload": json.loads(row["payload"])})
        for result, key in zip(outputs, execution_ids):
            result.update(audits[key])

    def review_status(self, review_id):
        require(self._started, "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            review = self._review(self._reviews(con), review_id)
            return self._review_output(con, review_id, review)

    def _review_list(self, con, *, include_audit):
        reviews = self._reviews(con)
        result = [self._review_output(con, key, row, include_audit=False) for key, row in reviews.items()]
        if include_audit:
            self._include_review_audits(con, result, [row.draft.command.execution_id for row in reviews.values()])
        return result

    def list_reviews(self):
        require(self._started, "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            return self._review_list(con, include_audit=True)

    def _us_readback(self, *, include_audit):
        """Partial broker report, exact durable IDs, no ingestion or pump wake."""
        from .read_projection import InventoryPart
        started = self._now().isoformat()
        try:
            batch = self.session.query(partial=True)
        except Exception as exc:
            batch = QueryBatch((), frozenset(), 0, sources=(SourceRead("KGI.Session", "UNAVAILABLE",
                reason=exc.code if isinstance(exc, ExecutionRejected) else "SDK_READ_FAILED"),))
        source = "SubAccount.StockPositionReport"
        try:
            items, diagnostics, count = self._quote_owner.us_positions()
            holdings = SourceRead(source, "PARTIAL", count)
        except Exception as exc:
            items, diagnostics = None, []
            holdings = SourceRead(source, "UNAVAILABLE",
                reason=exc.code if isinstance(exc, ExecutionRejected) else "SDK_READ_FAILED")
        received = self._now().isoformat()
        part = InventoryPart("PARTIAL" if items is not None else "UNKNOWN", source, None, started, received,
            items, False, tuple(filter(None, (holdings.reason, "SOURCE_AS_OF_UNKNOWN", "SELLABLE_SHARES_UNKNOWN",
                "REPORT_COMPLETENESS_UNKNOWN"))), quantity_unit="BROKER_REPORTED_QTY",
            account_basis="SELECTED_SUBACCOUNT", row_count=holdings.row_count)
        unavailable = InventoryPart("UNKNOWN", None, None, None, None, None, False, ("US_CASH_REPORT_ONLY",),
                                    quantity_unit="UNKNOWN")
        orders = []
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            for ev in batch.us_order_totals:
                ids = con.execute("SELECT execution_id FROM orders WHERE account_id=? AND trade_date=? AND broker_id=?",
                    (ev["account_id"], ev["report_date"], ev["broker_order_id"])).fetchall()
                ids = [r[0] for r in ids if self._us_origin(con, r[0]) == ev["original_order_id"]]
                cmd = self._command(con, ids[0]) if len(ids) == 1 else None
                if cmd and (cmd.symbol, cmd.action, cmd.quantity, decimal(cmd.price), cmd.settlement_mode) != (
                        ev["symbol"], ev["action"], ev["quantity"], decimal(ev["price"]), ev["settlement_mode"]):
                    cmd = None
                orders.append({"broker_key": {"market": "US", "environment": self.environment,
                    "account_id": "SELECTED", "trade_date": cmd.trade_date if cmd else None,
                    "order_id": ev["broker_order_id"]}, "execution_id": cmd.execution_id if cmd else None,
                    "ownership": "MANAGED" if cmd else "UNATTRIBUTED", "space_id": cmd.space_id if cmd else None,
                    "account_basis": ev["account_basis"], "source_time_raw": ev["source_time_raw"],
                    "action_code": ev["action_code"], "sales_status_code": ev["sales_status_code"],
                    "broker_error_code": ev["broker_error_code"],
                    "symbol": ev["symbol"], "action": ev["action"], "condition": "CASH", "lot": "Shares",
                    "price": ev["price"], "quantity_shares": ev["quantity"], "known_filled_shares": ev["cumulative_filled"],
                    "broker_status": "REJECTED" if ev.get("rejected") else "EXPIRED" if ev.get("expired") else "CANCELLED" if ev["cancelled"] else "FILLED" if ev["quantity"] == ev["cumulative_filled"]
                    else "PARTIALLY_FILLED" if ev["cumulative_filled"] else "ACCEPTED", "original_order_id": ev["original_order_id"],
                    "execution_state": self._status(con, cmd.execution_id)["state"] if cmd else None,
                    "price_type": "LIMIT", "fill_history_complete": False, "quality": "PARTIAL", "facts": []})
            reviews = self._review_list(con, include_audit=include_audit)
        sources = [asdict(x) for x in (*batch.sources, holdings)]
        return {"contract": "omi.execution-desk.v1", "market": "US", "trade_date": self.trade_date,
            "session_generation": self.session.generation, "queried_at": started, "received_at": received,
            "quality": "PARTIAL" if any(s["status"] != "UNAVAILABLE" for s in sources) else "UNKNOWN",
            "holding_monitor": self.holding_monitor(details=True),
            "sources": sources, "reviews": reviews, "broker_orders": orders, "fills": [],
            "fill_history_complete": False, "inventory": {"cash": asdict(part), "margin": asdict(unavailable),
            "short_selling": asdict(unavailable)}, "unparsed_reports": [asdict(d) for d in batch.diagnostics
            if d.account_matches is not False] + diagnostics, "invalid_trade_count": batch.invalid_trade_count,
            "unallocated_order_events": []}

    @serialized
    def readback(self, *, include_audit=True):
        """Read the same session and Journal without ingest, reconcile or effects.

        GET consumers must never wake the strategy pump or mutate the journal.
        Missing SDK sources remain partial alongside the evidence that exists.
        """
        if self._market_scope == "US":
            require(self._started, "RUNTIME_NOT_STARTED")
            return self._us_readback(include_audit=include_audit)
        require(self.market == "TW", "US_READBACK_PRESENTATION_NOT_IMPLEMENTED")
        from .read_projection import project
        require(self._started, "RUNTIME_NOT_STARTED")
        started = self._now().isoformat()
        try:
            batch = self.session.query(partial=True)
        except Exception as exc:
            batch = QueryBatch((), frozenset(), 0, sources=(SourceRead("KGI.Session", "UNAVAILABLE",
                reason=exc.code if isinstance(exc, ExecutionRejected) else "SDK_READ_FAILED"),))
        inventory, inventory_error = None, None
        try:
            inventory = self.session.cash_inventory(self._now, partial=True)
        except Exception as exc:
            inventory_error = exc.code if isinstance(exc, ExecutionRejected) else "SDK_READ_FAILED"
        received = self._now().isoformat()
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            observations, diagnostics = [], []
            lineage = {}
            for index, row in enumerate(con.execute(
                    "SELECT seq,execution_id,payload FROM journal WHERE kind='KGI_NEW_ORDER_LINEAGE' ORDER BY seq")):
                try:
                    proof = json.loads(row["payload"])
                    key = proof["sdk_session_ref"], proof["trade_date"], proof["seqno"]
                    lineage.setdefault(key, set()).add((row["execution_id"], proof["request_id"]))
                except (ValueError, TypeError, KeyError):
                    diagnostics.append(ReportDiagnostic("Journal.KGI_NEW_ORDER_LINEAGE", index,
                        "INVALID_JOURNAL_LINEAGE", {"JournalSeq": str(row["seq"])}, None, None))
            lineage_diagnostics, diagnostics = diagnostics, []
            for index, row in enumerate(con.execute(
                    "SELECT seq,payload,occurred_at FROM journal WHERE kind='BROKER_OBSERVATION' ORDER BY seq")):
                try:
                    observation = observation_from(json.loads(row["payload"]))
                except (ValueError, TypeError, KeyError, AttributeError, ExecutionRejected):
                    # Keep malformed journal bytes and isolate their diagnostic
                    # so one row cannot hide the remaining evidence.
                    diagnostics.append(ReportDiagnostic("Journal.BROKER_OBSERVATION", index,
                        "INVALID_JOURNAL_OBSERVATION", {"JournalSeq": str(row["seq"])}, None, None))
                    continue
                observations.append((observation, row["occurred_at"], False))
            if diagnostics:
                batch = replace(batch, diagnostics=(*batch.diagnostics, *diagnostics),
                    sources=(*batch.sources, SourceRead("Journal.BROKER_OBSERVATION", "PARTIAL",
                        len(observations), "INVALID_JOURNAL_OBSERVATION", "LOCAL_HISTORICAL_OBSERVATIONS",
                        len(observations) + len(diagnostics), len(diagnostics))))
            if lineage_diagnostics:
                batch = replace(batch, diagnostics=(*batch.diagnostics, *lineage_diagnostics))
            managed = {}
            for row in con.execute("SELECT * FROM orders WHERE broker_id IS NOT NULL"):
                command = self._command(con, row["execution_id"])
                managed[BrokerKey(row["account_id"], row["trade_date"], row["broker_id"])] = {
                    "execution_id": row["execution_id"], "space_id": command.space_id,
                    "identity": (command.symbol, command.action, command.condition, command.lot),
                    "shares_per_unit": command.shares_per_unit, "state": state_from(json.loads(row["state"])).state.value}
            reviews = self._review_list(con, include_audit=include_audit)
        observations.extend((o, received, True) for o in (*batch.observations, *batch.snapshots))
        result = project(trade_date=self.trade_date, generation=self.session.generation,
            queried_at=started, received_at=received, batch=batch, observations=observations,
            managed=managed, reviews=reviews, inventory=inventory, inventory_error=inventory_error,
            order_lineage={key: next(iter(proofs))[0] for key, proofs in lineage.items() if len(proofs) == 1})
        transport_failed = any(s.reason == "SDK_TRANSPORT_FAILED" for s in batch.sources)
        if transport_failed and self._managed:
            self.session.disconnected.set()
        self._record_broker_read(result.quality, batch.sources, failure_kind="TRANSPORT" if transport_failed else None)
        return {**asdict(result), "market": self.market, "holding_monitor": self.holding_monitor(details=True)}

    @staticmethod
    def _strategy_records(con):
        return [(r["kind"], r["occurred_at"], json.loads(r["payload"])) for r in con.execute(
            "SELECT kind,occurred_at,payload FROM journal WHERE kind LIKE 'STRATEGY_%' ORDER BY seq")]

    def _strategies(self, con):
        return self._workflow(con)[2]

    @staticmethod
    def _strategy(strategies, strategy_id):
        from execution.validation import identifier
        identifier(strategy_id)
        require(strategy_id in strategies, "UNKNOWN_STRATEGY")
        return strategies[strategy_id]

    def _strategy_append(self, con, kind, strategy_id, revision, extra):
        now = self._now().isoformat()
        payload = {"strategy_version": STRATEGY_VERSION, "strategy_id": strategy_id,
                   "strategy_revision": revision, **extra}
        _, reviews, initial = self._workflow(con)
        strategies = replay_strategies([(kind, now, payload)], reviews, initial=initial)
        self._append(con, kind, strategies[strategy_id].entry.execution_id, payload, occurred_at=now)

    def create_strategy(self, review_id, rules: StrategyRules, source: SourceSnapshot, *, expected_digest):
        require(type(rules) is StrategyRules, "INVALID_STRATEGY_RULES")
        rules.validate()
        extra = {"review_id": review_id, "review_digest": expected_digest, "rules": asdict(rules),
                 "source_snapshot": source_payload(source), "consent_policy": CONSENT_POLICY}
        with self._transaction() as con:
            review = self._review(self._reviews(con), review_id)
            require(review.state == "EXECUTION", "EXECUTED_STRATEGY_REVIEW_REQUIRED")
            command = review.draft.command
            require(command.trade_date == self.trade_date, "COMMAND_SESSION_MISMATCH")
            sid = command.strategy_id
            existing = self._strategies(con).get(sid)
            if existing is None:
                self._strategy_append(con, "STRATEGY_CREATED", sid, command.revision, extra)
            else:
                created = next(p for kind, _, p in self._strategy_records(con)
                               if kind == "STRATEGY_CREATED" and p["strategy_id"] == sid)
                require(all(created.get(k) == v for k, v in extra.items()), "STRATEGY_IDEMPOTENCY_CONFLICT")
        self._watch_strategy_prices()
        self._wake_strategies()
        return self.strategy_status(sid)

    def _strategy_request(self, con, sid, kind, revision, extra):
        from execution.validation import identifier, integer
        identifier(extra["request_id"])
        integer(revision, positive=True)
        strategy = self._strategy(self._strategies(con), sid)
        prior = strategy.requests.get(extra["request_id"])
        if kind == "STRATEGY_PRICE_OBSERVED":
            filled = prior[1].get("filled_quantity") if prior else self._status(con, strategy.entry.execution_id)["filled_shares"]
            require(filled is not None, "ENTRY_FILL_QUANTITY_UNAVAILABLE")
            extra = {**extra, "filled_quantity": filled}
        require(strategy.entry.account_id == self.account_id and strategy.entry.trade_date <= self.trade_date,
                "COMMAND_SESSION_MISMATCH")
        payload = {"strategy_version": STRATEGY_VERSION, "strategy_id": sid,
                   "strategy_revision": revision, **extra}
        payload = json.loads(encoded(payload))
        prior = strategy.requests.get(extra["request_id"])
        if prior is not None:
            require(prior == (kind, payload), "STRATEGY_IDEMPOTENCY_CONFLICT")
            return False
        if kind == "STRATEGY_EXIT_REQUESTED" and extra["target_position"] > 0:
            # Reductions can only lower actual, unreserved exposure. Future fills
            # remain subject to this target and the remaining entry is cancelled.
            view = self._strategy_quantities(con, strategy)
            require(extra["target_position"] < view["effective_position"] and
                    extra["target_position"] <= view["effective_position"] - view["reserved_exit_quantity"],
                    "NEW_EXPOSURE_REQUIRES_PREVIEW_CONFIRM")
        self._strategy_append(con, kind, sid, revision, extra)
        updated = self._strategies(con)[sid]
        if updated.exit_reason == "STOP" and strategy.exit_reason != "STOP":
            self._stop_transactions.add(con)
            self._append(con, "PROTECTION_STOP_INTENT", strategy.entry.execution_id,
                {"strategy_id": sid, "tick_at": extra.get("source_snapshot", {}).get("observed_at"),
                 "received_at": extra.get("source_snapshot", {}).get("content", {}).get("received_at"),
                 "waiting_on": dict(self._busy) if self._busy else None})
        return True

    def revise_strategy(self, strategy_id, rules: StrategyRules, source: SourceSnapshot, *,
                        request_id, expected_revision):
        from execution.validation import integer
        integer(expected_revision, positive=True)
        require(type(rules) is StrategyRules, "INVALID_STRATEGY_RULES")
        rules.validate()
        with self._transaction() as con:
            self._strategy_request(con, strategy_id, "STRATEGY_REVISED", expected_revision + 1,
                                   {"request_id": request_id, "rules": asdict(rules),
                                    "source_snapshot": source_payload(source)})
        self._watch_strategy_prices()
        self._evaluate_latest_prices()
        self._wake_strategies()
        return self.strategy_status(strategy_id)

    def exit_strategy(self, strategy_id, source: SourceSnapshot, *, request_id, expected_revision,
                      target_position=0):
        require(self.strategy_effects, "STRATEGY_EFFECTS_DISABLED")
        from execution.validation import integer
        integer(target_position)
        with self._transaction() as con:
            appended = self._strategy_request(con, strategy_id, "STRATEGY_EXIT_REQUESTED", expected_revision,
                {"request_id": request_id, "target_position": target_position,
                 "reason": "REDUCE" if target_position else "MANUAL", "source_snapshot": source_payload(source)})
            if appended:
                self._fault("before_strategy_target_commit")
        self._fault("after_strategy_target_commit")
        self._watch_strategy_prices()
        self._evaluate_latest_prices()
        self._wake_strategies()
        return self.strategy_status(strategy_id)

    def observe_strategy_price(self, strategy_id, source: SourceSnapshot, *, request_id,
                               expected_revision, symbol, price):
        require(not self.native_prices, "NATIVE_PRICE_CALLBACK_REQUIRED")
        require(self.strategy_effects, "STRATEGY_EFFECTS_DISABLED")
        with self._transaction() as con:
            self._strategy_request(con, strategy_id, "STRATEGY_PRICE_OBSERVED", expected_revision,
                {"request_id": request_id, "symbol": symbol, "price": price,
                 "source_snapshot": source_payload(source)})
        self._wake_strategies()
        return self.strategy_status(strategy_id)

    def _strategy_quantities(self, con, strategy, *, positions=None):
        q = self._lineage_quantities(con, strategy)
        if self.market != "TW" or not self.session.cash_inventory_required:
            return q
        if positions is None:
            positions = self._allocations(con, self._trades(con))
        pos = positions.get(scope(strategy.entry), {})
        owner = "strategy/" + strategy.entry.strategy_id
        effective = pos.get("allocations", {}).get(owner)
        if owner in pos.get("passive_lineage", {}):
            effective = min(pos["passive_lineage"][owner], pos["unmanaged_quantity"])
        q.update(lineage_position=q["effective_position"], broker_reported_quantity=pos.get("broker_reported_quantity"),
                 allocation_status=pos.get("reconciliation_status", "UNKNOWN"), effective_position=effective,
                 position_basis="BROKER_SCOPED_ALLOCATION", protected_quantity=None,
                 available_exit_quantity=max(0, (effective or 0) - q["reserved_exit_quantity"] - (q["target_position"] or 0))
                 if q["target_position"] is not None else 0)
        q["inventory_pending_shares"] = pos.get("pending_inventory", {}).get(owner, 0)
        q["unattributed_exit_shares"] = pos.get("unattributed_exit_shares", {}).get(owner, 0)
        if q["unattributed_exit_shares"]:
            q["reconcile_required"] = True
        if q["state"] == "CLOSED" and not q["has_order_work"]:
            q.update(effective_position=0, available_exit_quantity=0)
        elif strategy.entry.action == exit_side(scope(strategy.entry)[1])[0] and not q["has_order_work"]:
            q.update(state="CLOSED", effective_position=0, closure_reason="EXIT_ORDER_TERMINAL")
        elif q["unattributed_exit_shares"] and not effective:
            q.update(state="RECONCILING", effective_position=None, available_exit_quantity=0,
                     reconcile_required=True, allocation_reason="LEGACY_POSITION_OWNERSHIP_UNVERIFIED")
        elif effective is None and pos.get("retired", {}).get(owner, 0) >= q["lineage_position"] > 0 and not q["has_order_work"]:
            q.update(state="CLOSED", effective_position=0, closure_reason="BROKER_POSITION_CLOSED")
        elif effective is None or (not effective and (pos.get("pending_inventory", {}).get(owner)
                or pos.get("allocation_upper", {}).get(owner))):
            q.update(state="RECONCILING", reconcile_required=True)
        elif not effective and q["entry_filled"] and not q["has_order_work"]:
            q.update(state="CLOSED", closure_reason="BROKER_POSITION_CLOSED" if pos["retired"].get(owner) else "EXIT_FILLED")
        return q

    def _lineage_quantities(self, con, strategy):
        return quantities(strategy, self._exit_order_status(con, strategy.entry.execution_id),
                          [self._exit_order_status(con, c.execution_id) for c in strategy.exits], self.trade_date)

    def inventory_snapshot(self, *, receipt=None):
        """A single published acquisition, plus separately scoped connection and trade observations."""
        require(self.market == "TW", "TW_INVENTORY_REQUIRED")
        session = self.session
        value = receipt if receipt is not None else session.inventory_receipt
        if value is None:
            value = {"contract_version": "omi.native.inventory.v1", "status": "unavailable",
                     "startup_id": session.startup_id, "startup_started_at": session.startup_started_at,
                     "session_generation": session.generation, "trade_date": session.trade_date,
                     "market": "tw", "snapshot_id": None, "snapshot_seq": 0, "account_ref": None,
                     "source": "Account.InventorySum(B)", "requested_ftype": "B", "source_as_of": None,
                     "acquisition_started_at": None, "inventory_sum_received_at": None, "received_at": None, "complete": False,
                     "fill_evidence": [], "fill_reason_codes": ["INVENTORY_NOT_QUERIED"],
                     "fill_issues": [], "lot_cross_check": None, "inventory_cross_check": [],
                     "positions": [], "price_demands": [], "evidence": {}, "reason_codes": ["INVENTORY_NOT_QUERIED"]}
        generation = value["session_generation"]
        subscribed_generation, subscribed_day, subscriptions = self._subscription_view
        prices = self._prices.copy()
        ticks = []
        for key, (trade, metadata) in self._tick_provenance.copy().items():
            if (prices.get(key) is trade and self._same_price_session(trade) and metadata["session_generation"] == generation
                    and metadata["trade_date"] == value["trade_date"] and key in session._price_symbols):
                ticks.append({**trade, **metadata})
        connected = session.connected
        current = bool(value["snapshot_id"] and connected and self._desired == "ONLINE"
                       and not self._lifecycle_stop.is_set() and session.date_matches()
                       and session.trade_date == value["trade_date"] and generation == session.generation)
        active = []
        if current and subscribed_generation == generation and subscribed_day == value["trade_date"]:
            for row in subscriptions:
                key = row["symbol"], row["odd_lot"]
                sub = self._tw_subscription_evidence(key, row=row)
                active.append({**row, "subscribed": sub["local_labels_present"], "failure": sub["failure"],
                               "verification": sub["state"],
                               "current_stream_trade_seen": bool(self._same_price_session(prices.get(key)))})
        return deepcopy({**value, "session_connected": connected, "session_current": current,
                         "quote_transport": session.tw_quote_event,
                         "subscriptions": active,
                         "ticks": ticks if current else []})

    @serialized
    def refresh_inventory(self):
        require(self.market == "TW", "TW_INVENTORY_REQUIRED")
        self._refresh_cash_inventory(cross_check=True)
        return self.inventory_snapshot()

    def _refresh_cash_inventory(self, *, credit_subtotal=True, cross_check=False):
        try:
            with self._journal.connection(readonly=True) as con:
                before = con.execute("SELECT coalesce(max(seq),0) FROM journal").fetchone()[0]
            inventory = self.session.cash_inventory(self._now, partial=True, cross_check=cross_check,
                                                    credit_subtotal=credit_subtotal)
            receipt = inventory.pop("credit_receipt")
            inventory["snapshot_id"] = receipt["snapshot_id"]
            inventory["receipt"] = receipt
            if inventory.get("report_error"):
                inventory["holdings"] = {}
            # Fills concurrent with the snapshot must never be treated as
            # already included merely because the read returned afterwards.
            self._cash_inventory = {**inventory, "journal_seq": before}
        except Exception as exc:
            # Do not retain a previously successful snapshot after query failure.
            self._cash_inventory = {"error": exc.code if isinstance(exc, ExecutionRejected)
                                    else "CASH_INVENTORY_UNAVAILABLE"}

        self._record_inventory()

    def cash_inventory_status(self):
        """Metadata only; status does not query the broker or expose holdings."""
        evidence = self._cash_inventory
        reason = "CASH_INVENTORY_NOT_QUERIED"
        if evidence:
            reason = evidence.get("error") or "SELLABLE_SEMANTICS_UNVERIFIED"
            if "queried_at" in evidence and (evidence["generation"] != self.session.generation or
                    not 0 <= (self._now() - datetime.fromisoformat(evidence["queried_at"])).total_seconds() <= 5):
                reason = "CASH_INVENTORY_STALE"
        return {"required": self.session.cash_inventory_required, "status": "UNVERIFIED",
                "status_scope": "EXECUTION_SELLABLE_AUTHORITY",
                "inventory_quality": (evidence or {}).get("categories", {}).get("cash", {}).get("quality", "UNKNOWN"),
                "inventory_queried_at": (evidence or {}).get("queried_at"),
                "inventory_reasons": (evidence or {}).get("categories", {}).get("cash", {}).get("reasons", []),
                "reason": reason, "sellable_quantity": None, "protection_qualified": False,
                "query_status": "AVAILABLE" if evidence and "holdings" in evidence else
                                "UNAVAILABLE" if evidence else "NOT_QUERIED",
                "received_at": evidence.get("received_at") if evidence else None,
                "source_as_of": None, "report_complete": False,
                "quarantined_rows": len(evidence.get("diagnostics", ())) if evidence else 0,
                "source": "Account.InventorySum(B)+Account.OrderReport"}

    def _cash_exit_view(self, con, symbol, *, exclude_execution_id=None, exclude_exit_plan_id=None, exclude_strategy_id=None, incremental=False, lot=None):
        view = self.cash_inventory_status()
        evidence = self._cash_inventory
        total, upper, reserved, open_sells = None, None, 0, None
        # Reuse all canonical sell claims across spaces/strategies and manual
        # commands. No separate allocation/position table, no inferred fills.
        reservations, known = {}, {}
        for row in con.execute("SELECT execution_id FROM orders"):
            if row[0] == exclude_execution_id:
                continue
            command = self._command(con, row[0])
            if (command.symbol, command.action, command.condition) != (symbol, "Sell", "CASH"):
                continue
            order = self._exit_order_status(con, row[0])
            if order["submit_stage"] == "NOT_SENT":
                continue
            key = BrokerKey(self.account_id, command.trade_date, order["broker_order_id"]).identity if order["broker_order_id"] else command.execution_id
            known[key] = command
            reservations[key] = max(0, occupied(command, order) - order["filled_shares"])
        plan_reserved = self._exit_plan_reservations(con, symbol, exclude_exit_plan_id)
        staged = sum(r.draft.command.quantity for r in self._reviews(con).values()
            if r.state in {"DRAFT", "PREVIEW", "CONFIRMED"}
            and r.draft.command.execution_id != exclude_execution_id
            and (r.draft.command.symbol, r.draft.command.action, r.draft.command.condition) == (symbol, "Sell", "CASH")
            and not con.execute("SELECT 1 FROM orders WHERE execution_id=?", (r.draft.command.execution_id,)).fetchone()) if self._exit_plans(con) else 0
        if plan_reserved:
            reservations["exit-plan-unclaimed"] = plan_reserved
        if staged:
            reservations["staged-manual"] = staged
        # Both intent planes reserve the same physical account inventory. An
        # enabled strategy also owns its unsent TP/STOP capacity; no second pool.
        strategy_reserved = 0
        for sid, strategy in self._strategies(con).items():
            if sid == exclude_strategy_id or not strategy.rules.enabled or strategy.entry.symbol != symbol:
                continue
            if strategy.entry.action != "Buy" or strategy.entry.condition != "CASH":
                continue
            q = self._strategy_quantities(con, strategy)
            strategy_reserved += max(0, (q["effective_position"] or 0) - q["reserved_exit_quantity"])
        trades = self._trades(con)
        pos = self._allocations(con, trades).get((symbol, "cash"), {}) if self.session.cash_inventory_required or trades else {}
        strategy_reserved += pos.get("disputed_quantity") or 0
        if trades:
            for pid, t in trades.items():
                allocated = pos.get("allocations", {}).get("plan/" + pid, 0)
                used = sum(pending(c, self._exit_order_status(con, c.execution_id))
                           for purpose, c in t.claims if purpose != "ENTRY")
                strategy_reserved += max(0, allocated - used)
        if strategy_reserved:
            reservations["strategy-unclaimed"] = strategy_reserved
        reserved = sum(reservations.values())
        if evidence and (view["reason"] == "SELLABLE_SEMANTICS_UNVERIFIED" or incremental and view["reason"] == "CASH_INVENTORY_STALE"):
            total = pos.get("broker_reported_quantity") if self.session.cash_inventory_required else evidence["holdings"].get(symbol)
            if any(d.account_matches is not False and (d.trade_date is None or d.trade_date >= self.trade_date)
                   and d.fields.get("StockID") in {None, "", symbol} for d in evidence["diagnostics"]):
                return {**view, "reason": "CASH_OPEN_SELL_AMBIGUOUS", "cash_total_upper_bound": total,
                        "reserved_quantity": reserved, "open_sell_upper_bound": None,
                        "remaining_cash_upper_bound": None, "executable_quantity": 0}
            latest = {}
            for report in evidence["orders"]:
                if report.symbol != symbol or (report.action, report.condition) != ("Sell", "CASH") or report.key.trade_date != self.trade_date:
                    continue
                old = latest.get(report.key.identity)
                if old is None or report.source_time > old.source_time:
                    latest[report.key.identity] = report
                elif report.source_time == old.source_time and (report.kind, report.remaining) != (old.kind, old.remaining):
                    return {**view, "reason": "CASH_OPEN_SELL_AMBIGUOUS", "cash_total_upper_bound": total,
                            "reserved_quantity": reserved, "open_sell_upper_bound": None,
                            "remaining_cash_upper_bound": None, "executable_quantity": 0}
            combined = dict(reservations)
            unknown_unit = False
            open_sells = 0
            for key, report in latest.items():
                if key in known and reservations.get(key) == 0:
                    continue  # Newer corroborated Journal terminal supersedes a stale inventory report.
                if report.kind == "CANCELLED":
                    continue
                unit = known[key].shares_per_unit if key in known else 1 if report.lot in {"Odd", "Odd_AfterMarket"} else None
                if unit is None:
                    unknown_unit = True
                    continue
                amount = report.remaining * unit
                open_sells += amount
                combined[key] = max(combined.get(key, 0), amount)
            upper = max(0, total - sum(combined.values())) if total is not None and not unknown_unit else None
            if unknown_unit:
                open_sells = None
        # A conservative ceiling, not a certification of immediately sellable
        # stock or guaranteed protection. Broker rejection/fills remain truth.
        lot_limit = None
        if lot is not None and self.session.cash_inventory_required:
            cash = (evidence or {}).get("categories", {}).get("cash", {})
            item = next((r for r in cash.get("items") or [] if r["symbol"] == symbol), {})
            prefix = "" if lot == "Common" else "odd_"
            limits = [item.get(prefix + f) for f in ("orderable_shares", "closeable_shares")]
            if cash.get("account_verified") and all(v is not None for v in limits):
                lot_limit = min(limits)
            upper = min(upper, lot_limit) if upper is not None and lot_limit is not None else None
        return {**view, "cash_total_upper_bound": total, "reserved_quantity": reserved,
                "lot": lot, "broker_lot_upper_bound": lot_limit,
                "open_sell_upper_bound": open_sells, "remaining_cash_upper_bound": upper,
                "executable_quantity": upper if upper is not None else 0}

    def _manual_capacity(self, command, block):
        if self.market == "US":
            self._refresh_us_capacity()
        else:
            self._refresh_cash_inventory(credit_subtotal=True)
        with self._journal.connection(readonly=True) as con:
            if self._exit_plan_for_order(con, command.execution_id):
                return True  # Held plan performs its own pre-send reservation check.
            trades = self._trades(con)
            pos = self._allocations(con, trades).get(scope(command))
            if not pos or pos["unmanaged_quantity"] is None:
                block.update(reason="POSITION_UNVERIFIED", requested_shares=command.quantity, lot=command.lot)
                return False
            reserved, free = self._physical_free(con, pos, exclude=command.execution_id)
            lot = "Odd" if command.lot.startswith("Odd") else command.lot
            limit = pos["limits"].get(lot)
            capacity = pos["unmanaged_quantity"]
            if self.market == "US" and command.strategy_id:
                legacy = self._strategies(con).get(command.strategy_id)
                if legacy and any(child == command for child in legacy.exits):
                    capacity = pos["allocations"].get("strategy/" + command.strategy_id, 0)
            if min(free or 0, capacity, limit or 0) >= command.quantity:
                return True
            # Freeze the actual pre-send constraint. A later read must not
            # explain an old refusal using a different inventory or allocation.
            if command.quantity > pos["broker_reported_quantity"]:
                reason = "REQUEST_EXCEEDS_POSITION"
            elif command.quantity > pos["unmanaged_quantity"]:
                reason = "POSITION_ALLOCATION_RESTRICTS_MANUAL_EXIT"
            elif free is None or command.quantity > free:
                reason = "PHYSICAL_CAPACITY_UNAVAILABLE"
            else:
                reason = "BROKER_LOT_CAPACITY_UNAVAILABLE"
            block.update(reason=reason, lot=command.lot, requested_shares=command.quantity,
                         broker_shares=pos["broker_reported_quantity"], unmanaged_shares=pos["unmanaged_quantity"],
                         managed_shares=pos["managed_quantity"], disputed_shares=pos["disputed_quantity"],
                         allocations={k: v for k, v in pos["allocations"].items() if v},
                         reserved_shares=reserved, physical_free_shares=free, lot_limit_shares=limit)
            return False

    def _check_cash_exit(self, command):
        # Called immediately before create_order, serialized by the SDK owner.
        # Never resize/replay an immutable claim when the ceiling has changed.
        self._refresh_cash_inventory()
        with self._transaction() as con:
            plan_id = self._exit_plan_for_order(con, command.execution_id)
            if plan_id is not None:
                plan = self._exit_plans(con)[plan_id]
                if (not self.exit_plan_effects or plan.state != "ARMED" or self._desired != "ONLINE"
                    or exit_admission(plan.plan, plan.market, self._now(), self.trade_date)[0] != "ARMED"):
                    return False
                if not any(p["legal"] and p["limit_price"] == command.price for p in plan.market["legs"]):
                    return False
            view = self._cash_exit_view(con, command.symbol, exclude_execution_id=command.execution_id,
                                        exclude_exit_plan_id=plan_id, exclude_strategy_id=command.strategy_id, lot=command.lot)
            allowed = view["executable_quantity"] >= command.quantity
            self._append(con, "CASH_EXIT_CAPACITY_CHECKED", command.execution_id,
                         {"trade_date": self.trade_date, "quantity": command.quantity,
                          "allowed": allowed, "capacity": view})
        return allowed

    def _not_sent(self, command, reason, *, capacity_block=None):
        """Only the adapter's pre-create_order outcome can release this claim."""
        with self._transaction() as con:
            row = self._row(con, command.execution_id)
            require(row["submit_stage"] == "CLAIMED" and row["broker_id"] is None,
                    "NOT_SENT_PROOF_CONFLICT")
            state = state_from(json.loads(row["state"]))
            require(state.cumulative_filled == 0, "NOT_SENT_PROOF_CONFLICT")
            self._save(con, command.execution_id, self._reduce(state, EventKind.REJECTED))
            strategy = self._strategies(con).get(command.strategy_id)
            self._append(con, "SUBMIT_NOT_SENT", command.execution_id,
                {"reason": reason, "sdk_attempted": False,
                 **({"capacity_block": capacity_block} if capacity_block else {}),
                 "resume_token": [strategy.revision, len(strategy.requests)] if strategy else None})
            con.execute("UPDATE orders SET submit_stage='NOT_SENT',reconcile_required=0 WHERE execution_id=?",
                        (command.execution_id,))

    def strategy_status(self, strategy_id):
        require(self._started, "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")  # one read snapshot across strategy, orders and fills
            strategy = self._strategy(self._strategies(con), strategy_id)
            position = self._strategy_quantities(con, strategy)
            return {"strategy_id": strategy_id, "strategy_revision": strategy.revision,
                    "space_id": strategy.entry.space_id, "owner_id": strategy.owner_id, "source": strategy.source,
                    "review_id": strategy.review_id, "review_digest": strategy.review_digest,
                    "entry_execution_id": strategy.entry.execution_id, "rules": asdict(strategy.rules),
                    "holding_monitor": holding_status(strategy, self._status(con, strategy.entry.execution_id), self._now().isoformat()),
                    "daily_management": deepcopy(management_view(strategy, position_facts(strategy,
                        self._status(con, strategy.entry.execution_id), [self._status(con, c.execution_id) for c in strategy.exits]))),
                    "effective_rules": asdict(effective_rules(strategy, self.trade_date)),
                    "source_snapshot": deepcopy(strategy.source_snapshot), "created_at": strategy.created_at,
                    "updated_at": strategy.updated_at, "exit_owner": strategy.exit_owner,
                    "exit_reason": strategy.exit_reason, "consent_policy": CONSENT_POLICY,
                    "exit_initiation": "OPERATOR" if strategy.exit_reason in {"MANUAL", "REDUCE"} else
                                       "AUTOMATIC_PRICE_TRIGGER" if strategy.exit_reason else "NONE",
                    "protection_mode": strategy.rules.protection_mode,
                    "broker_native_protection": "NOT_SUPPORTED", "strategy_error": self.strategy_error,
                    "strategy_effects": self.strategy_effects or strategy.rules.enabled,
                    "price_source_status": self.price_source_status(strategy.entry.symbol, strategy.entry.lot == "Odd"),
                    "price_input": "NATIVE_SESSION_CALLBACK" if self.native_prices else "EXPLICIT_SOURCE_OBSERVATIONS",
                    "session_date_matches": self.session.date_matches(),
                    "entry_trade_date": strategy.entry.trade_date, "exit_trade_date": self.trade_date,
                    "cash_inventory": self._cash_exit_view(con, strategy.entry.symbol),
                    "protection_policy": PROTECTION_POLICY if strategy.rules.enabled and self.market == "TW" else "LEGACY_TRIGGER_LIMIT",
                    "market_evidence": deepcopy(strategy.market),
                    "protection_failure": self._protection_failures.get(strategy_id),
                    "execution_timing": [{"at": r["occurred_at"], "kind": r["kind"], **json.loads(r["payload"])}
                        for r in con.execute("SELECT occurred_at,kind,payload FROM journal WHERE (execution_id=? OR execution_id IN (SELECT execution_id FROM intents WHERE json_extract(payload,'$.strategy_id')=?) OR (kind='PROTECTION_COORDINATION_STARTED' AND EXISTS (SELECT 1 FROM json_each(journal.payload,'$.strategy_ids') WHERE value=?))) AND (kind LIKE 'PROTECTION_%' OR kind='SDK_OPERATION_TIMING') ORDER BY seq",
                            (strategy.entry.execution_id, strategy_id, strategy_id))],
                    **position,
                    "coordinator_active": bool((self.strategy_effects or strategy.rules.enabled) and self._strategy_has_work(position)),
                    "entry": self._status(con, strategy.entry.execution_id),
                    "exits": [self._status(con, c.execution_id) for c in strategy.exits],
                    "audit": [{"kind": k, "occurred_at": t, "payload": p}
                              for k, t, p in self._strategy_records(con) if p["strategy_id"] == strategy_id]}

    def strategy_management(self, strategy_id, request_id=None):
        require(self._started and self.market == "TW", "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            strategy = self._strategy(self._strategies(con), strategy_id)
            require(strategy.entry.account_id == self.account_id, "COMMAND_SESSION_MISMATCH")
            if request_id is not None:
                identifier(request_id)
                previous = strategy.requests.get(request_id)
                known = previous is not None and previous[0] == "STRATEGY_MANAGEMENT_OBSERVED"
                return {"request_id": request_id, "strategy_id": strategy_id,
                    "state": "APPLIED" if known else "UNKNOWN", "plan": deepcopy(previous[1]["plan"]) if known else None}
            entry = self._status(con, strategy.entry.execution_id)
            exits = [self._status(con, c.execution_id) for c in strategy.exits]
            value = management_view(strategy, position_facts(strategy, entry, exits))
            require(value is not None, "ORDER_HAS_NO_RESEARCH_MANAGEMENT")
            return {**self._strategy_quantities(con, strategy), **deepcopy(value)}

    @serialized
    def manage_strategy_daily(self, strategy_id, plan):
        """Journal a Backend daily plan only. No query, submit/cancel or wake.

        The existing Native tick path applies the consented protection from the
        next market-owned session. Transport recovery reads this exact receipt.
        """
        require(self.market == "TW" and type(plan) is dict, "INVALID_MANAGEMENT_PLAN")
        with self._mutex, self._transaction() as con:
            strategy = self._strategy(self._strategies(con), strategy_id)
            require(strategy.entry.account_id == self.account_id, "COMMAND_SESSION_MISMATCH")
            prior = strategy.requests.get(plan.get("request_id"))
            if prior is None:
                require(strategy.rules.enabled, "ORDER_PROTECTION_DISABLED")
                entry = self._status(con, strategy.entry.execution_id)
                exits = [self._status(con, c.execution_id) for c in strategy.exits]
                facts = position_facts(strategy, entry, exits)
                require(facts["entry_filled"] and facts["position_digest"] == plan.get("position_digest"), "MANAGEMENT_POSITION_CHANGED")
                previous_stop = (strategy.management_state or {}).get("stop_price", strategy.rules.stop_loss)
                baseline = (max if strategy.rules.direction == 1 else min)(decimal(previous_stop), decimal(strategy.rules.stop_loss))
                if decimal(plan.get("stop_price")) != baseline:
                    target_at = facts["first_target_filled_at"]
                    require(target_at is not None and facts["entry_price"] is not None
                        and stamp(target_at).astimezone(timezone(timedelta(hours=8))).date().isoformat() <= plan["bar"]["trade_date"],
                        "FIRST_TARGET_FILL_REQUIRED")
            self._strategy_request(con, strategy_id, "STRATEGY_MANAGEMENT_OBSERVED", plan["expected_revision"],
                {"request_id": plan["request_id"], "plan": plan})
            self._price_strategies = tuple(self._coordinatable_strategies(con))
        return self.strategy_management(strategy_id, plan["request_id"])

    def _wake_strategies(self, *, query=False):
        owner = self._parent or self
        with owner._mutex:
            if query:
                owner._strategy_query_markets.add(self.market)
            owner._strategy_idle.clear()
            owner._strategy_wake.set()

    @property
    def _quote_owner(self):
        return self.session.owner if isinstance(self.session, UsSessionView) else self.session

    @property
    def _quote_window(self):
        return self._quote_owner.us_quote_window if self.market == "US" else self.session.tw_quote_window

    def _refresh_us_monitor(self):
        """Regional heartbeat and exit-capacity refresh. Status reads the published receipt."""
        generation, day = self.session.generation, self.trade_date
        snapshot = self._us_order_snapshot
        error = None
        try:
            items, diagnostics, _ = self._quote_owner.us_positions()
        except Exception as exc:
            items, diagnostics = [], []
            error = exc.code if isinstance(exc, ExecutionRejected) else "US_POSITION_REPORT_UNAVAILABLE"
        try:
            typed = self._quote_owner.us_position_cross_check()
        except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
            typed = {}
        if (self.session.generation, self.trade_date) != (generation, day) or not self.session.connected:
            return
        receipt = us_monitor_receipt(account_id=self.account_id, generation=generation, day=day,
            received_at=self._now().isoformat(), items=items, diagnostics=diagnostics,
            previous=self._us_inventory, error=error)
        receipt["typed_quantities"] = typed
        # Freeze local holds with the two broker reads. Do not replay the
        # entire order history on each price callback or combine later batches.
        if self._journal:
            with self._journal.connection(readonly=True) as con:
                commands = self._exit_commands_by_scope(con)
                held = {}
                for item in items:
                    symbol = item["symbol"]
                    reserved, verified = self._reservations(con, (symbol, "cash"), commands=commands)
                    held[symbol] = bool(reserved or not verified)
                receipt["sell_pending"] = held
        if snapshot is self._us_order_snapshot and not diagnostics:
            receipt["order_balances"] = {
                item["symbol"]: us_order_balance(snapshot, self.account_id, generation, day, item["symbol"])
                for item in items
            }
        self._us_inventory = receipt
        if self._journal:
            positions = self._record_inventory()
            # Qty may exclude every share reserved by working sells. Reuse the
            # committed, scoped reconciliation without changing raw or sellable Qty.
            held = {symbol: pos["quantity_basis"] for (symbol, kind), pos in (positions or {}).items()
                    if kind == "cash" and pos.get("broker_raw_quantity") == 0
                    and pos.get("included_sell_quantity") and pos.get("broker_reported_quantity")
                    and pos.get("snapshot_id") == receipt["snapshot_id"]}
            if held and self._us_inventory is receipt:
                demands = [item for item in receipt["price_demands"] if item["symbol"] not in held]
                demands.extend({"symbol": symbol, "position_type": "cash", "odd_lot": False,
                                "reason": "actual_held", "snapshot_id": receipt["snapshot_id"],
                                "source": held[symbol]}
                               for symbol in sorted(held))
                self._us_inventory = dict(receipt, price_demands=demands)

    def _monitor_inventory(self):
        inv = self.session.inventory_receipt if self.market == "TW" else self._us_inventory
        if (inv and inv["session_generation"] == self.session.generation
                and inv["trade_date"] == self.trade_date and self.session.connected and self.session.date_matches()):
            return inv
        return None

    def _watch_strategy_prices(self):
        if not self.native_prices or self._protection_pending.is_set():
            return
        with self._mutex, self._journal.connection(readonly=True) as con:
            trades = self._trades(con)
            positions = self._allocations(con, trades) if trades or self.session.cash_inventory_required else {}
            active = [(s, self._strategy_quantities(con, s, positions=positions)) for s in self._strategies(con).values()]
            active = [(s, q) for s, q in active if self._strategy_has_work(q)
                      and s.entry.account_id == self.account_id and s.entry.trade_date <= self.trade_date]
            active.sort(key=lambda item: (not item[1]["effective_position"], item[0].entry.symbol))
            self._price_strategies = tuple(s for s, q in active)
            reasons = {}
            entry_quotes = []
            awaiting_bid = set()
            for pid, t in trades.items():
                pos = positions.get(t.key, {})
                if self._trade_history_only(con, pid, t, pos):
                    continue
                exposed = any(pos.get(f, {}).get("plan/" + pid)
                              for f in ("allocations", "pending_inventory", "allocation_upper"))
                if self.market == "US" and exposed and t.stopped and t.protection:
                    outstanding = sum(pending(c, self._exit_order_status(con, c.execution_id))
                                      for purpose, c in t.claims if purpose == "STOP")
                    if pos.get("allocations", {}).get("plan/" + pid, 0) > outstanding:
                        awaiting_bid.add(t.key[0])
                if self._stop_rule(t):
                    key = self._stop_quote_key(t.key[0])
                    if exposed:
                        reasons.setdefault(key, []).extend(("strategy_position", "protection"))
                    elif t.entry_active(self._plan_day()) or any(
                        purpose == "ENTRY" and self._entry_can_still_fill(con, c)
                        for purpose, c in t.claims
                    ):
                        entry_quotes.append(key)
                elif exposed:
                    reasons.setdefault((t.key[0], t.spec["lot"] == "Odd"), []).append("strategy_position")
            new_interest = awaiting_bid - self._us_stop_bid_interest
            self._us_stop_bid_interest = frozenset(awaiting_bid)
            if any(self._current_us_bid(symbol, self._now()) for symbol in new_interest):
                self._wake_strategies()
            inventory = self._monitor_inventory()
            demands = inventory["price_demands"] if inventory else ()
            for item in demands:
                if item["reason"] in ("actual_held", "reported_buy"):
                    reasons.setdefault((item["symbol"], item["odd_lot"]), []).append(item["reason"])
            for strategy, quantities_now in active:
                key = strategy.entry.symbol, strategy.entry.lot == "Odd"
                reasons.setdefault(key, []).append("strategy_position" if quantities_now["effective_position"] else "strategy")
                if strategy.rules.enabled:
                    reasons[key].append("protection")
            for key in entry_quotes:
                reasons.setdefault(key, []).append("protection")
            for row in con.execute("SELECT execution_id FROM orders"):
                order = self._status(con, row[0])
                if order["state"] not in {s.value for s in TERMINAL}:
                    c = self._command(con, row[0])
                    if self.market == "TW" and c.trade_date < self.trade_date and not self._entry_can_still_fill(con, c):
                        continue
                    reasons.setdefault((c.symbol, c.lot == "Odd"), []).append("open_order")
            for item in demands:
                if item["reason"] == "last_observed":
                    reasons.setdefault((item["symbol"], item["odd_lot"]), []).append("last_observed")
            symbols = list(reasons)
        try:
            previous_failures = self._subscription_failures
            if self.market == "TW":
                self._subscription_failures = self.session.sync_prices(symbols) if symbols or self.session._price_symbols else []
                registered = self.session._price_symbols
            else:
                self._subscription_failures, registered = self._quote_owner.sync_us_prices(symbols)
            failures = {(item["symbol"], item["odd_lot"]): item["reason"] for item in self._subscription_failures}
            self._subscription_view = self.session.generation, self.trade_date, tuple(
                {"symbol": key[0], "odd_lot": key[1], "priority": index, "failure": failures.get(key),
                 "reasons": list(dict.fromkeys(reasons[key])), "subscribed": key in registered,
                 "snapshot_id": inventory["snapshot_id"] if inventory else None}
                for index, key in enumerate(symbols, 1))
            if self._subscription_failures:
                self._price_error = self._subscription_failures[0]["reason"]
            elif any(item["reason"] == self._price_error for item in previous_failures):
                self._price_error = None
        except Exception as exc:
            self._subscription_view = (None, None, ())
            self._price_error = exc.code if isinstance(exc, ExecutionRejected) else "NATIVE_PRICE_SOURCE_UNAVAILABLE"
        if self.us_runtime is not None:
            self.us_runtime._watch_strategy_prices()

    def _same_price_session(self, tick):
        if not tick:
            return False
        prior, meta = self._tick_provenance.get((tick["symbol"], tick["odd_lot"]), (None, {}))
        quote_epoch, _, eligible = self._quote_window
        return (self._prices.get((tick["symbol"], tick["odd_lot"])) is tick
                and prior is tick and meta.get("same_session_progress") and self.session.connected
                and eligible and meta.get("quote_epoch", 0) == quote_epoch and self.session.date_matches()
                and meta.get("session_generation") == self.session.generation and meta.get("trade_date") == self.trade_date)

    def _stop_stream_ready(self, tick, now):
        if not (self.native_prices and tick and tick.get("trade_progress") and self._same_price_session(tick)):
            return False
        observed = stamp(tick["observed_at"])
        if self.market == "US":
            bounds = regular_window(observed.astimezone(US_MARKET_TIMEZONE).date())
            return bool(bounds and bounds[0] <= observed <= now < bounds[1])
        return self._tw_common_session(observed, now)

    def _tw_common_session(self, observed, received):
        # Common prints only. The earlier order acceptance window and the
        # after-hours odd-lot window are not Common trade sessions.
        local = observed.astimezone(timezone(timedelta(hours=8)))
        return (local.date().isoformat() == self.trade_date and local.weekday() < 5
                and local.replace(hour=9, minute=0, second=0, microsecond=0) <= min(observed, received)
                and max(observed, received) <= local.replace(hour=13, minute=30, second=0, microsecond=0))

    def _fresh_native_trade(self, tick, now):
        return bool(tick and tick.get("trade_progress") and self._same_price_session(tick)
                    and decimal(tick.get("delay_time", 0)) <= 5
                    and 0 <= (now - stamp(tick["observed_at"])).total_seconds() <= 5)

    def _tw_subscription_evidence(self, key, *, row=None):
        generation, day, rows = self._subscription_view
        if row is None and (generation, day) == (self.session.generation, self.trade_date):
            row = next((x for x in rows if (x["symbol"], x["odd_lot"]) == key), None)
        failure = self.session.tw_subscription_replay(key) or (row or {}).get("failure")
        present = bool(row and row["subscribed"] and not failure)
        state = ("PENDING" if failure == "NATIVE_SUBSCRIPTION_REPLAY_PENDING" else
                 "FAILED" if failure else "LOCAL_LABELS_PRESENT" if present else "UNVERIFIED")
        return {"state": state, "local_labels_present": present, "failure": failure}

    def _tw_stop_price_evidence(self, symbol, lot, now):
        key = self._stop_quote_key(symbol)
        with self.session.tw_quote_lock:
            live = self._prices.get(key)
            historical, metadata = self._last_tw_progress.get(key, (None, {}))
            epoch, _, eligible = self.session.tw_quote_window
            trade = None
            if historical:
                trade = {k: historical[k] for k in ("price", "observed_at", "received_at", "total_volume")}
                trade.update(age_seconds=(now - stamp(historical["observed_at"])).total_seconds(),
                             receipt_age_seconds=historical["age_seconds"], delay_time=metadata["delay_time"],
                             quote_epoch=metadata["quote_epoch"], session_generation=metadata["session_generation"])
            return {"symbol": symbol, "lot": lot, "quote_lot": "Common", "execution_lot": lot,
                    "as_of": now.isoformat(),
                    "quote_epoch": epoch, "quote_state": self.session.tw_quote_event["state"],
                    "quote_epoch_eligible": eligible,
                    "subscription": self._tw_subscription_evidence(key),
                    "current_stream_trade_seen": bool(self.native_prices and live and live.get("trade_progress")
                                                      and self._same_price_session(live)),
                    "stop_signal_qualified": self._stop_stream_ready(live, now),
                    "last_qualified_trade": trade,
                    "qualified_within_5s": bool(self.native_prices and self._fresh_native_trade(live, now))}

    def holding_monitor(self, *, details=False):
        """Per-demand observation, independent of any strategy or execution authority."""
        inventory = self._monitor_inventory()
        generation, day, rows = self._subscription_view
        scope = inventory and (generation, day) == (self.session.generation, self.trade_date)
        # A new report can replace the prior snapshot while a label remains
        # registered in the same session. Only report keys in current demand.
        indexed = {(r["symbol"], r["odd_lot"]): r for r in rows if scope}
        now = self._now()
        demands = {}
        for item in (inventory or {}).get("price_demands", ()):
            key = item["symbol"], item["odd_lot"]
            row = indexed.get(key)
            if self.market == "TW" and row:
                failure = self._tw_subscription_evidence(key, row=row)["failure"]
            elif self.market == "US" and row:
                failure = self._quote_owner.us_subscription_replay() or row.get("failure")
            else:
                failure = (row or {}).get("failure")
            registered = bool(row and row["subscribed"] and not failure)
            tick = self._prices.get(key)
            fresh = registered and self._fresh_native_trade(tick, now)
            view = demands.setdefault(key, {"symbol": key[0], "odd_lot": key[1], "reasons": [],
                "subscribed": registered, "failure": failure, "qualified": fresh,
                "observed_at": tick["observed_at"] if fresh else None,
                "price": tick["price"] if fresh else None})
            if item["reason"] not in view["reasons"]:
                view["reasons"].append(item["reason"])
        held = [v for v in demands.values() if "actual_held" in v["reasons"]]
        return {"market": self.market, "inventory_status": (inventory or {}).get("status", "unavailable"),
                "inventory_received_at": (inventory or {}).get("received_at"),
                "inventory_complete": bool(inventory and inventory.get("complete")),
                "inventory_error": (inventory or {}).get("error"),
                "observed_held_quote_count": len(held), "monitored_quote_count": len(demands),
                "registered_held_quote_count": sum(v["subscribed"] for v in held),
                "qualified_held_quote_count": sum(v["qualified"] for v in held),
                "reported_buy_quote_count": sum("reported_buy" in v["reasons"] for v in demands.values()),
                "last_observed_quote_count": sum("last_observed" in v["reasons"] for v in demands.values()),
                "as_of": now.isoformat(), **({"quotes": list(demands.values())} if details else {})}

    def price_source_status(self, symbol=None, odd_lot=None):
        if not self.native_prices:
            return {"status": "EXPLICIT_SOURCE_OBSERVATIONS", "native_qualified": False}
        selected = self._prices.get((symbol, odd_lot)) if symbol else None
        values = ([selected] if selected else []) if symbol else list(self._prices.values())
        now = self._now()
        fresh = [p for p in values if self._fresh_native_trade(p, now)]
        latest = max(fresh, key=lambda p: p["received_at"], default=None)
        waiting = "WAITING_TRADE_PROGRESS" if values and not any(p.get("trade_progress") for p in values) else "STALE" if values else "WAITING_NATIVE_TRADE"
        return {"status": "FRESH" if fresh else self._price_error or waiting,
                "quote_transport": self.session.tw_quote_event if self.market == "TW" else self._quote_owner.us_quote_event,
                **({"holding_monitor": self.holding_monitor()} if not symbol else {}),
                "native_qualified": bool(fresh), "protection_effects_enabled": self.strategy_effects or any(s.rules.enabled for s in self._price_strategies if symbol is None or s.entry.symbol == symbol),
                "source": "KGI.USQuote.set_cb_all" if self.market == "US" else "KGI.Quote.set_cb_all", "max_age_seconds": 5,
                "rejections": dict(self._price_rejections), "last_rejected_time": self._last_rejected_time,
                "qualified_trade": {k: latest.get(k) for k in ("symbol", "source_symbol", "odd_lot", "source_time_raw",
                    "observed_at", "received_at", "total_volume", "time_basis", "source_precision", "age_seconds", "delay_time")} if latest else None,
                "subscription_failures": list(self._subscription_failures)}

    def _evaluate_latest_prices(self):
        if not self.native_prices:
            return
        with self._mutex, self._transaction() as con:
            if self._trade_stop_levels:
                for key in self._trade_stop_levels:
                    tick = self._tick_provenance.get(key, (None,))[0]
                    if not tick or not self._possible_trade_stop(key, tick):
                        continue
                    with self._quote_owner.tw_quote_lock:
                        # Re-evaluating a cached price (e.g. after enabling
                        # protection) is distinct from receiving a new print.
                        now = self._now()
                        accepted = self._fresh_native_trade(tick, now) and self._stop_stream_ready(tick, now)
                        generation = self.session.generation
                    if accepted:
                        self._trade_tick(con, key, tick, generation=generation)
            active = self._coordinatable_strategies(con)
            for strategy in active:
                sid = strategy.entry.strategy_id
                evidence = self._prices.get((strategy.entry.symbol, strategy.entry.lot == "Odd"))
                if not self._fresh_native_trade(evidence, self._now()):
                    continue
                filled = self._status(con, strategy.entry.execution_id)["filled_shares"]
                if not filled:
                    continue
                reason, target = managed_trigger(strategy, evidence["price"], filled, evidence["observed_at"])
                if reason is None or strategy.exit_reason == "STOP" or (reason != "STOP" and strategy.target_position is not None and target >= strategy.target_position):
                    continue
                identity = "native-price-" + digest([self.session.generation, sid, strategy.revision, evidence["observed_at"], evidence["price"], filled])
                self._strategy_request(con, sid, "STRATEGY_PRICE_OBSERVED", strategy.revision,
                    {"request_id": identity, "symbol": strategy.entry.symbol, "price": evidence["price"],
                     "source_snapshot": source_payload(SourceSnapshot("KGI_NATIVE_TICK", evidence["observed_at"], evidence))})
            current = self._strategies(con)
            self._price_strategies = tuple(current[s.entry.strategy_id] for s in active)

    def _release_due_ticks(self):
        with self._mutex:
            while self._deferred_ticks and self._deferred_ticks[0][0] <= self._now():
                _, raw, generation, received, window = self._deferred_ticks.popleft()
                if window == self._quote_window:
                    self._native_price(raw, generation, original_receipt=received)

    def _observe_us_bid(self, raw, observed, received, generation, window):
        # Depth can price a previously latched STOP. It cannot latch one.
        symbol = get(raw, "symbol")
        try:
            valid = (get(raw, "simtrade") in (None, 0, "0", False, "False")
                     and get(raw, "suspend") in (None, 0, "0", False)
                     and decimal(get(raw, "delay_time")) >= 0
                     and decimal(get(raw, "best_bid_volume")) > 0)
            price = decimal(get(raw, "best_bid_price")) if valid else None
        except (ValueError, ArithmeticError):
            price = None
        with self._mutex, self._quote_owner.tw_quote_lock:
            if not self.session.connected or generation != self.session.generation or window != self._quote_window:
                return
            previous = self._us_bids.get(symbol)
            if previous and previous[:2] == (generation, window) and observed < previous[2]:
                return
            bid = ({"price": str(price), "observed_at": observed.isoformat(),
                    "received_at": received.isoformat(), "delay_time": str(get(raw, "delay_time"))}
                   if price and price > 0 else None)
            # A duplicate cannot renew an expired pricing observation.
            identity = (bid and bid["price"], str(get(raw, "best_bid_volume")), str(get(raw, "total_volume")))
            if previous and previous[:3] == (generation, window, observed) and previous[4] == identity:
                return
            self._us_bids[symbol] = (generation, window, observed, bid, identity)
            if price and price > 0 and symbol in self._us_stop_bid_interest:
                self._wake_strategies()

    def _current_us_bid(self, symbol, now):
        item = self._us_bids.get(symbol)
        if (item and item[3] and self.session.connected and self.session.date_matches() and self._quote_window[2]
                and item[:2] == (self.session.generation, self._quote_window)
                and current_bid(item[3], now)):
            return item[3].copy()
        return None

    def _native_price(self, raw, generation, *, original_receipt=None):
        received_at = self._now()
        quote_window = self._quote_window
        if not quote_window[2]:
            return
        if original_receipt is None and self._deferred_ticks:
            self._release_due_ticks()
        if generation != self.session.generation:
            return
        try:
            require(self.session.connected and self.session.date_matches(), "SESSION_DATE_EXPIRED")
            if self.market == "TW":
                fixed_plan = ((get(raw, "symbol"), False) in self._trade_stop_levels
                              and get(raw, "odd_lot") in (False, 0, "0"))
                flags = price_session_flags(raw, received_at, fixed_plan=fixed_plan)
                observed = stamp(flags["observed_at"])
                if fixed_plan:
                    require(get(raw, "trading_session") in (None, "", "REGULAR"), "TW_SESSION_UNQUALIFIED")
                    require(self._tw_common_session(observed, original_receipt or received_at),
                            "TW_COMMON_SESSION_REQUIRED")
                barrier = quote_window[1]
                if barrier is not None and ((original_receipt or received_at) <= barrier or observed <= barrier):
                    require(not fixed_plan, "PRICE_BEFORE_QUOTE_EPOCH")
                    return
                with self._mutex, self.session.tw_quote_lock:
                    if generation != self.session.generation or quote_window != self.session.tw_quote_window:
                        return
                    require(observed.astimezone(timezone(timedelta(hours=8))).date().isoformat() == self.trade_date,
                            "PRICE_SESSION_DATE_MISMATCH")
                    previous_flags = self._price_session_flags.get(flags["symbol"])
                    if (previous_flags is None or previous_flags.get("quote_epoch") != quote_window[0]
                            or flags["observed_at"] >= previous_flags["observed_at"]):
                        self._price_session_flags[flags["symbol"]] = {
                            **flags, "generation": generation, "quote_epoch": quote_window[0]}
            quote_time = None
            if self.market == "US":
                symbol = get(raw, "symbol")
                fixed_plan = (symbol, False) in self._trade_stop_levels or symbol in self._us_stop_bid_interest
                quote_time = us_quote_time(raw, received_at, original_receipt or received_at, fixed_plan=fixed_plan)
                observed = quote_time[0]
                if fixed_plan:
                    require(observed.astimezone(US_MARKET_TIMEZONE).date().isoformat() == self.trade_date,
                            "PRICE_SESSION_DATE_MISMATCH")
                barrier = quote_window[1]
                if barrier is not None and ((original_receipt or received_at) <= barrier or observed <= barrier):
                    require(not fixed_plan, "PRICE_BEFORE_QUOTE_EPOCH")
                    return
                self._observe_us_bid(raw, observed, original_receipt or received_at, generation, quote_window)
            evidence = price_observation(raw, received_at, market=self.market, quote_time=quote_time,
                                         fixed_plan=fixed_plan)
            if original_receipt is not None:
                evidence.update(received_at=original_receipt.isoformat(), qualified_at=received_at.isoformat(),
                                age_seconds=(original_receipt - stamp(evidence["observed_at"])).total_seconds(),
                                time_qualification="RECHECKED_AT_SOURCE_SECOND")
            with self._mutex:
                with self._quote_owner.tw_quote_lock:
                    if not self.session.connected or generation != self.session.generation or quote_window != self._quote_window:
                        return
                    key = (evidence["symbol"], evidence["odd_lot"])
                    previous = self._prices.get(key)
                    if self.market == "TW":
                        observed_day = stamp(evidence["observed_at"]).astimezone(timezone(timedelta(hours=8))).date().isoformat()
                        require(observed_day == self.trade_date, "PRICE_SESSION_DATE_MISMATCH")
                    prior, lineage = self._tick_provenance.get(key, (None, {}))
                    if ((lineage.get("session_generation"), lineage.get("trade_date")) != (generation, self.trade_date)
                            or self.market == "US" and lineage.get("quote_epoch") != quote_window[0]):
                        previous = None
                    # subscribe_all includes depth updates. Cumulative trade volume
                    # must advance before a retained close can be called a new trade.
                    if previous and (evidence["total_volume"] <= previous["total_volume"]
                                     or stamp(previous["observed_at"]) > observed):
                        if fixed_plan:
                            code = ("PRICE_NO_TRADE_PROGRESS" if evidence["total_volume"] <= previous["total_volume"]
                                    else "PRICE_OUT_OF_ORDER")
                            self._price_rejections[code] = self._price_rejections.get(code, 0) + 1
                        return
                    evidence["trade_progress"] = previous is not None
                    self._prices[key] = evidence
                    self._price_error = None
                    if self.market == "US":
                        self._tick_provenance[key] = (evidence, {
                            "market": "us", "trade_date": self.trade_date, "session_generation": generation,
                            "quote_epoch": quote_window[0], "same_session_progress": previous is not None and prior is previous,
                            "tick_id": digest([self._quote_owner.startup_id, generation, quote_window[0], key,
                                               evidence["observed_at"], evidence["total_volume"]]),
                            "volume": str(get(raw, "volume")), "delay_time": str(get(raw, "delay_time"))})
                        plan_breach = self._possible_trade_stop(key, evidence) and self._same_price_session(evidence)
                    if self.market == "TW":
                        observed = datetime.fromisoformat(evidence["observed_at"])
                        trade_date = observed.astimezone(timezone(timedelta(hours=8))).date().isoformat()
                        prior, lineage = self._tick_provenance.get(key, (None, {}))
                        self._tick_provenance[key] = (evidence, {
                            "market": "tw", "trade_date": trade_date, "startup_id": self.session.startup_id,
                            "same_session_progress": previous is not None and prior is previous
                                and generation == lineage.get("session_generation") and trade_date == lineage.get("trade_date"),
                            "session_generation": generation, "simtrade": False, "suspended": False,
                            "quote_epoch": quote_window[0],
                            "volume": str(get(raw, "volume")), "delay_time": str(get(raw, "delay_time")),
                            "tick_id": digest([self.session.startup_id, generation, key, evidence["observed_at"],
                                               evidence["total_volume"]])})
                        if self._tick_provenance[key][1]["same_session_progress"]:
                            self._last_tw_progress[key] = self._tick_provenance[key]
                        plan_breach = (self.native_prices and self._possible_trade_stop(key, evidence)
                                       and self._same_price_session(evidence))
                if previous is None:
                    return
                if plan_breach:
                    with self._transaction() as con:
                        # This is an accepted callback, not a cache replay. DB
                        # latency cannot erase the already observed breach.
                        self._trade_tick(con, key, evidence, generation=generation)
                # An extended admission is exclusive to the fixed STOP above.
                if fixed_plan and not self._fresh_native_trade(evidence, received_at):
                    return
                candidates = [s for s in self._price_strategies
                    if (s.entry.symbol, s.entry.lot == "Odd") == key and s.entry.trade_date <= self.trade_date
                    and (self.strategy_effects or s.rules.enabled)
                    and (s.rules.research_management is not None or price_trigger(s.rules, evidence["price"]) is not None)]
                if not candidates:
                    return
                changed = False
                with self._transaction() as con:
                    strategies = self._strategies(con)
                    for candidate in candidates:
                        sid = candidate.entry.strategy_id
                        strategy = strategies[sid]
                        if not self._strategy_has_work(self._strategy_quantities(con, strategy)):
                            continue
                        if not (self.strategy_effects or strategy.rules.enabled):
                            continue
                        filled = self._status(con, strategy.entry.execution_id)["filled_shares"]
                        reason, target = managed_trigger(strategy, evidence["price"], filled or 0, evidence["observed_at"])
                        if reason is None or not filled or strategy.exit_reason == "STOP" or (reason != "STOP" and strategy.target_position is not None and target >= strategy.target_position):
                            continue
                        identity = "native-price-" + digest([generation, sid, strategy.revision,
                            evidence["observed_at"], evidence["price"]])
                        source = SourceSnapshot("KGI_NATIVE_TICK", evidence["observed_at"], evidence)
                        changed |= self._strategy_request(con, sid, "STRATEGY_PRICE_OBSERVED", strategy.revision,
                            {"request_id": identity, "symbol": key[0], "price": evidence["price"],
                             "source_snapshot": source_payload(source)})
                    if changed:
                        latest = self._strategies(con)
                        projection = tuple(latest[s.entry.strategy_id] for s in self._price_strategies)
                if changed:
                    self._price_strategies = projection
            if changed:
                self._wake_strategies()
        except Exception as exc:
            self._price_error = exc.code if isinstance(exc, ExecutionRejected) else str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else "NATIVE_PRICE_MAPPING_ERROR"
            self._price_rejections[self._price_error] = self._price_rejections.get(self._price_error, 0) + 1
            if self._price_error == "PRICE_STALE_OR_FUTURE":
                diagnostic = rejected_price_time(raw, received_at, self.market, generation)
                self._last_rejected_time = diagnostic
                source = diagnostic["source_time_raw"]
                # A seconds-only clock cannot prove rounding direction. Never
                # qualify early. Recheck the adjacent second on the existing pump.
                if (original_receipt is None and len(source) == 14 and source.isdigit()
                        and -1 < diagnostic["age_seconds"] < 0 and self.session.connected):
                    due = received_at - timedelta(seconds=diagnostic["age_seconds"])
                    fields = ("symbol", "datetime", "delay_time", "simtrade", "suspend", "volume", "total_volume", "odd_lot", "close", "trading_session", "best_bid_price", "best_bid_volume")
                    with self._mutex:
                        self._deferred_ticks.append((due, {k: get(raw, k) for k in fields}, generation, received_at, quote_window))
                        self._strategy_wake.set()

    def _strategy_loop(self):
        """Runtime-owned effect pump. SDK callbacks only journal and wake it.

        In particular, never wait for the SDK lock from a broker callback that
        may itself be awaited by create_order/cancel_order on another thread.
        """
        while not self._strategy_stop.is_set():
            awakened = self._strategy_wake.is_set() or self._strategy_wake.wait(self._next_protection_wake())
            if self._strategy_stop.is_set():
                return
            with self._mutex:
                self._strategy_wake.clear()
                query_markets, self._strategy_query_markets = self._strategy_query_markets, set()
                if not awakened and self._protection_waiting:
                    query_markets.add(self.market)
            try:
                self._release_due_ticks()
                # Durable STOP intent wins the next SDK lane before readback,
                # heartbeat or foreground research. A running SDK call cannot be interrupted.
                while self._protection_pending.is_set():
                    epoch = self._stop_epoch
                    self._priority_worker_at = time.perf_counter()
                    try:
                        with self.operation("_coordinate_strategies"):
                            self._coordinate_strategies(priority_stop=True)
                    finally:
                        self._priority_worker_at = None
                    with self._mutex:
                        if epoch == self._stop_epoch:
                            self._protection_pending.clear()
                    with self._foreground_condition:
                        self._foreground_condition.notify_all()
                if "TW" in query_markets:
                    # Inspect the exact Trade objects retained by the existing
                    # session owner, even for manual orders without protection.
                    # No SDK query, second worker or economic-field matching.
                    with self.operation("_resolve_pending_returns", blocking=False, background=True):
                        self._resolve_pending_returns()
                with self._journal.connection(readonly=True) as con:
                    trade_active = bool(self._working_trades(con))
                    active = (trade_active or bool(self._coordinatable_strategies(con))
                              or self.exit_plan_effects and any(p.state == "CLOSED" for p in self._exit_plans(con).values()))
                if "US" in query_markets and self._market_scope == "US":
                    with self.operation("US.query", blocking=False, background=True):
                        self.query(wake_coordinator=False)
                        if trade_active:
                            self._refresh_us_monitor()
                    query_markets.discard("US")
                if "US" in query_markets and self.us_runtime is not None:
                    with self.operation("US.query", blocking=False, background=True):
                        self.us_runtime.query(wake_coordinator=False)
                    query_markets.discard("US")
                if active and "TW" in query_markets:
                    with self.operation("query", blocking=False, background=True):
                        self.query(urgent=self._protection_waiting and not trade_active, wake_coordinator=False)
                query_markets.discard("TW")
                if active:
                    self._coordinate_strategies()
                else:
                    self._protection_waiting = False
                if self.us_runtime is not None:
                    self.us_runtime._coordinate_strategies()
                if self.native_prices:
                    with self.operation("_watch_strategy_prices", blocking=False, background=True):
                        self._watch_strategy_prices()
                self.strategy_error = None
            except Exception as exc:
                if isinstance(exc, ExecutionRejected) and exc.code == "EXECUTOR_BUSY":
                    with self._mutex:
                        self._strategy_query_markets.update(query_markets)
                        self._strategy_wake.set()
                    with self._foreground_condition:
                        self._foreground_condition.wait_for(lambda: self._strategy_stop.is_set()
                            or self._protection_pending.is_set()
                            or (not self._foreground_waiters and self._busy is None))
                    continue
                self.strategy_error = exc.code if isinstance(exc, ExecutionRejected) else type(exc).__name__
                self._protection_pending.clear()
                with self._foreground_condition:
                    self._foreground_condition.notify_all()
                with self._transaction() as con:
                    self._append(con, "COORDINATION_FAILED", None, {"error_type": self.strategy_error})
            with self._mutex:
                if not self._strategy_wake.is_set():
                    self._strategy_idle.set()

    def _next_protection_wake(self):
        # Event driven in-session. Session opening timers avoid a scheduler-sized
        # delay after Backend has delivered the day's legal evidence.
        delays = [1.0] if self._protection_waiting else []
        with self._mutex:
            if self._deferred_ticks:
                delays.append(max(0, (self._deferred_ticks[0][0] - self._now()).total_seconds()))
        with self._journal.connection(readonly=True) as con:
            for t in self._working_trades(con).values():
                if self.market == "US" and t.authorized and self.session.connected:
                    now = self._now()
                    window = regular_window(now.astimezone(US_MARKET_TIMEZONE).date())
                    if window:
                        delays.extend((at - now).total_seconds() for at in
                                      (preorder_open(window[0].date()), window[0]) if now < at)
                if t.authorized and t.market:
                    delays.extend(delay for start, _ in t.market["windows"].values()
                                  if (delay := (stamp(start) - self._now()).total_seconds()) > 0)
            for s in self._coordinatable_strategies(con):
                if not s.rules.enabled or not s.market:
                    continue
                for start, _ in s.market["windows"].values():
                    delay = (stamp(start) - self._now()).total_seconds()
                    if delay > 0:
                        delays.append(delay)
        return min(delays) if delays else None

    def protection_catalog(self):
        with self._journal.connection(readonly=True) as con:
            trades = self._trades(con)
            positions = self._allocations(con, trades)
            return {"contract": "omi.protection-catalog.v1", "strategies": [
                {"strategy_id": sid, "symbol": s.entry.symbol,
                 "targets": [str(t["limit_price"]) for t in s.rules.targets] or ([s.rules.take_profit] if s.rules.take_profit else []),
                 "revision": s.revision, "position": q}
                for sid, s in self._strategies(con).items() if s.rules.enabled
                and self._strategy_has_work(q := self._strategy_quantities(con, s, positions=positions))] + [
                {"strategy_id": pid, "trade_plan": True, "symbol": t.key[0], "venue": t.spec["venue"],
                 "targets": [v for v in [t.spec["entry_limit"], *(x["limit_price"] for x in t.spec["targets"])] if v],
                 "revision": t.revision} for pid, t in trades.items() if t.authorized
                 and not self._trade_history_only(con, pid, t, positions.get(t.key, {}))]}

    def protection_market(self, strategy_id, evidence):
        changed = False
        with self._transaction() as con:
            strategy = self._strategy(self._strategies(con), strategy_id)
            validate_protection_market(evidence, strategy.entry.symbol)
            require(evidence["trade_date"] == self.trade_date and stamp(evidence["evaluated_at"]) <= self._now(),
                "PROTECTION_MARKET_DATE_MISMATCH")
            if strategy.market != evidence:
                require(strategy.market is None or stamp(strategy.market["evaluated_at"]) <= stamp(evidence["evaluated_at"]),
                    "PROTECTION_MARKET_REVERSED")
                # An evaluation timestamp alone neither extends valid_until
                # nor changes any pinned source, eligibility or order term.
                changed = self._strategy_has_work(self._strategy_quantities(con, strategy)) and (
                    strategy.market is None or any(strategy.market[k] != value
                    for k, value in evidence.items() if k != "evaluated_at"))
                if changed:
                    self._strategy_append(con, "STRATEGY_MARKET_OBSERVED", strategy_id, strategy.revision, {"market": evidence})
        if changed:
            self._wake_strategies()
        return self.strategy_status(strategy_id)

    def _protection_pre_send(self, command, purpose):
        if (command.condition in ("CASH", "SHORT_SELLING") and self.session.cash_inventory_required
                and self.cash_inventory_status()["reason"] == "CASH_INVENTORY_STALE"):
            self._refresh_cash_inventory(credit_subtotal=True)
        with self._transaction() as con:
            strategy = self._strategies(con)[command.strategy_id]
            if purpose.startswith("TAKE_PROFIT") and (strategy.exit_reason == "STOP" or not strategy.rules.enabled):
                return False
            expected_command = command_for(strategy, exit_command(strategy, command.quantity, self.trade_date),
                command.quantity, purpose, self._protection_market_now(strategy), self._now())
            # Revalidate legal terms immediately before the effect. Identity was
            # already claimed, so compare only the legal economic terms here.
            if expected_command is None or any(getattr(expected_command, f) != getattr(command, f)
                    for f in ("price", "price_type", "lot", "quantity", "shares_per_unit")):
                return False
            if (command.action, command.condition) in (("Sell", "CASH"), ("Buy", "SHORT_SELLING")) and (self.session.cash_inventory_required
                    or any(p.state == "ARMED" for p in self._exit_plans(con).values())):
                capacity = self._protection_capacity(con, strategy, exclude_execution_id=command.execution_id, lot=command.lot)
                if capacity < command.quantity:
                    return False
            self._append(con, "PROTECTION_SEND_STARTED", command.execution_id,
                {"strategy_id": command.strategy_id, "purpose": purpose, "quantity": command.quantity})
        return True

    def _protection_market_now(self, strategy):
        return self._market_with_flags(strategy.market, strategy.entry.symbol)

    def _market_with_flags(self, market, symbol):
        if self.market == "US":
            return market
        flags = self._price_session_flags.get(symbol)
        current = False
        if self.market == "TW" and flags:
            epoch, _, eligible = self.session.tw_quote_window
            current = bool(eligible and flags.get("quote_epoch") == epoch
                           and self.session.connected and flags.get("generation") == self.session.generation
                           and stamp(flags["observed_at"]).astimezone(timezone(timedelta(hours=8))).date().isoformat()
                           == self.trade_date)
        if market and current:
            market = {**market, "source": {**market["source"], "native_session_flags": flags},
                "market_order_allowed": market["market_order_allowed"] and not flags["simtrade"],
                "reasons": [*market["reasons"], *(["INSTRUMENT_SUSPENDED"] if flags["suspend"] else [])]}
        elif market and self.native_prices:
            market = {**market, "market_order_allowed": False,
                "source": {**market["source"], "native_session_flags": "UNAVAILABLE_USE_LIMIT"}}
        return market

    def _protection_capacity(self, con, strategy, *, exclude_execution_id=None, lot=None):
        """Use same-session account ceiling plus later Journal facts, no SDK IO.

        A snapshot is not sellable certification. Proven later sells reduce the
        ceiling, never increase it. Pending sells stay occupied independently.
        """
        evidence = self._cash_inventory or {}
        if evidence.get("generation") != self.session.generation or "holdings" not in evidence:
            return 0
        if stamp(evidence["queried_at"]).astimezone(timezone(timedelta(hours=8))).date().isoformat() != self.trade_date:
            return 0
        if self.session.cash_inventory_required:
            pos = self._allocations(con, self._trades(con)).get(scope(strategy.entry))
            if not pos:
                return 0
            free = self._physical_free(con, pos, exclude=exclude_execution_id)[1] or 0
            own = pos["allocations"].get("strategy/" + strategy.entry.strategy_id, 0)
            reserved = sum(pending(c, self._exit_order_status(con, c.execution_id))
                           for c in strategy.exits if c.execution_id != exclude_execution_id)
            if lot:
                free = min(free, pos["limits"].get("Odd" if lot.startswith("Odd") else lot) or 0)
            return min(free, max(0, own - reserved))
        # This is a ceiling with incremental fills, not a five-second expiry of
        # the cancellation proof. Query failures remove the cached evidence.
        view = self._cash_exit_view(con, strategy.entry.symbol, exclude_execution_id=exclude_execution_id,
            exclude_strategy_id=strategy.entry.strategy_id, incremental=lot is None, lot=lot)
        sold = self._cash_sold_since(con, strategy.entry.symbol, evidence.get("journal_seq", 0))
        return max(0, view["executable_quantity"] - sold) if sold is not None else 0

    def _cash_sold_since(self, con, symbol, sequence, *, kind="cash"):
        sold = 0
        for row in con.execute("SELECT DISTINCT execution_id FROM journal WHERE kind='ORDER_REDUCED' AND seq>?",
                (sequence,)):
            c = self._command(con, row["execution_id"])
            if (c.symbol, c.action, c.condition) != (symbol, *exit_side(kind)):
                continue
            # Cumulative deltas per order, excluding fills already in snapshot.
            prior = con.execute("SELECT payload FROM journal WHERE kind='ORDER_REDUCED' AND execution_id=? AND seq<=?",
                (c.execution_id, sequence)).fetchall()
            baseline = max((e["cumulative_filled"] for p in prior for e in json.loads(p[0])["events"]), default=0)
            filled = self._status(con, c.execution_id)["filled_shares"]
            if filled is None:
                return None
            sold += max(0, filled - baseline)
        return sold

    def _dispatch_protection_available(self, sid, *, priority_stop=False):
        """Claim one currently available part at a time, then dispatch outside DB."""
        sent = 0
        while True:
            if not priority_stop:
                self._yield_strategy_lane()
            with self._transaction() as con:
                strategy = self._strategies(con)[sid]
                view = self._strategy_quantities(con, strategy)
                if not strategy.rules.enabled or not view["entry_filled"]:
                    return sent
                if self._protection_pending.is_set() and strategy.exit_reason != "STOP":
                    return sent  # Another position's STOP wins before another TP effect.
                free = (view["effective_position"] or 0) - view["reserved_exit_quantity"]
                purpose = strategy.exit_reason
                quantity = view["available_exit_quantity"] if purpose else 0
                if purpose is None or purpose.startswith("TAKE_PROFIT"):
                    targets = strategy.rules.targets or ([{"fraction": "1", "limit_price": strategy.rules.take_profit}]
                        if strategy.rules.take_profit else [])
                    cumulative, allocated = decimal(0), 0
                    for index, target in enumerate(targets):
                        cumulative += decimal(target["fraction"])
                        total = int(decimal(view["entry_filled"]) * cumulative)
                        if strategy.entry.condition != "CASH":
                            total = total // 1000 * 1000
                        leg_quantity, allocated = total - allocated, total
                        label = f"TAKE_PROFIT:{index}" if strategy.rules.targets else "TAKE_PROFIT"
                        used = sum(occupied(c, self._exit_order_status(con, c.execution_id)) for c in strategy.exits
                            if strategy.exit_reasons.get(c.execution_id) == label)
                        if not (strategy.market or {}).get("targets", {}).get(str(target["limit_price"]), False):
                            continue
                        if leg_quantity > used and free > 0:
                            purpose, quantity = label, min(free, leg_quantity - used)
                            break
                    else:
                        return sent
                if not quantity:
                    return sent
                if (strategy.entry.action, strategy.entry.condition) in (("Buy", "CASH"), ("Sell", "SHORT_SELLING")) and (self.session.cash_inventory_required
                        or any(p.state == "ARMED" for p in self._exit_plans(con).values())):
                    quantity = min(quantity, self._protection_capacity(con, strategy))
                    if not quantity:
                        return sent
                market = self._protection_market_now(strategy)
                command = command_for(strategy, exit_command(strategy, quantity, self.trade_date),
                    quantity, purpose, market, self._now())
                if command is None:
                    return sent
                if (command.action == "Sell" and command.condition == "CASH" and self.session.cash_inventory_required
                        and self.cash_inventory_status()["reason"] != "CASH_INVENTORY_STALE"
                        and self._protection_capacity(con, strategy, lot=command.lot) < command.quantity):
                    return sent
                # Prevent a tight loop on unchanged NOT_SENT/definite rejection.
                # A new session, market proof or connection generation can retry
                # a proven non-effect; UNKNOWN always retains its own reservation.
                resume = [self.trade_date, self.session.generation, strategy.exit_reason,
                    [command.price_type, command.price, command.lot, command.quantity],
                    (self._cash_inventory or {}).get("queried_at"),
                    market["source"].get("lineage", {}).get("content_hash")]
                for old in reversed(strategy.exits):
                    if strategy.exit_reasons.get(old.execution_id) != purpose:
                        continue
                    order = self._exit_order_status(con, old.execution_id)
                    if order["rejection_proven"] and old.trade_date == self.trade_date and old.revision == strategy.revision:
                        return sent
                    proof = con.execute("SELECT payload FROM journal WHERE kind='PROTECTION_ATTEMPT' AND execution_id=?", (old.execution_id,)).fetchone()
                    if order["submit_stage"] == "NOT_SENT" and proof and json.loads(proof[0])["resume"] == resume:
                        return sent
                    break
                require(self._claim_command(con, command, {"strategy_id": sid}), "STRATEGY_EXIT_ALREADY_CLAIMED")
                self._strategy_append(con, "STRATEGY_EXIT_CLAIMED", sid, strategy.revision,
                    {"command": command_payload(command), "exit_owner": strategy.exit_owner,
                     "target_position": strategy.target_position, "policy": PROTECTION_POLICY,
                     "purpose": purpose, "market": market})
                self._append(con, "PROTECTION_ATTEMPT", command.execution_id,
                    {"purpose": purpose, "resume": resume})
                self._fault("before_strategy_exit_claim_commit")
            self._dispatch_claimed(command, readback=False,
                before_send=lambda: self._protection_pre_send(command, purpose))
            sent += 1

    @staticmethod
    def _strategy_has_work(q):
        return q["state"] != "CLOSED" and (q["effective_position"] or q["has_order_work"] or q.get("inventory_pending_shares")
                                           or q.get("position_basis") != "BROKER_SCOPED_ALLOCATION")

    def _coordinatable_strategies(self, con):
        candidates = [s for s in self._strategies(con).values() if (self.strategy_effects or s.rules.enabled)
                      and s.entry.account_id == self.account_id and s.entry.trade_date <= self.trade_date]
        positions = (self._allocations(con, self._trades(con)) if candidates and self.market == "TW"
                     and self.session.cash_inventory_required else None)
        return [s for s in candidates
                if self._strategy_has_work(self._strategy_quantities(con, s, positions=positions))]

    def _coordinate_strategies(self, *, priority_stop=False):
        if self._desired != "ONLINE" or not self.session.connected or not self.session.date_matches():
            return
        if priority_stop:
            with self._mutex:
                plan_stops = self._pending_plan_stops.copy()
                strategy_stop = self._pending_strategy_stop
            if plan_stops:
                started = time.perf_counter()
                ready = self._priority_worker_at or started
                with self._transaction() as con:
                    self._append(con, "PROTECTION_COORDINATION_STARTED", None,
                        {"strategy_ids": [], "plan_ids": list(plan_stops), "operation": dict(self._busy or {}),
                         "stop_commit": self._last_stop_commit,
                         "operation_admission_seconds": started - ready,
                         "worker_wait_seconds": {pid: max(0, ready - commit) for pid, commit in plan_stops.items()}})
                for pid in plan_stops:
                    if self.market == "US":
                        with self._journal.connection(readonly=True) as con:
                            trade = self._trades(con)[pid]
                        self._prepare_trade_market(pid, trade)
                    self._coordinate_trade(pid, priority_stop=True)
                    with self._mutex:
                        if self._pending_plan_stops.get(pid) == plan_stops[pid]:
                            del self._pending_plan_stops[pid]
                if not strategy_stop:
                    return
        with self._journal.connection(readonly=True) as con:
            active = self._coordinatable_strategies(con)
        strategies = [s for s in active if self.market == "TW" and s.rules.enabled
                      and (not priority_stop or s.exit_reason == "STOP")]
        strategies.sort(key=lambda s: s.exit_reason != "STOP")
        if priority_stop:
            with self._transaction() as con:
                self._append(con, "PROTECTION_COORDINATION_STARTED", None,
                    {"strategy_ids": [s.entry.strategy_id for s in strategies],
                     "operation": dict(self._busy or {}), "stop_commit": self._last_stop_commit})
        waiting = False
        for strategy in strategies:
            if priority_stop:
                waiting |= self._try_protection_strategy(strategy, priority_stop=True)
            else:
                with self.operation("_coordinate_strategies", blocking=False, background=True):
                    waiting |= self._try_protection_strategy(strategy)
        self._coordinate_trades(priority_stop)
        if self.market == "TW":
            if self.exit_plan_effects and not priority_stop:
                with self._journal.connection(readonly=True) as con:
                    obsolete = [command_from(c["command"]) for p in self._exit_plans(con).values()
                                if p.state == "CLOSED" for c in p.claims]
                for c in obsolete:
                    self._cancel_owned_residual(c)
        if self.market in ("TW", "US"):
            with self._journal.connection(readonly=True) as con:
                waiting |= any(o["trade_date"] == self.trade_date and o["cancel_stage"] in ("ACK_ONLY", "CLAIMED")
                               and not o["terminal_proven"] and not (self.market == "US" and o.get("rod_expired"))
                               for t in self._trades(con).values()
                               for o in self._trade_orders(con, t))
        self._protection_waiting = waiting
        legacy = [s for s in active if (self.market != "TW" or not s.rules.enabled)
                  and (not priority_stop or s.exit_reason == "STOP")]
        if priority_stop and legacy:
            self._coordinate_legacy_strategies(priority_stop=True)
        elif legacy:
            with self.operation("_coordinate_strategies", blocking=False, background=True):
                self._coordinate_legacy_strategies()

    def _yield_strategy_lane(self):
        owner = self._parent or self
        with owner._foreground_condition:
            require(not owner._foreground_waiters and not owner._protection_pending.is_set(), "EXECUTOR_BUSY")

    def _try_protection_strategy(self, strategy, *, priority_stop=False):
        sid = strategy.entry.strategy_id
        try:
            waiting = self._coordinate_protection_strategy(strategy, priority_stop=priority_stop)
            self._protection_failures.pop(sid, None)
            return waiting
        except Exception as exc:
            code = exc.code if isinstance(exc, ExecutionRejected) else type(exc).__name__
            if code == "EXECUTOR_BUSY":
                raise
            self._protection_failures[sid] = code
            with self._transaction() as con:
                self._append(con, "PROTECTION_COORDINATION_FAILED", strategy.entry.execution_id,
                    {"strategy_id": sid, "reason": code})
            return strategy.exit_reason == "STOP"

    def _cancel_owned_residual(self, command):
        order = self.status(command.execution_id)
        if (command.trade_date == self.trade_date and order["broker_order_id"]
                and order["state"] not in {s.value for s in TERMINAL} and order["cancel_stage"] in (None, "NOT_SENT")):
            self.cancel(command.execution_id, self._key(self.account_id, command.trade_date, order["broker_order_id"]))

    def _coordinate_protection_strategy(self, strategy, *, priority_stop=False):
        sid = strategy.entry.strategy_id
        # Reconcile excess live protection on external reductions, even without a tick.
        if self.session.cash_inventory_required:
            with self._journal.connection(readonly=True) as con:
                q = self._strategy_quantities(con, strategy)
                excess = q["effective_position"] is not None and q["reserved_exit_quantity"] > q["effective_position"]
                closed = q.get("closure_reason") == "BROKER_POSITION_CLOSED"
                obsolete = ([strategy.entry] if closed else []) + (list(strategy.exits) if excess else [])
            for c in obsolete:
                self._cancel_owned_residual(c)
        # Available inventory is independent from every still occupied TP.
        if strategy.exit_reason != "STOP" or not any(
                strategy.exit_reasons.get(c.execution_id, "").startswith("TAKE_PROFIT") for c in strategy.exits):
            self._dispatch_protection_available(sid, priority_stop=priority_stop)
        if strategy.exit_reason != "STOP":
            return False
        with self._journal.connection(readonly=True) as con:
            current = self._strategies(con)[sid]
            targets = [current.entry, *(c for c in current.exits
                if current.exit_reasons.get(c.execution_id, "").startswith("TAKE_PROFIT"))]
        for target in targets:
            order = self.status(target.execution_id)
            if target.trade_date != self.trade_date or not order["broker_order_id"] or order["state"] in {s.value for s in TERMINAL}:
                continue
            if order["cancel_stage"] in {None, "NOT_SENT"}:
                if not priority_stop:
                    self._yield_strategy_lane()
                started = time.monotonic()
                self.cancel(target.execution_id, self._key(self.account_id, target.trade_date, order["broker_order_id"]))
                with self._transaction() as con:
                    self._append(con, "PROTECTION_CANCEL_RETURNED", target.execution_id,
                        {"strategy_id": sid, "elapsed_seconds": time.monotonic() - started})
                # ACK cannot release stock. Reconcile each independently
                # and send released stock before the next cancel.
                self.query(urgent=True)
                self._dispatch_protection_available(sid, priority_stop=priority_stop)
        self._dispatch_protection_available(sid, priority_stop=priority_stop)
        with self._journal.connection(readonly=True) as con:
            current = self._strategies(con)[sid]
            position = self._strategy_quantities(con, current)
            if position["state"] == "CLOSED":
                return False
            # Re-evaluate available protection and current-day work on wake.
            return bool(position["available_exit_quantity"] or current.entry.trade_date == self.trade_date
                        or any(c.trade_date == self.trade_date for c in current.exits))

    def _coordinate_legacy_strategies(self, *, priority_stop=False):
        if self._desired != "ONLINE" or (self.market == "TW" and not self.strategy_effects):
            return
        commands, cancels = [], []
        if self.session.cash_inventory_required:
            with self._journal.connection(readonly=True) as con:
                needed = any((self.market != "TW" or not s.rules.enabled) and s.target_position is not None and
                    (not priority_stop or s.exit_reason == "STOP") and
                    self._strategy_quantities(con, s)["available_exit_quantity"] > 0
                    for s in self._coordinatable_strategies(con))
            if needed:
                self._refresh_cash_inventory()
        with self._transaction() as con:
            for sid, strategy in self._strategies(con).items():
                if self.market == "TW" and strategy.rules.enabled:
                    continue
                if priority_stop and strategy.exit_reason != "STOP":
                    continue
                if not (self.strategy_effects or strategy.rules.enabled):
                    continue
                if strategy.target_position is None or strategy.entry.trade_date > self.trade_date:
                    continue
                if strategy.exits:
                    stopped = con.execute("SELECT payload FROM journal WHERE kind='SUBMIT_NOT_SENT' AND execution_id=?",
                                          (strategy.exits[-1].execution_id,)).fetchone()
                    if stopped and json.loads(stopped[0])["resume_token"] == [strategy.revision, len(strategy.requests)]:
                        continue  # New operator revision/request required; never replay the failed intent.
                entry = self._status(con, strategy.entry.execution_id)
                if strategy.entry.trade_date == self.trade_date and entry["broker_order_id"] and entry["cancel_stage"] is None and entry["state"] not in {s.value for s in TERMINAL}:
                    cancels.append((strategy.entry.execution_id,
                        self._key(self.account_id, strategy.entry.trade_date, entry["broker_order_id"])))
                quantity = self._strategy_quantities(con, strategy)["available_exit_quantity"]
                if self.session.cash_inventory_required and not strategy.rules.enabled and strategy.entry.action == "Buy" and strategy.entry.condition == "CASH":
                    quantity = min(quantity, self._cash_exit_view(con, strategy.entry.symbol)["executable_quantity"])
                    quantity -= quantity % strategy.entry.shares_per_unit
                if quantity:
                    command = exit_command(strategy, quantity, self.trade_date)
                    require(self._claim_command(con, command, {"strategy_id": sid}), "STRATEGY_EXIT_ALREADY_CLAIMED")
                    self._strategy_append(con, "STRATEGY_EXIT_CLAIMED", sid, strategy.revision,
                        {"command": command_payload(command), "exit_owner": strategy.exit_owner,
                         "target_position": strategy.target_position})
                    self._fault("before_strategy_exit_claim_commit")
                    commands.append(command)
        # All quantities are reserved before any SDK effect; one pump dispatches
        # only its own new claims. Startup never retries abandoned claims.
        for execution_id, key in cancels:
            self.cancel(execution_id, key)
        for command in commands:
            with self._journal.connection(readonly=True) as con:
                per_order = self._strategy(self._strategies(con), command.strategy_id).rules.enabled
            self._dispatch_claimed(command, cash_guard=not per_order and self.session.cash_inventory_required and command.action == "Sell" and command.condition == "CASH")
        if cancels and not commands:
            self.query()

    def _verify_strategies(self, con, strategies):
        exit_claims = {}
        for sid, strategy in strategies.items():
            self._lineage_quantities(con, strategy)
            claims_so_far = []
            records = con.execute("SELECT seq,execution_id,payload FROM journal WHERE kind='STRATEGY_EXIT_CLAIMED' ORDER BY seq")
            for row in records:
                payload = json.loads(row["payload"])
                if payload["strategy_id"] != sid:
                    continue
                command = command_from(payload["command"])
                require(row["execution_id"] == strategy.entry.execution_id, "STRATEGY_JOURNAL_LINEAGE_MISMATCH")
                claim = con.execute("SELECT seq,payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?",
                                    (command.execution_id,)).fetchone()
                require(claim is not None and claim["seq"] < row["seq"] and
                        json.loads(claim["payload"]).get("strategy_id") == sid and
                        self._command(con, command.execution_id) == command, "STRATEGY_ENGINE_CLAIM_MISMATCH")
                entered = 0
                for reduction in con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='ORDER_REDUCED' AND seq<?",
                                             (strategy.entry.execution_id, row["seq"])):
                    entered = max(entered, *(e["cumulative_filled"] for e in json.loads(reduction[0])["events"]), 0)
                claims_so_far.append(command)
                committed = 0
                for child in claims_so_far:
                    if con.execute("SELECT 1 FROM journal WHERE kind IN ('SUBMIT_NOT_SENT','SUBMIT_REJECTED') AND execution_id=? AND seq<?",
                            (child.execution_id, row["seq"])).fetchone():
                        continue
                    proof = con.execute("SELECT seq,payload FROM journal WHERE kind='CORROBORATED_SNAPSHOT' AND execution_id=? AND seq<? ORDER BY seq DESC LIMIT 1",
                        (child.execution_id, row["seq"])).fetchone()
                    reduction = con.execute("SELECT seq,payload FROM journal WHERE kind='ORDER_REDUCED' AND execution_id=? AND seq<? ORDER BY seq DESC LIMIT 1",
                        (child.execution_id, row["seq"])).fetchone()
                    terminal = False
                    if proof and reduction and proof["seq"] >= reduction["seq"]:
                        events = json.loads(reduction["payload"])["events"]
                        terminal = bool(events and events[-1]["kind"] in {"CANCELLED", "FILLED"})
                    if self.market == "US":
                        aggregate = self._us_total_at(con, child.execution_id, before=claim["seq"])
                        if (self._us_final_total(aggregate, child.quantity) and
                                aggregate["cumulative_filled"] >= self._us_execution_minimum(con, child.execution_id, claim["seq"])) and (
                                aggregate.get("cancelled") or aggregate["cumulative_filled"] == child.quantity
                                or child.trade_date < command.trade_date):
                            committed += aggregate["cumulative_filled"]
                        else:
                            committed += child.quantity
                    elif terminal:
                        committed += json.loads(proof["payload"])["filled_shares"]
                    elif self.market == "TW" and rod_expired(child, command.trade_date):
                        filled = max((e["cumulative_filled"] for r in con.execute(
                            "SELECT payload FROM journal WHERE execution_id=? AND kind='ORDER_REDUCED' AND seq<?",
                            (child.execution_id, claim["seq"])
                        ) for e in json.loads(r[0])["events"]), default=0)
                        committed += (filled if self._rod_released_at_claim(
                            con, child, command, claim["seq"], filled
                        ) else child.quantity)
                    else:
                        committed += child.quantity
                target = 0 if payload.get("policy") == PROTECTION_POLICY and payload.get("purpose", "").startswith("TAKE_PROFIT") else (payload["target_position"] or 0)
                require(committed <= entered - target, "STRATEGY_UNBACKED_EXIT_CLAIM")
                exit_claims[command.execution_id] = sid
        for row in con.execute("SELECT execution_id,payload FROM journal WHERE kind='SUBMIT_CLAIMED'"):
            sid = json.loads(row["payload"]).get("strategy_id")
            if sid is not None:
                require(exit_claims.get(row["execution_id"]) == sid, "STRATEGY_ENGINE_CLAIM_MISMATCH")
        for row in con.execute("SELECT seq,kind,execution_id,payload FROM journal WHERE kind LIKE 'STRATEGY_%'"):
            sid = json.loads(row["payload"])["strategy_id"]
            require(row["execution_id"] == strategies[sid].entry.execution_id, "STRATEGY_JOURNAL_LINEAGE_MISMATCH")
            if row["kind"] == "STRATEGY_CREATED":
                claim = con.execute("SELECT seq FROM journal WHERE kind='REVIEW_EXECUTION_CLAIMED' AND execution_id=?",
                                    (row["execution_id"],)).fetchone()
                require(claim is not None and claim[0] < row["seq"], "STRATEGY_PRECEDES_CONFIRMED_EXECUTION")

    def _verify_reviews(self, con, reviews):
        for row in con.execute("SELECT execution_id,payload FROM journal WHERE kind='SUBMIT_CLAIMED'"):
            claim = json.loads(row["payload"])
            review_id = claim.get("review_id")
            if review_id is not None:
                require(review_id in reviews and reviews[review_id].state == "EXECUTION" and
                        row["execution_id"] == reviews[review_id].execution_id and
                        claim["command"] == command_payload(reviews[review_id].draft.command),
                        "JOURNAL_REVIEW_CLAIM_MISMATCH")
        for review_id, review in reviews.items():
            command = review.draft.command
            # Old dated records remain inspectable; only confirm/new commands
            # must match the current session date.
            require(command.account_id == self.account_id, "JOURNAL_REVIEW_ACCOUNT_MISMATCH")
            rows = con.execute("SELECT * FROM intents WHERE account_id=? AND (request_id=? OR intent_id=?)",
                               (command.account_id, command.request_id, command.intent_id)).fetchall()
            if review.state == "EXECUTION":
                require(len(rows) == 1 and rows[0]["payload"] == encoded(command_payload(command)),
                        "JOURNAL_REVIEW_EXECUTION_MISMATCH")
                claim = con.execute("SELECT payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?",
                                    (command.execution_id,)).fetchone()
                require(claim is not None and json.loads(claim[0]).get("review_id") == review_id,
                        "JOURNAL_REVIEW_CLAIM_MISMATCH")
            else:
                require(not rows, "JOURNAL_UNCONFIRMED_EXECUTION")
            for row in con.execute("SELECT execution_id,payload FROM journal WHERE kind LIKE 'REVIEW_%'"):
                payload = json.loads(row["payload"])
                if payload["review_id"] == review_id:
                    require(row["execution_id"] == command.execution_id, "JOURNAL_REVIEW_LINEAGE_MISMATCH")

    def _rejected_return(self, execution_id):
        with self._transaction() as con:
            state = state_from(json.loads(self._row(con, execution_id)["state"]))
            if state.state is OrderStatus.REJECTED:
                return
            if state.state is OrderStatus.UNKNOWN:
                state = self._reduce(state, EventKind.RECONCILE)
            self._save(con, execution_id, self._reduce(state, EventKind.REJECTED))
            self._append(con, "SUBMIT_REJECTED", execution_id, {"source": "Trade.operations.NewOrder.Failed"})

    def _uncertain(self, execution_id, reason):
        with self._transaction() as con:
            row = self._row(con, execution_id)
            state = state_from(json.loads(row["state"]))
            if state.state not in TERMINAL and state.state is not OrderStatus.UNKNOWN:
                self._save(con, execution_id, self._reduce(state, EventKind.TIMEOUT))
            con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=?", (execution_id,))
            self._append(con, reason, execution_id, {"resend": False})

    def _bind(self, execution_id, key):
        key.validate()
        require(key == self._key(key.account_id, key.trade_date, key.order_id), "BROKER_MARKET_SCOPE_CONFLICT")
        with self._transaction() as con:
            row = self._row(con, execution_id)
            require((row["account_id"], row["trade_date"]) == (key.account_id, key.trade_date), "BROKER_SCOPE_CONFLICT")
            require(row["broker_id"] in {None, key.order_id}, "BROKER_ID_CONFLICT")
            if row["broker_id"] is None:
                con.execute("UPDATE orders SET broker_id=? WHERE execution_id=?", (key.order_id, execution_id))
                self._append(con, "BROKER_BOUND", execution_id, asdict(key))
        self._drain(key)

    @staticmethod
    def _us_origin(con, execution_id):
        rows = con.execute("SELECT payload FROM journal WHERE kind='US_ORIGIN_BOUND' AND execution_id=?",
                           (execution_id,)).fetchall()
        values = {json.loads(row[0])["original_id"] for row in rows}
        require(len(values) <= 1, "US_ORIGIN_ID_CONFLICT")
        return next(iter(values), None)

    def _record_us_origin(self, execution_id, original_id):
        if not original_id:
            return
        from execution.validation import identifier
        identifier(original_id)
        with self._transaction() as con:
            old = self._us_origin(con, execution_id)
            require(old in {None, original_id}, "US_ORIGIN_ID_CONFLICT")
            if old is None:
                self._append(con, "US_ORIGIN_BOUND", execution_id, {"original_id": original_id})

    def _callback(self, raw, generation):
        try:
            if generation != self.session.generation:
                return
            require(self.session.date_matches(), "SESSION_DATE_EXPIRED")
            observation = callback_observation(raw, self.account_id, self.trade_date)
            if observation.is_unallocated_order_event:
                session_ref = self.session.tw_session_ref
                if generation != self.session.generation:
                    return
                observation = replace(observation, sdk_session_ref=session_ref)
            if observation.kind == "DEAL" and self.session._binding.native_session:
                observation = replace(observation, order_sequence_only=True)
            if self._ingest(observation):
                self._wake_strategies(query=True)
        except Exception as exc:
            # Vendor exception text can contain credentials/account payloads.
            self.callback_error = type(exc).__name__
            with self._transaction() as con:
                con.execute("UPDATE orders SET reconcile_required=1 WHERE submit_stage!='NOT_SENT'")
                self._append(con, "CALLBACK_UNRESOLVED", None, {"error_type": self.callback_error})
            self._wake_strategies(query=True)

    def _ingest(self, observation):
        require(observation.key == self._key(self.account_id, observation.key.trade_date,
                                             observation.key.order_id), "BROKER_MARKET_SCOPE_CONFLICT")
        with self._transaction() as con:
            con.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?)",
                        (observation.event_id, observation.key.identity, encoded(observation.payload())))
            inserted = bool(con.execute("SELECT changes()").fetchone()[0])
            if inserted:
                self._append(con, "BROKER_OBSERVATION", None, observation.payload(), "broker-" + observation.event_id)
        if not observation.is_unallocated_order_event:
            self._drain(observation.key)
        return inserted

    def _drain(self, key):
        with self._transaction() as con:
            row = con.execute("SELECT * FROM orders WHERE account_id=? AND trade_date=? AND broker_id=?",
                              (key.account_id, key.trade_date, key.order_id)).fetchone()
            if row is None:
                if key.order_id:
                    con.execute("INSERT OR IGNORE INTO external_orders VALUES (?,?,?)",
                                (key.identity, "external-" + key.identity, encoded(asdict(key))))
                return
            execution_id = row["execution_id"]
            observations = con.execute("SELECT payload FROM observations WHERE broker_key=? AND event_id NOT IN (SELECT event_id FROM applied)",
                                       (key.identity,)).fetchall()
        for value in observations:
            observation = observation_from(json.loads(value[0]))
            try:
                self._apply(execution_id, observation)
            except (ValueError, RuntimeError):
                self._uncertain(execution_id, "OBSERVATION_CONFLICT")

    def _apply(self, execution_id, observation):
        with self._transaction() as con:
            if con.execute("SELECT 1 FROM applied WHERE event_id=?", (observation.event_id,)).fetchone():
                return
            row = self._row(con, execution_id)
            command = self._command(con, execution_id)
            if self.market == "US":
                require(type(observation) is UsObservation and
                        observation.original_id == self._us_origin(con, execution_id), "US_ORIGIN_ID_CONFLICT")
                require(observation.settlement_mode in {None, command.settlement_mode}, "US_SETTLEMENT_CONFLICT")
            state = state_from(json.loads(row["state"]))
            require((observation.symbol, observation.action, observation.condition, observation.lot) ==
                    (command.symbol, command.action, command.condition, command.lot), "BROKER_IDENTITY_CONFLICT")
            kind = observation.kind
            if kind in {"ACCEPTED", "REJECTED"}:
                require(observation.quantity * command.shares_per_unit == command.quantity
                        and decimal(observation.price) == (decimal(0) if getattr(command, "price_type", "LIMIT") == "MARKET" else decimal(command.price)), "BROKER_ORDER_CONFLICT")
            if kind == "DEAL":
                if observation.order_sequence_only:
                    # 4011 callback seqno identifies the order. The report or
                    # corroborated Trade snapshot supplies the fill evidence.
                    con.execute("INSERT INTO applied VALUES (?,?)", (observation.event_id, execution_id))
                    return
                quantity = observation.quantity * command.shares_per_unit
                require(quantity > 0 and decimal(observation.price) > 0, "INVALID_FILL")
                if observation.market_fill_id:
                    require(not con.execute("SELECT 1 FROM fills WHERE broker_key=? AND fill_id NOT LIKE 'market:%'",
                        (observation.key.identity,)).fetchone(), "LEGACY_FILL_ID_RECONCILIATION_REQUIRED")
                prior = con.execute("SELECT * FROM fills WHERE broker_key=? AND fill_id=?",
                                    (observation.key.identity, observation.fill_key)).fetchone()
                if prior:
                    require((prior["quantity"], decimal(prior["price"]), prior["source_time"]) ==
                            (quantity, decimal(observation.price), observation.source_time), "FILL_ID_CONFLICT")
                else:
                    con.execute("INSERT INTO fills VALUES (?,?,?,?,?,?)", (observation.key.identity, observation.fill_key,
                                execution_id, quantity, observation.price, observation.source_time))
                total = con.execute("SELECT coalesce(sum(quantity),0) FROM fills WHERE execution_id=?", (execution_id,)).fetchone()[0]
                require(total <= command.quantity, "OVERFILL")
                if total > state.cumulative_filled:
                    if state.state is OrderStatus.UNKNOWN:
                        state = self._reduce(state, EventKind.RECONCILE)
                    state = self._reduce(state, EventKind.FILLED if total == command.quantity else EventKind.PARTIAL_FILL,
                                         total=total, price=decimal(observation.price))
            elif kind == "CANCELLED":
                # Broker report is final for the remaining order; late deals still
                # pass through the same reducer and cannot be erased by cancellation.
                if state.state is OrderStatus.UNKNOWN:
                    state = self._reduce(state, EventKind.RECONCILE)
                if not state.cancel_requested and state.state not in TERMINAL:
                    state = self._reduce(state, EventKind.CANCEL_REQUESTED)
                if state.state not in {OrderStatus.FILLED, OrderStatus.REJECTED}:
                    state = self._reduce(state, EventKind.CANCELLED, total=state.cumulative_filled)
            elif kind == "ACCEPTED":
                # A late ACK never downgrades fills or terminal state.
                if state.state in {OrderStatus.PENDING, OrderStatus.UNKNOWN, OrderStatus.RECONCILING} and state.cumulative_filled == 0:
                    if state.state is OrderStatus.UNKNOWN:
                        state = self._reduce(state, EventKind.RECONCILE)
                    state = self._reduce(state, EventKind.ACCEPTED)
            elif kind == "REJECTED":
                if state.state is OrderStatus.UNKNOWN:
                    state = self._reduce(state, EventKind.RECONCILE)
                state = self._reduce(state, EventKind.REJECTED)
            elif kind == "CANCEL_ACK":
                if state.state not in TERMINAL and not state.cancel_requested:
                    state = self._reduce(state, EventKind.CANCEL_REQUESTED)
            elif kind == "UNCERTAIN":
                if state.state not in TERMINAL and state.state is not OrderStatus.UNKNOWN:
                    state = self._reduce(state, EventKind.TIMEOUT)
            elif kind != "PENDING":
                raise ValueError("UNSUPPORTED_OBSERVATION")
            self._save(con, execution_id, state)
            con.execute("INSERT INTO applied VALUES (?,?)", (observation.event_id, execution_id))
            con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=?", (execution_id,))
            # Remains explicit until reconciliation proves fills vs remaining.
            self._append(con, "OBSERVATION_APPLIED", execution_id,
                         {"event_id": observation.event_id, "state": state.state.value})

    @serialized
    def _resolve_pending_returns(self):
        session_ref = self.session.tw_session_ref if self.market == "TW" else None
        for execution_id, returned in self.session.pending_returns().items():
            if self.market == "US":
                self._record_us_origin(execution_id, returned.original_id)
            if returned.order_id or returned.order_sequences:
                with self._journal.connection(readonly=True) as con:
                    command = self._command(con, execution_id)
            if returned.order_id:
                self._bind(execution_id, self._key(self.account_id, command.trade_date, returned.order_id))
            if returned.rejected:
                self._rejected_return(execution_id)
            if session_ref and returned.order_sequences:
                with self._transaction() as con:
                    for seqno, request_id in returned.order_sequences:
                        proof = {"sdk_session_ref": session_ref, "trade_date": command.trade_date,
                                 "seqno": seqno, "request_id": request_id}
                        key = "kgi-lineage-" + digest([execution_id, proof])
                        if con.execute("SELECT 1 FROM journal WHERE event_key=?", (key,)).fetchone() is None:
                            self._append(con, "KGI_NEW_ORDER_LINEAGE", execution_id, proof, key)

    @serialized
    def query(self, *, urgent=False, wake_coordinator=True):
        sdk_started = time.monotonic()
        if self.market == "US":
            self._drain_us_events()
        self._resolve_pending_returns()
        try:
            if self.market == "US":
                batch = self.session.query(partial=True)
                if all(source.status == "UNAVAILABLE" for source in batch.sources):
                    if any(source.reason == "SDK_TRANSPORT_FAILED" for source in batch.sources):
                        raise ConnectionError("US_REPORT_TRANSPORT_FAILED")
                    raise ValueError("US_REPORTS_UNAVAILABLE")
            else:
                batch = self.session.query()
        except Exception as exc:
            failure = "TRANSPORT" if isinstance(exc, (TimeoutError, ConnectionError)) else "REPORT_OR_UNKNOWN"
            if failure == "TRANSPORT" and (self._managed or self._parent is not None and self._parent._managed):
                self.session.disconnected.set()
            if self.market == "TW":
                self._cash_inventory = {"error": "BROKER_QUERY_UNAVAILABLE"}
            else:
                self._us_order_snapshot = None
            self._record_broker_read("UNAVAILABLE", failure_kind=failure)
            with self._transaction() as con:
                con.execute("UPDATE orders SET reconcile_required=1 WHERE submit_stage!='NOT_SENT'")
                self._append(con, "QUERY_UNAVAILABLE", None, {"error_type": type(exc).__name__,
                    "urgent": urgent, "elapsed_seconds": time.monotonic() - sdk_started})
            return {"status": "UNAVAILABLE", "reconcile_required": True, "failure_kind": failure}
        with self._transaction() as con:
            for diagnostic in batch.diagnostics:
                # Retain quarantine evidence in the existing immutable journal;
                # it never enters observations, external orders or the reducer.
                self._append(con, "REPORT_ROW_QUARANTINED", None, asdict(diagnostic))
        self._resolve_pending_returns()
        # Process chronology for status; fill identities dedupe across all sources.
        for observation in sorted(batch.observations, key=lambda o: (o.key.trade_date, o.source_time, o.kind == "DEAL")):
            self._ingest(observation)
        self._reconcile_snapshots(batch)
        if self.market == "US":
            self._recover_us_bindings(batch.us_order_totals)
            self._record_us_execution_minimums(batch.diagnostics)
            self._apply_us_totals(batch.us_order_totals, batch.diagnostics)
            self._us_order_snapshot = (self.session.generation, self.trade_date, batch)
        if self.session.cash_inventory_required and not urgent:
            self._refresh_cash_inventory(credit_subtotal=True)
        with self._transaction() as con:
            if self.market == "US":
                capture_us_cost(con, batch, self.account_id, self._now())
            self._append(con, "QUERY_COMPLETED", None,
                         {"observations": len(batch.observations), "invalid_trade_count": batch.invalid_trade_count,
                          "invalid_report_count": len(batch.diagnostics),
                          "fill_history_complete": batch.fill_history_complete,
                          "urgent": urgent, "elapsed_seconds": time.monotonic() - sdk_started})
        if not urgent:
            self._evaluate_latest_prices()
        if not urgent and wake_coordinator:
            self._wake_strategies()
        partial = batch.diagnostics or any(source.status != "AVAILABLE" for source in batch.sources)
        status = "PARTIAL" if partial else "AVAILABLE"
        self._record_broker_read(status, batch.sources)
        return {"status": status, "observations": len(batch.observations),
                "invalid_report_count": len(batch.diagnostics),
                "diagnostics": [asdict(d) for d in batch.diagnostics],
                "invalid_trade_count": batch.invalid_trade_count, "fill_history_complete": batch.fill_history_complete}

    def _recover_us_bindings(self, totals):
        # A returned original ID survives loss of the SDK Trade object. Bind only
        # one exact report pair consistent with the original economic command.
        with self._journal.connection(readonly=True) as con:
            pending = [(self._command(con, r[0]), self._us_origin(con, r[0])) for r in
                       con.execute("SELECT execution_id FROM orders WHERE broker_id IS NULL AND submit_stage != 'NOT_SENT'")]
        for c, origin in pending:
            if not origin or sum(other == origin for _, other in pending) != 1:
                continue
            ids = {e["broker_order_id"] for e in totals if
                   (e["account_id"], e["report_date"], e["original_order_id"], e["symbol"], e["action"], e["quantity"],
                    decimal(e["price"]), e["settlement_mode"]) ==
                   (c.account_id, c.trade_date, origin, c.symbol, c.action, c.quantity, decimal(c.price), c.settlement_mode)}
            if len(ids) == 1:
                self._bind(c.execution_id, self._key(c.account_id, c.trade_date, ids.pop()))

    def _record_us_execution_minimums(self, diagnostics):
        # Anonymous executions can disprove a smaller cumulative. Identical
        # echoes are one lower bound, never individual fills or broker IDs.
        groups = {}
        for d in diagnostics:
            if d.reason != "US_FILL_ID_UNQUALIFIED" or d.source == "SubAccount.OrderReport" or d.account_matches is not True:
                continue
            fields = d.fields
            try:
                qty = decimal(fields["exe_qty"])
                if qty <= 0 or qty != int(qty):
                    continue
            except (KeyError, ValueError):
                continue
            identity = (fields.get("OrderNo"), fields.get("orig_seqnum"), fields.get("symbol"))
            signature = (fields.get("trade_date"), fields.get("exe_price"), int(qty))
            groups.setdefault(identity, set()).add(signature)
        if not groups:
            return
        with self._transaction() as con:
            for (oid, origin, symbol), signatures in groups.items():
                ids = [r[0] for r in con.execute("SELECT execution_id FROM orders WHERE account_id=? AND broker_id=?",
                                                (self.account_id, oid))
                       if (not origin or self._us_origin(con, r[0]) == origin)
                       and (not symbol or self._command(con, r[0]).symbol == symbol)]
                if len(ids) != 1:
                    continue
                minimum = sum(qty for _, _, qty in signatures)
                if minimum > self._us_execution_minimum(con, ids[0]):
                    self._append(con, "US_EXECUTION_MINIMUM_OBSERVED", ids[0], {"minimum": minimum})
                    con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=?", (ids[0],))

    @staticmethod
    def _us_execution_minimum(con, eid, before=2**63-1):
        row = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='US_EXECUTION_MINIMUM_OBSERVED' "
                          "AND seq<? ORDER BY seq DESC LIMIT 1", (eid, before)).fetchone()
        return json.loads(row[0])["minimum"] if row else 0

    @staticmethod
    def _us_uncovered_execution(diagnostic, cumulative):
        try:
            return not 0 < decimal(diagnostic.fields["exe_qty"]) <= cumulative
        except (KeyError, TypeError, ValueError):
            return True

    def _apply_us_totals(self, totals, diagnostics=()):
        """Join broker aggregates by both durable IDs; no fabricated fill rows."""
        with self._transaction() as con:
            for evidence in totals:
                row = con.execute("SELECT * FROM orders WHERE account_id=? AND trade_date=? AND broker_id=?",
                                  (evidence["account_id"], evidence["report_date"], evidence["broker_order_id"])).fetchall()
                matches = [r for r in row if self._us_origin(con, r["execution_id"]) == evidence["original_order_id"]]
                if len(matches) != 1:
                    continue
                order = matches[0]
                eid = order["execution_id"]
                command = self._command(con, eid)
                if (command.symbol, command.action, command.quantity, decimal(command.price), command.settlement_mode) != (evidence["symbol"], evidence["action"], evidence["quantity"], decimal(evidence["price"]), evidence["settlement_mode"]):
                    continue
                state = state_from(json.loads(order["state"]))
                total = evidence["cumulative_filled"]
                if total < state.cumulative_filled:
                    continue
                reconcile = total < self._us_execution_minimum(con, eid) or any(d.fields.get("OrderNo") == evidence["broker_order_id"]
                                and d.account_matches is not False and
                                (d.source == "SubAccount.ExecReport" and self._us_uncovered_execution(d, total)
                                 or d.source != "SubAccount.ExecReport" and d.reason not in
                                ("US_FILL_ID_UNQUALIFIED", "US_REPORT_TIME_UNQUALIFIED", "US_REPORT_DATE_UNQUALIFIED",
                                 "US_ORDER_NOT_CONFIRMED", "US_OPERATION_RESULT_UNQUALIFIED"))
                                for d in diagnostics)
                old = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='US_ORDER_TOTAL_OBSERVED' ORDER BY seq DESC LIMIT 1", (eid,)).fetchone()
                previous = json.loads(old[0])["evidence"] if old else {}
                if ((previous and bool(previous.get("rejected")) != bool(evidence.get("rejected")))
                        or any(e["broker_order_id"] == evidence["broker_order_id"] and
                               e["original_order_id"] == evidence["original_order_id"] and
                               e["report_date"] == evidence["report_date"] and
                               bool(e.get("rejected")) != bool(evidence.get("rejected")) for e in totals)):
                    # The generic reconcile flag is also set by an empty next-day
                    # read. Preserve a concrete contradiction separately across restart.
                    if previous and not previous.get("reconciliation_conflict"):
                        self._append(con, "US_ORDER_TOTAL_OBSERVED", eid, {
                            "evidence": {**previous, "reconciliation_conflict": True},
                            "observed_at": self._now().isoformat()})
                    con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=?", (eid,))
                    continue
                if evidence.get("rejected") and (reconcile or state.cumulative_filled):
                    con.execute("UPDATE orders SET reconcile_required=1 WHERE execution_id=?", (eid,))
                    continue
                if previous.get("expired") or previous.get("cancelled"):
                    # A later query may return both the new-order and terminal rows.
                    if not evidence.get("expired") and not evidence["cancelled"] and total == state.cumulative_filled:
                        continue
                if reconcile:
                    evidence = {**evidence, "reconciliation_conflict": True}
                recovering = state.state in {OrderStatus.UNKNOWN, OrderStatus.RECONCILING}
                if previous == evidence and not recovering:
                    con.execute("UPDATE orders SET reconcile_required=? WHERE execution_id=?", (int(reconcile), eid))
                    continue
                if previous != evidence:
                    self._append(con, "US_ORDER_TOTAL_OBSERVED", eid, {"evidence": evidence, "observed_at": self._now().isoformat()})
                if state.state is OrderStatus.UNKNOWN:
                    state = self._reduce(state, EventKind.RECONCILE)
                if evidence.get("rejected"):
                    state = self._reduce(state, EventKind.REJECTED)
                elif total > state.cumulative_filled or (recovering and total > 0 and not reconcile):
                    self._stop_rule_changes.add(con)
                    state = self._reduce(state, EventKind.FILLED if total == command.quantity else EventKind.PARTIAL_FILL, total=total)
                elif total == 0 and state.state in {OrderStatus.PENDING, OrderStatus.RECONCILING}:
                    state = self._reduce(state, EventKind.ACCEPTED)
                if evidence["cancelled"] and state.state not in {OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.CANCELLED}:
                    if not state.cancel_requested:
                        state = self._reduce(state, EventKind.CANCEL_REQUESTED)
                    state = self._reduce(state, EventKind.CANCELLED, total=total)
                self._save(con, eid, state)
                con.execute("UPDATE orders SET reconcile_required=? WHERE execution_id=?", (int(reconcile), eid))

    def _reconcile_snapshots(self, batch):
        """Corroborate current reports, SDK totals and durable fill identities.

        A missing row, missing fill id, differing totals or conflicting report is
        unresolved. This is evidence reconciliation, not a second order reducer.
        """
        with self._transaction() as con:
            con.execute("UPDATE orders SET reconcile_required=1 WHERE submit_stage!='NOT_SENT'")
            for snapshot in batch.snapshots:
                key = snapshot.key
                row = con.execute("SELECT * FROM orders WHERE account_id=? AND trade_date=? AND broker_id=?",
                                  (key.account_id, key.trade_date, key.order_id)).fetchone()
                if row is None:
                    continue
                execution_id = row["execution_id"]
                command = self._command(con, execution_id)
                state = state_from(json.loads(row["state"]))
                self._append(con, "RECONCILIATION_SNAPSHOT", execution_id, snapshot.payload())
                if any(d.may_affect(key) for d in batch.diagnostics):
                    continue
                reports = [o for o in batch.observations if o.key == key and o.source == "Account.OrderReport"]
                if not reports:
                    continue
                latest_time = max(o.source_time for o in reports)
                latest = [o for o in reports if o.source_time == latest_time]
                if len({(o.kind, o.remaining, o.quantity, o.price) for o in latest}) != 1:
                    continue
                report = latest[0]
                identity = (snapshot.symbol, snapshot.action, snapshot.condition, snapshot.lot)
                if identity != (command.symbol, command.action, command.condition, command.lot):
                    continue
                if snapshot.quantity * command.shares_per_unit != command.quantity or (
                        snapshot.price_type != "MKT" if getattr(command, "price_type", "LIMIT") == "MARKET"
                        else decimal(snapshot.price) != decimal(command.price)):
                    continue
                total = con.execute("SELECT coalesce(sum(quantity),0) FROM fills WHERE execution_id=?", (execution_id,)).fetchone()[0]
                unapplied = con.execute("SELECT 1 FROM observations WHERE broker_key=? AND event_id NOT IN (SELECT event_id FROM applied) LIMIT 1", (key.identity,)).fetchone()
                if unapplied or total != snapshot.cumulative * command.shares_per_unit or total != state.cumulative_filled:
                    continue
                remaining = snapshot.remaining * command.shares_per_unit
                status = snapshot.broker_status
                kind = None
                if status == "Filled" and total == command.quantity and remaining == 0:
                    kind = EventKind.FILLED
                elif status in {"Cancelled", "PartFilled_Cancelled"} and remaining == 0 and report.kind == "CANCELLED" and latest_time == snapshot.source_time:
                    kind = EventKind.CANCELLED
                elif status in {"Submitted", "PartFilled"} and report.kind == "ACCEPTED" and remaining + total == command.quantity:
                    kind = EventKind.PARTIAL_FILL if total else EventKind.ACCEPTED
                if kind is None:
                    continue
                if state.state is OrderStatus.UNKNOWN:
                    state = self._reduce(state, EventKind.RECONCILE)
                    if kind is EventKind.CANCELLED and not state.cancel_requested:
                        state = self._reduce(state, EventKind.CANCEL_REQUESTED)
                    state = self._reduce(state, kind, total=total)
                    self._save(con, execution_id, state)
                # A stale snapshot must not resolve an outstanding cancel/fill race.
                expected = {EventKind.FILLED: {OrderStatus.FILLED},
                            EventKind.CANCELLED: {OrderStatus.CANCELLED, OrderStatus.FILLED},
                            EventKind.PARTIAL_FILL: {OrderStatus.PARTIALLY_FILLED},
                            EventKind.ACCEPTED: {OrderStatus.ACCEPTED}}[kind]
                if state.state in expected:
                    con.execute("UPDATE orders SET reconcile_required=0 WHERE execution_id=?", (execution_id,))
                    self._append(con, "CORROBORATED_SNAPSHOT", execution_id,
                                 {"source_time": snapshot.source_time, "fill_history_complete": False,
                                  "filled_shares": total, "broker_order_id": key.order_id})

    @serialized
    def reconcile(self, *, include_us=True):
        # Explicit broker read. Constructor/status never acquires broker evidence.
        result = self.query()
        if (self.market == "US" and self.native_prices and self.session.connected
                and self.session.date_matches() and result.get("failure_kind") != "TRANSPORT"):
            self._refresh_us_monitor()
            self._wake_strategies()
        if include_us and self.us_runtime is not None:
            self.us_runtime.reconcile()
        with self._transaction() as con:
            self._append(con, "RECONCILIATION", None, result)
        return result

    @serialized
    def reconnect(self):
        require(self._parent is None, "SHARED_CONTEXT_LIFECYCLE_OWNED")
        with self._mutex:
            self._prices.clear()
            self._cash_inventory = None
        self.session.reconnect(trade_date=self.session.current_day())
        self.trade_date = self.session.trade_date
        with self._transaction() as con:
            con.execute("UPDATE orders SET reconcile_required=1 WHERE submit_stage!='NOT_SENT'")
            self._append(con, "RECONNECT", None, {"resend": False})
        return self.reconcile()

    @serialized
    def cancel(self, execution_id, key: BrokerKey):
        key.validate()
        require(key == self._key(key.account_id, key.trade_date, key.order_id), "BROKER_MARKET_SCOPE_CONFLICT")
        with self._transaction() as con:
            row = self._row(con, execution_id)
            require((row["account_id"], row["trade_date"], row["broker_id"]) ==
                    (key.account_id, key.trade_date, key.order_id), "EXACT_CANCEL_IDENTITY_REQUIRED")
            require(key.account_id == self.account_id and (self.market == "US" or key.trade_date == self.trade_date),
                    "CANCEL_SESSION_MISMATCH")
            state = state_from(json.loads(row["state"]))
            command = self._command(con, execution_id)
            original_id = self._us_origin(con, execution_id) if self.market == "US" else None
            require(self.market != "US" or original_id is not None, "US_ORIGIN_ID_UNAVAILABLE")
            dispatch = row["cancel_stage"] in {None, "NOT_SENT"} and state.state not in TERMINAL
        if dispatch:
            try:
                if self.market == "US":
                    if not self._claim_cancel(execution_id, key):
                        return self.status(execution_id)
                    self.session.cancel(key, command, original_id=original_id)
                else:
                    self.session.cancel(key, command, before_send=lambda: self._claim_cancel(execution_id, key))
            except CancelNotSent as exc:
                with self._transaction() as con:
                    require(self._row(con, execution_id)["cancel_stage"] in {None, "NOT_SENT"}, "CANCEL_NOT_SENT_PROOF_CONFLICT")
                    con.execute("UPDATE orders SET cancel_stage='NOT_SENT',reconcile_required=1 WHERE execution_id=?", (execution_id,))
                    self._append(con, "CANCEL_NOT_SENT", execution_id, {**asdict(key), "reason": exc.code, "sdk_attempted": False})
            except Exception:
                self._uncertain(execution_id, "CANCEL_UNKNOWN")
            else:
                self._fault("after_cancel_effect")
                with self._transaction() as con:
                    con.execute("UPDATE orders SET cancel_stage='ACK_ONLY' WHERE execution_id=?", (execution_id,))
                    self._append(con, "CANCEL_ACK_ONLY", execution_id, asdict(key))
        return self.status(execution_id)

    def _claim_cancel(self, execution_id, key):
        with self._transaction() as con:
            row = self._row(con, execution_id)
            state = state_from(json.loads(row["state"]))
            if state.state in TERMINAL:
                return False  # a callback completed the order during precheck
            require(row["cancel_stage"] in {None, "NOT_SENT"}, "CANCEL_ALREADY_CLAIMED")
            self._save(con, execution_id, self._reduce(state, EventKind.CANCEL_REQUESTED))
            con.execute("UPDATE orders SET cancel_stage='CLAIMED',reconcile_required=1 WHERE execution_id=?", (execution_id,))
            self._append(con, "CANCEL_CLAIMED", execution_id, asdict(key))
        self._fault("after_cancel_claim")
        return True

    def external_orders(self):
        with self._journal.connection(readonly=True) as con:
            # Rows first observed before an internal bind stay in the immutable
            # journal, but are no longer presented as unowned external orders.
            return [{"identity": row["identity"], "space_id": "USER_SPACE", "ownership": "EXTERNAL",
                     **json.loads(row["payload"])} for row in con.execute("SELECT * FROM external_orders")
                    if not con.execute("SELECT 1 FROM orders WHERE account_id=? AND trade_date=? AND broker_id=?",
                        tuple(json.loads(row["payload"])[k] for k in ("account_id", "trade_date", "order_id"))).fetchone()]

    def verify(self):
        """Read-only journal replay through the SAME reducer before session start."""
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            through = con.execute("SELECT coalesce(max(seq),0) FROM journal").fetchone()[0]
            workflow_reviews = replay(self._review_records(con))
            workflow_strategies = replay_strategies(self._strategy_records(con), workflow_reviews)
            self._verify_reviews(con, workflow_reviews)
            self._verify_strategies(con, workflow_strategies)
            self._verify_exit_plans(con)
            for pid, t in replay_trade_plans(self._trade_records(con)).items():
                for _, c in t.claims:
                    row = con.execute("SELECT payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?",
                                      (c.execution_id,)).fetchone()
                    require(row and json.loads(row[0]).get("trade_plan_id") == pid and
                            self._command(con, c.execution_id) == c, "TRADE_JOURNAL_MISMATCH")
            reviews = {r.draft.command.execution_id: r for r in workflow_reviews.values()}
            for row in con.execute("SELECT execution_id,payload FROM journal WHERE kind='CANDIDATE_REVIEW_BOUND'"):
                require(row["execution_id"] in reviews, "CANDIDATE_REVIEW_MISSING")
                validate_binding(self._candidate_binding(con, row["execution_id"]), reviews[row["execution_id"]].draft)
            intent_ids = {r[0] for r in con.execute("SELECT execution_id FROM intents")}
            order_ids = {r[0] for r in con.execute("SELECT execution_id FROM orders")}
            claim_ids = {r[0] for r in con.execute("SELECT execution_id FROM journal WHERE kind='SUBMIT_CLAIMED'")}
            require(intent_ids == order_ids == claim_ids, "JOURNAL_ORDER_SET_MISMATCH")
            for row in con.execute("SELECT * FROM orders"):
                execution_id = row["execution_id"]
                records = con.execute("SELECT kind,payload FROM journal WHERE execution_id=? ORDER BY seq", (execution_id,)).fetchall()
                claims = [json.loads(r["payload"]) for r in records if r["kind"] == "SUBMIT_CLAIMED"]
                require(len(claims) == 1, "JOURNAL_CLAIM_MISMATCH")
                command = self._command(con, execution_id)
                require(type(command) is (UsCommand if self.market == "US" else Command), "JOURNAL_MARKET_MISMATCH")
                require(self.market != "US" or command.environment == self.environment, "JOURNAL_ENVIRONMENT_MISMATCH")
                if self.market == "US":
                    self._us_origin(con, execution_id)
                require(claims[0]["command"] == command_payload(command), "JOURNAL_INTENT_MISMATCH")
                state = state_from(claims[0]["initial_state"])
                require(state == OrderProgress(execution_id, command.quantity, OrderStatus.PENDING, state.admitted_at), "JOURNAL_INITIAL_STATE_MISMATCH")
                broker_id = None
                submit_stage, cancel_stage = "CLAIMED", None
                for record in records:
                    payload = json.loads(record["payload"])
                    if record["kind"] == "ORDER_REDUCED":
                        for event in state_from({**json.loads(state_payload(state)), "events": payload["events"]}).events:
                            state = reduce_order(state, event, event.occurred_at)[0]
                    elif record["kind"] == "BROKER_BOUND":
                        require(submit_stage != "NOT_SENT", "NOT_SENT_PROOF_CONFLICT")
                        require(broker_id in {None, payload["order_id"]}, "JOURNAL_BROKER_CONFLICT")
                        require((payload["account_id"], payload["trade_date"]) == (command.account_id, command.trade_date), "JOURNAL_BROKER_SCOPE_CONFLICT")
                        broker_id = payload["order_id"]
                    elif record["kind"] == "SUBMIT_RETURNED":
                        require(submit_stage != "NOT_SENT", "NOT_SENT_PROOF_CONFLICT")
                        submit_stage = "RETURNED"
                    elif record["kind"] == "SUBMIT_NOT_SENT":
                        require(submit_stage == "CLAIMED" and broker_id is None and cancel_stage is None
                                and payload.get("sdk_attempted") is False
                                and payload.get("reason") in SUBMIT_NOT_SENT_REASONS
                                and state.state is OrderStatus.REJECTED and state.cumulative_filled == 0,
                                "NOT_SENT_PROOF_CONFLICT")
                        submit_stage = "NOT_SENT"
                    elif record["kind"] == "CANCEL_CLAIMED":
                        require(cancel_stage in {None, "NOT_SENT"}, "JOURNAL_CANCEL_CLAIM_MISMATCH")
                        cancel_stage = "CLAIMED"
                    elif record["kind"] == "CANCEL_NOT_SENT":
                        require(cancel_stage in {None, "NOT_SENT"} and payload.get("sdk_attempted") is False
                                and payload.get("reason") in CANCEL_NOT_SENT_REASONS
                                and (payload.get("account_id"), payload.get("trade_date"), payload.get("order_id")) ==
                                    (command.account_id, command.trade_date, broker_id), "CANCEL_NOT_SENT_PROOF_CONFLICT")
                        cancel_stage = "NOT_SENT"
                    elif record["kind"] == "CANCEL_ACK_ONLY":
                        cancel_stage = "ACK_ONLY"
                require(state_payload(state) == row["state"], "JOURNAL_PROJECTION_MISMATCH")
                require((broker_id, submit_stage, cancel_stage) == (row["broker_id"], row["submit_stage"], row["cancel_stage"]), "JOURNAL_COMMAND_MISMATCH")
                fills = con.execute("SELECT * FROM fills WHERE execution_id=?", (execution_id,)).fetchall()
                if self.market == "US":
                    aggregates = [json.loads(r["payload"])["evidence"] for r in records if r["kind"] == "US_ORDER_TOTAL_OBSERVED"]
                    require(not fills and max((a["cumulative_filled"] for a in aggregates), default=0) == state.cumulative_filled, "JOURNAL_FILL_MISMATCH")
                    require(all(a["account_id"] == command.account_id and a["broker_order_id"] == broker_id and a["original_order_id"] == self._us_origin(con, execution_id) and a["symbol"] == command.symbol and a["action"] == command.action and a["quantity"] == command.quantity and decimal(a["price"]) == decimal(command.price) and a["settlement_mode"] == command.settlement_mode for a in aggregates), "JOURNAL_FILL_EVIDENCE_MISMATCH")
                else:
                    require(sum(f["quantity"] for f in fills) == state.cumulative_filled, "JOURNAL_FILL_MISMATCH")
                for fill in fills:
                    observations = [observation_from(json.loads(o[0])) for o in con.execute(
                        "SELECT payload FROM observations WHERE broker_key=?", (fill["broker_key"],))]
                    require(any(o.kind == "DEAL" and not o.order_sequence_only and o.fill_key == fill["fill_id"]
                        and o.quantity * command.shares_per_unit == fill["quantity"]
                        and decimal(o.price) == decimal(fill["price"]) and o.source_time == fill["source_time"]
                        for o in observations), "JOURNAL_FILL_EVIDENCE_MISMATCH")
        with self._workflow_lock:
            self._publish_workflow((through, workflow_reviews, workflow_strategies))
        return True

    @staticmethod
    def _exit_records(con):
        return [(r["kind"], r["occurred_at"], json.loads(r["payload"])) for r in con.execute(
            "SELECT kind,occurred_at,payload FROM journal WHERE kind LIKE 'EXIT_PLAN_%' ORDER BY seq")]

    def _exit_plans(self, con):
        return replay_exit_plans(self._exit_records(con))

    def _exit_plan_append(self, con, kind, plan_id, extra):
        self._append(con, kind, None, {"version": EXIT_PLAN_VERSION, "plan_id": plan_id, **extra})
        self._exit_plans(con)

    def _exit_terminal_proven(self, con, order):
        if order["state"] not in {"FILLED", "CANCELLED"}:
            return False
        proof = con.execute("SELECT seq,payload FROM journal WHERE kind='CORROBORATED_SNAPSHOT' AND execution_id=? ORDER BY seq DESC LIMIT 1",
                            (order["execution_id"],)).fetchone()
        latest = con.execute("SELECT max(seq) FROM journal WHERE kind='ORDER_REDUCED' AND execution_id=?",
                             (order["execution_id"],)).fetchone()[0]
        return bool(proof and (latest is None or latest <= proof["seq"])
            and json.loads(proof["payload"])["filled_shares"] == order["filled_shares"]
            and json.loads(proof["payload"])["broker_order_id"] == order["broker_order_id"])

    @staticmethod
    def _rollover_fill_gap(con, command, broker_id, filled, *, before=None):
        """Only affirmative, order-scoped evidence can contradict the durable fill sum.

        Session caches can be empty after login. Never infer a missing fill from
        that absence, or a broker cancellation from the end of a ROD day.
        """
        if not broker_id:
            return "ROD_SUBMIT_IDENTITY_UNRESOLVED"
        key = BrokerKey(command.account_id, command.trade_date, broker_id)
        historical = before is not None
        if before is None:
            before = con.execute("SELECT coalesce(max(seq),0)+1 FROM journal").fetchone()[0]
        applied = {json.loads(row[0])["event_id"] for row in con.execute(
            "SELECT payload FROM journal WHERE execution_id=? AND kind='OBSERVATION_APPLIED' AND seq<?",
            (command.execution_id, before)
        )} if historical else None
        unit = command.shares_per_unit
        echoes, matched = {}, set()
        for row in con.execute(
            "SELECT o.event_id,o.payload,a.execution_id,j.seq FROM observations o LEFT JOIN applied a USING(event_id) "
            "JOIN journal j ON j.event_key='broker-' || o.event_id WHERE o.broker_key=? AND j.seq<?",
            (key.identity, before)
        ):
            item = observation_from(json.loads(row["payload"]))
            # Native sequence-only echoes have no OBSERVATION_APPLIED event.
            resolved = (item.order_sequence_only or row["event_id"] in applied
                        if historical else row["execution_id"] == command.execution_id)
            if not resolved or (item.symbol, item.action, item.condition, item.lot) != (
                    command.symbol, command.action, command.condition, command.lot):
                return "ROD_OBSERVATION_UNRESOLVED"
            if item.kind == "DEAL" and item.quantity:
                if item.order_sequence_only:
                    signature = deal_echo_key(item)
                    echoes[signature] = max(echoes.get(signature, 0), row["seq"] or 0)
                elif item.market_fill_id:
                    matched.add(deal_echo_key(item))

        # A positive cumulative above known fills survives empty later reads.
        # Only the dated Deal path may increase the ledger's filled quantity.
        high = con.execute(
            "SELECT max(json_extract(payload,'$.cumulative')) FROM journal "
            "WHERE execution_id=? AND kind='RECONCILIATION_SNAPSHOT' AND seq<?", (command.execution_id, before)
        ).fetchone()[0]
        if high is not None and high * unit > filled:
            return "ROD_CUMULATIVE_EXCEEDS_FILLS"

        missing = echoes.keys() - matched
        if missing:
            # A proof recorded before a late echo cannot cover it. An aggregate
            # never creates shares or an execution ID.
            proof = con.execute(
                "SELECT seq,payload FROM journal WHERE execution_id=? AND kind='CORROBORATED_SNAPSHOT' "
                "AND seq<? ORDER BY seq DESC LIMIT 1", (command.execution_id, before)
            ).fetchone()
            verified = json.loads(proof["payload"]) if proof else {}
            if (verified.get("filled_shares") != filled
                    or sum(e[1] for e in echoes) * unit > filled
                    or any(not echoes[e] or echoes[e] >= proof["seq"]
                           or e[2] > verified["source_time"] for e in missing)):
                return "ROD_FILL_ECHO_UNRESOLVED"
        for row in con.execute(
            "SELECT DISTINCT payload FROM journal WHERE kind='REPORT_ROW_QUARANTINED' "
            "AND json_extract(payload,'$.fields.OrderNo')=? AND seq<?", (key.order_id, before)
        ):
            diagnostic = ReportDiagnostic(**json.loads(row[0]))
            if not diagnostic.may_affect(key):
                continue
            if diagnostic.reason == "UNSUPPORTED_TIF":
                return "ROD_TIF_CONFLICT"
            if diagnostic.source.endswith(".ExecReport"):
                # A repaired, dated MarketNo row may cover the same echo.
                # Never credit quantity directly from quarantined cells.
                f = diagnostic.fields
                try:
                    signature = (f["CNT"], int(f["DealQty"]), f["ReportTime"], decimal(f["Price"]))
                except (KeyError, ValueError, TypeError):
                    return "ROD_DEAL_REPORT_QUARANTINED"
                if (diagnostic.trade_date != key.trade_date or diagnostic.account_matches is not True
                        or f.get("StockID") != command.symbol or signature not in matched):
                    return "ROD_DEAL_REPORT_QUARANTINED"
        return None

    def _rod_released_at_claim(self, con, prior, claim, before, filled):
        # Reconstruct only what the original writer could know. A later bind,
        # fill, conflict or proof cannot change an earlier claim's validity.
        if self.market != "TW" or not rod_expired(prior, claim.trade_date):
            return False
        bound = con.execute(
            "SELECT payload FROM journal WHERE execution_id=? AND kind='BROKER_BOUND' AND seq<?",
            (prior.execution_id, before)
        ).fetchone()
        return bool(bound and not self._rollover_fill_gap(
            con, prior, json.loads(bound[0])["order_id"], filled, before=before
        ))

    @staticmethod
    def _us_total_at(con, execution_id, *, before=2**63-1):
        proof = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='US_ORDER_TOTAL_OBSERVED' "
                            "AND seq<? ORDER BY seq DESC LIMIT 1", (execution_id, before)).fetchone()
        return json.loads(proof[0])["evidence"] if proof else {}

    @staticmethod
    def _us_final_total(total, quantity):
        return bool(total and not total.get("reconciliation_conflict") and (
            total["cancelled"] or total.get("expired") or total.get("rejected") or total["cumulative_filled"] == quantity))

    def _exit_order_status(self, con, execution_id):
        command = self._command(con, execution_id)
        order = self._status(con, execution_id, command=command)
        rejected = order["state"] == "REJECTED" and not order["filled_shares"] and bool(con.execute(
            "SELECT 1 FROM journal WHERE execution_id=? AND kind='SUBMIT_REJECTED'", (execution_id,)).fetchone())
        terminal = self._exit_terminal_proven(con, order)
        result = {**order, "rejection_proven": rejected, "prior_day_terminal_proven": terminal and order["trade_date"] < self.trade_date,
                  "terminal_proven": terminal}
        if self.market == "TW":
            # Native supplies the Taipei civil date. Market evidence separately
            # admits a new order only in its legal trading window.
            today = self.session.current_day()
            tif = getattr(command, "time_in_force", None)
            expired = rod_expired(command, today)
            gap = None
            if expired and order["submit_stage"] != "NOT_SENT" and not rejected:
                gap = self._rollover_fill_gap(con, command, order["broker_order_id"], order["filled_shares"])
            result.update(time_in_force=tif, rod_as_of=today,
                          rod_expired=expired and gap != "ROD_TIF_CONFLICT", rollover_fill_gap=gap)
        elif self.market == "US":
            total = self._us_total_at(con, execution_id)
            if order["state"] == "REJECTED" and not order["reconcile_required"] and total.get("rejected"):
                result["rejection_proven"] = True
            now = self._now()
            day = now.astimezone(US_MARKET_TIMEZONE).date().isoformat()
            release = rod_release_at(command.trade_date) if command.strategy_id else None
            expired = now >= release if release else command.trade_date < day
            minimum = self._us_execution_minimum(con, execution_id)
            final_quantity = (self._us_final_total(total, command.quantity)
                              and total["cumulative_filled"] >= minimum)
            # Expire only the plan's local working remainder. Never synthesize
            # a broker terminal, a fill, a position, or a cancel request.
            local_release = bool(
                expired and release and not final_quantity and total
                and command.time_in_force == "ROD" and command.session_policy == "REGULAR"
                and order["state"] in {"ACCEPTED", "PARTIALLY_FILLED"}
                and order["submit_stage"] == "RETURNED" and not order["cancel_stage"]
                and total.get("action_code") == "0" and total.get("sales_status_code") == "2"
                and total.get("report_date") == command.trade_date
                and total.get("broker_order_id") == order["broker_order_id"]
                and total.get("original_order_id") == order["original_order_id"]
                and not total.get("reconciliation_conflict")
                and minimum <= total["cumulative_filled"] == order["confirmed_filled_shares"])
            gap = None
            if (expired and not (final_quantity or local_release or result["rejection_proven"])
                    and order["submit_stage"] != "NOT_SENT"):
                gap = "US_FINAL_QUANTITY_UNVERIFIED"
            result.update(filled_shares=order["confirmed_filled_shares"], rod_expired=expired,
                          rod_release_at=release.isoformat() if release else None,
                          rod_local_release=local_release, rollover_fill_gap=gap,
                          terminal_proven=final_quantity, prior_day_terminal_proven=final_quantity and command.trade_date < day)
        return result

    def _exit_plan_orders(self, con, projection):
        return {command_from(c["command"]).execution_id:
                self._exit_order_status(con, command_from(c["command"]).execution_id) for c in projection.claims}

    def _exit_plan_output(self, con, projection):
        plan = projection.plan
        orders = self._exit_plan_orders(con, projection)
        legs = [exit_leg_status(projection, leg, orders, self.trade_date) for leg in plan.legs]
        gate, reason = exit_admission(plan, projection.market, self._now(), self.trade_date)
        for leg in legs:
            proof = next((p for p in (projection.market or {}).get("legs", []) if p["leg_id"] == leg["leg_id"]), None)
            leg["price_evidence"] = proof
            if leg["state"] == "ARMED":
                leg["state"] = gate if gate != "ARMED" else "WAITING_VALID_PRICE" if not proof or not proof["legal"] else "ARMED"
        state = projection.state
        if all(leg["state"] == "FILLED" for leg in legs):
            state = "COMPLETED"
        elif state == "ARMED":
            state = next((s for s in ("UNKNOWN", "RECONCILING", "PARTIALLY_FILLED", "SUBMITTED", "CLAIMED",
                "ARMED", "WAITING_VALID_PRICE", "WAITING_SESSION") if any(leg["state"] == s for leg in legs)), gate)
        return {"contract": "omi.exit-plan.v1", "plan": asdict(plan), "digest": plan.digest,
            "revision": projection.revision, "lifecycle": projection.state, "state": state,
            "effects_enabled": self.exit_plan_effects, "reason": reason,
            "consent": "ONE_ARM_FIXED_QUANTITIES_DAILY_ROD", "cost_basis_source": "USER_ASSERTED_NOT_A_FILL",
            "trade_date": self.trade_date, "session_date_matches": self.session.date_matches(),
            "legs": legs, "market_evidence": projection.market,
            "cash_inventory": self._cash_exit_view(con, plan.symbol, exclude_exit_plan_id=plan.plan_id),
            "fill_history_complete": False, "pause_cancels_orders": False,
            "control_receipts": [{"action": "arm" if kind == "EXIT_PLAN_ARMED" else "pause", **payload}
                for kind, payload in list(projection.requests.values())[-16:]]}

    def exit_plan_status(self, plan_id=None):
        require(self._journal is not None, "RUNTIME_NOT_STARTED")
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            plans = self._exit_plans(con)
            if plan_id is not None:
                require(plan_id in plans, "EXIT_PLAN_NOT_FOUND")
                return self._exit_plan_output(con, plans[plan_id])
            return {"contract": "omi.exit-plans.v1", "effects_enabled": self.exit_plan_effects,
                    "plans": [self._exit_plan_output(con, p) for p in plans.values()]}

    @serialized
    def create_exit_plan(self, value):
        require(self.market == "TW", "EXIT_PLAN_MARKET_UNSUPPORTED")
        plan = exit_plan_from(value)
        with self._transaction() as con:
            prior = self._exit_plans(con).get(plan.plan_id)
            if prior:
                require(prior.plan == plan, "EXIT_PLAN_IDEMPOTENCY_CONFLICT")
            else:
                require(len(self._exit_plans(con)) < 128, "EXIT_PLAN_CAPACITY")
                self._exit_plan_append(con, "EXIT_PLAN_CREATED", plan.plan_id, {"plan": asdict(plan)})
        return self.exit_plan_status(plan.plan_id)

    @serialized
    def exit_plan_market(self, plan_id, evidence):
        # Only Backend's fixed cache-only market owner produces this typed IPC
        # message. Public HTTP/MCP callers cannot supply evidence or flags.
        with self._transaction() as con:
            projection = self._exit_plans(con).get(plan_id)
            require(projection is not None, "EXIT_PLAN_NOT_FOUND")
            validate_exit_market(projection.plan, evidence)
            now = self._now()
            require(evidence["trade_date"] == self.trade_date
                and stamp(evidence["evaluated_at"]) <= now < stamp(evidence["valid_until"]),
                "EXIT_MARKET_DATE_OR_TIME_MISMATCH")
            if projection.market != evidence:
                require(projection.market is None or stamp(evidence["evaluated_at"]) >
                        stamp(projection.market["evaluated_at"]), "EXIT_MARKET_REVISION_REVERSED")
                self._exit_plan_append(con, "EXIT_PLAN_MARKET", plan_id, {"evidence": evidence})
        return self.exit_plan_status(plan_id)

    @serialized
    def set_exit_plan_state(self, plan_id, *, arm, request_id, expected_revision, expected_digest):
        identifier(request_id)
        require(type(expected_revision) is int and expected_revision > 0, "STALE_EXIT_PLAN_REVISION")
        require(type(arm) is bool, "INVALID_EXIT_PLAN_ACTION")
        kind = "EXIT_PLAN_ARMED" if arm else "EXIT_PLAN_PAUSED"
        extra = {"request_id": request_id, "expected_revision": expected_revision, "digest": expected_digest}
        # An exact lost-response retry is a readback, including after deployment
        # has disabled effects. No new daily command is dispatched here.
        with self._journal.connection(readonly=True) as con:
            projection = self._exit_plans(con).get(plan_id)
            require(projection is not None, "EXIT_PLAN_NOT_FOUND")
            previous = projection.requests.get(request_id)
            if previous:
                require(previous == (kind, {"version": EXIT_PLAN_VERSION, "plan_id": plan_id, **extra}),
                        "EXIT_PLAN_IDEMPOTENCY_CONFLICT")
                return self._exit_plan_output(con, projection)
        if arm:
            require(self.exit_plan_effects, "EXIT_PLAN_EFFECTS_DISABLED")
            require(self._desired == "ONLINE" and self.session.connected and self.session.date_matches(),
                    "EXIT_PLAN_SESSION_UNAVAILABLE")
            self._refresh_cash_inventory()
        with self._transaction() as con:
            projection = self._exit_plans(con)[plan_id]
            require(projection.revision == expected_revision and projection.plan.digest == expected_digest,
                    "STALE_EXIT_PLAN_REVISION")
            if arm:
                require(projection.state != "CLOSED", "EXIT_PLAN_POSITION_CLOSED")
                require(projection.state != "ARMED", "EXIT_PLAN_ALREADY_ARMED")
                legs = [exit_leg_status(projection, leg, self._exit_plan_orders(con, projection), self.trade_date)
                        for leg in projection.plan.legs]
                require(not any(leg["state"] in {"UNKNOWN", "RECONCILING"} for leg in legs),
                        "EXIT_PLAN_RECONCILIATION_REQUIRED")
                outstanding = sum(max(0, row["quantity"] - row["filled_shares"])
                    for row in self._exit_plan_orders(con, projection).values() if not exit_terminal(row))
                needed = sum(leg["remaining_shares"] for leg in legs) - outstanding
                capacity = self._cash_exit_view(con, projection.plan.symbol, exclude_exit_plan_id=plan_id)
                require(needed > 0 and capacity["executable_quantity"] >= needed, "EXIT_PLAN_INVENTORY_WAIT")
            self._exit_plan_append(con, kind, plan_id, extra)
        return self.exit_plan_status(plan_id)

    def _exit_plan_reservations(self, con, symbol, excluded, *, plans=None):
        reserved = 0
        if plans is None:
            plans = self._exit_plans(con)
        for pid, projection in plans.items():
            if pid == excluded or projection.state != "ARMED" or projection.plan.symbol != symbol:
                continue
            orders = self._exit_plan_orders(con, projection)
            filled = sum(row["filled_shares"] for row in orders.values())
            occupied = sum(row["quantity"] - row["filled_shares"] for row in orders.values() if not exit_terminal(row))
            # Existing order reservations already cover occupied quantities.
            reserved += max(0, projection.plan.quantity - filled - occupied)
        return reserved

    def _exit_plan_for_order(self, con, execution_id):
        row = con.execute("SELECT payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?",
                          (execution_id,)).fetchone()
        return json.loads(row[0]).get("exit_plan_id") if row else None

    @serialized
    def coordinate_exit_plans(self):
        if not self.exit_plan_effects or self.market != "TW" or self._desired != "ONLINE":
            return {"status": "DISABLED", "submitted": 0}
        if not self.session.connected or not self.session.date_matches():
            return {"status": "WAITING_SESSION", "submitted": 0}
        with self._journal.connection(readonly=True) as con:
            active = [p for p in self._exit_plans(con).values() if p.state == "ARMED"]
        if not active:
            return {"status": "IDLE", "submitted": 0}
        # Bounded broker evidence read under the existing operation/session lane.
        # Reading cannot turn a prior claim into permission to re-send it.
        if any(p.claims for p in active):
            if self.query()["status"] != "AVAILABLE":
                return {"status": "RECONCILING", "submitted": 0}
        self._refresh_cash_inventory()
        commands, excess = [], []
        with self._transaction() as con:
            for pid, projection in self._exit_plans(con).items():
                if projection.state != "ARMED" or exit_admission(projection.plan, projection.market,
                        self._now(), self.trade_date)[0] != "ARMED":
                    continue
                for leg in projection.plan.legs:
                    state = exit_leg_status(projection, leg, self._exit_plan_orders(con, projection), self.trade_date)
                    # A late dated fill can shrink a leg after renewal. Keep
                    # the current reservation through the ordinary cancel proof.
                    working = [o for o in state["orders"] if o["trade_date"] == self.trade_date and not exit_terminal(o)]
                    if (any(o.get("rod_expired") for o in state["orders"]) and
                            sum(o["quantity"] - o["filled_shares"] for o in working) > state["remaining_shares"]):
                        excess.extend(self._command(con, o["execution_id"]) for o in working)
                    proof = next(p for p in projection.market["legs"] if p["leg_id"] == leg.leg_id)
                    if not state["claimable"] or not proof["legal"]:
                        continue
                    quantity = state["remaining_shares"]
                    capacity = self._cash_exit_view(con, projection.plan.symbol, exclude_exit_plan_id=pid)
                    if capacity["executable_quantity"] < quantity:
                        continue  # Never resize or merge a fixed-share leg.
                    command = exit_daily_command(projection.plan, leg, quantity, self.account_id, self.trade_date,
                        sum(o["trade_date"] == self.trade_date for o in state["orders"]))
                    require(self._claim_command(con, command, {"exit_plan_id": pid}), "EXIT_PLAN_CLAIM_CONFLICT")
                    self._exit_plan_append(con, "EXIT_PLAN_CLAIMED", pid, {"revision": projection.revision,
                        "leg_id": leg.leg_id, "command": command_payload(command),
                        "market_digest": digest(projection.market)})
                    commands.append(command)
            self._fault("before_exit_plan_claim_commit")
        for command in excess:
            self._cancel_owned_residual(command)
        for command in commands:
            self._dispatch_claimed(command, cash_guard=True)
        return {"status": "EVALUATED", "submitted": len(commands)}

    def _verify_exit_plans(self, con):
        projections = self._exit_plans(con)
        claimed = {}
        for row in con.execute("SELECT seq,payload FROM journal WHERE kind='EXIT_PLAN_CLAIMED' ORDER BY seq"):
            payload = json.loads(row["payload"])
            command = command_from(payload["command"])
            eid = command.execution_id
            engine = con.execute("SELECT seq,payload FROM journal WHERE kind='SUBMIT_CLAIMED' AND execution_id=?", (eid,)).fetchone()
            require(engine is not None and engine["seq"] < row["seq"]
                and json.loads(engine["payload"]).get("exit_plan_id") == payload["plan_id"]
                and self._command(con, eid) == command, "EXIT_PLAN_ENGINE_CLAIM_MISMATCH")
            # Validate residual using broker facts that existed BEFORE this claim.
            prior_filled = 0
            for old_id, old in claimed.items():
                if (old["plan_id"], old["leg_id"]) != (payload["plan_id"], payload["leg_id"]):
                    continue
                reduced = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='ORDER_REDUCED' AND seq<? ORDER BY seq",
                                      (old_id, engine["seq"])).fetchall()
                initial = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='SUBMIT_CLAIMED'", (old_id,)).fetchone()
                state = state_from(json.loads(initial[0])["initial_state"])
                for record in reduced:
                    for event in state_from({**json.loads(state_payload(state)), "events": json.loads(record[0])["events"]}).events:
                        state = reduce_order(state, event, event.occurred_at)[0]
                not_sent = con.execute("SELECT 1 FROM journal WHERE execution_id=? AND kind='SUBMIT_NOT_SENT' AND seq<?", (old_id, engine["seq"])).fetchone()
                proof = con.execute("SELECT payload FROM journal WHERE execution_id=? AND kind='CORROBORATED_SNAPSHOT' AND seq<? ORDER BY seq DESC LIMIT 1", (old_id, engine["seq"])).fetchone()
                terminal = (state.state in {OrderStatus.CANCELLED, OrderStatus.FILLED} and proof is not None
                            and json.loads(proof[0])["filled_shares"] == state.cumulative_filled)
                require(not_sent or terminal or self._rod_released_at_claim(
                    con, command_from(old["command"]), command, engine["seq"], state.cumulative_filled
                ), "EXIT_PLAN_PRIOR_TERMINAL_UNPROVEN")
                prior_filled += state.cumulative_filled
            leg = next(leg for leg in projections[payload["plan_id"]].plan.legs if leg.leg_id == payload["leg_id"])
            require(command.quantity == leg.quantity - prior_filled, "EXIT_PLAN_RESIDUAL_MISMATCH")
            claimed[eid] = payload
        for row in con.execute("SELECT execution_id,payload FROM journal WHERE kind='SUBMIT_CLAIMED'"):
            payload = json.loads(row["payload"])
            if payload.get("exit_plan_id") is not None:
                require(row["execution_id"] in claimed, "EXIT_PLAN_ENGINE_CLAIM_MISMATCH")
