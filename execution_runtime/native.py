"""Explicit, OMI-local SDK login factory. Importing this module performs no IO.

Only the dedicated headless process calls this factory. The returned binding is
transferred to KgiSessionOwner; this module has no order or journal operations.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import os
import struct
import sys
from threading import Event

from execution.validation import require
from execution.contracts import ExecutionRejected
from .contracts import SessionRecoveryRequired, SessionTransportError
from .kgi import SessionBinding
from .storage import OwnerLease
from .us_contracts import UsAccountBinding


def taipei_day():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def us_submission_day():
    # Local journal scope only. Never presented as the broker's business date.
    return datetime.now(timezone.utc).date().isoformat()


def _setting(environment, name):
    # Match the existing OMI bridge's outer whitespace/quote normalization.
    return str(environment.get(name) or "").strip().strip('"').strip("'")


def deployment_modes(environment=None):
    """Parse deployment flags without loading credentials or selecting an account."""
    env = os.environ if environment is None else environment
    on = {"true", "1", "yes", "on"}
    valid = on | {"false", "0", "no", "off"}
    mode = _setting(env, "KGI_SUPERPY_SIMULATION").lower()
    require(mode in valid, "KGI_SIMULATION_MUST_BE_EXPLICIT")
    simulation = mode in on
    us = _setting(env, "KGI_SUPERPY_US_ENABLED").lower() or ("false" if simulation else "true")
    require(us in valid, "INVALID_US_ENABLE_SETTING")
    require(not simulation or us not in on, "US_SIMULATION_UNAVAILABLE")
    return simulation, us in on


@dataclass(frozen=True)
class NativeSettings:
    simulation: bool
    person_id: str = field(repr=False)
    password: str = field(repr=False)
    account: str = field(default="", repr=False)
    us_enabled: bool = False
    us_account: str = field(default="", repr=False)

    def __post_init__(self):
        require(type(self.us_enabled) is bool, "INVALID_US_ENABLE_SETTING")
        require(not self.us_enabled or not self.simulation, "US_SIMULATION_UNAVAILABLE")

    @classmethod
    def from_environment(cls, environment=None, *, market=None):
        # No dotenv/file/other-project fallback. Called only after explicit connect.
        env = os.environ if environment is None else environment
        require(market in {None, "TW", "US"}, "UNSUPPORTED_ACCOUNT_MARKET")
        simulation, us_enabled = deployment_modes(env)
        person = _setting(env, "KGI_SUPERPY_PERSON_ID")
        password = _setting(env, "KGI_SUPERPY_PASSWORD")
        require(bool(person and password), "KGI_CREDENTIALS_MISSING")
        require(market != "US" or us_enabled, "US_DISABLED")
        return cls(simulation, person, password,
                   _setting(env, "KGI_SUPERPY_TW_ACCOUNT") if market != "US" else "", us_enabled,
                   _setting(env, "KGI_SUPERPY_US_ACCOUNT") if market != "TW" else "")


def select_account(accounts, configured, *, market="TW"):
    """Same selection semantics as OMI's quote/holdings bridge, without importing it."""
    require(type(accounts) is list, "KGI_ACCOUNT_DISCOVERY_INVALID")
    require(market in {"TW", "US"}, "UNSUPPORTED_ACCOUNT_MARKET")
    flag = "證券" if market == "TW" else "複委託"
    candidates = list(dict.fromkeys(
        str(item.get("account") or "").strip() for item in accounts
        if isinstance(item, dict) and flag in str(item.get("account_flag") or "")
        and str(item.get("account") or "").strip()))
    if configured:
        require(configured in candidates, "KGI_CONFIGURED_ACCOUNT_UNAVAILABLE")
        return configured
    require(bool(candidates), "KGI_ACCOUNT_UNAVAILABLE")
    require(len(candidates) == 1, "KGI_ACCOUNT_SELECTION_REQUIRED")
    return candidates[0]


def load_sdk():
    require(sys.platform == "win32" and sys.version_info[:2] == (3, 12)
            and struct.calcsize("P") == 8, "KGI_REQUIRES_WINDOWS_PY312_X64")
    # The only native import owner. No login, credentials or session at import.
    import kgisuperpy
    return kgisuperpy


def close_api(api):
    logout = getattr(api, "logout", None)
    if not callable(logout):
        # SDK 2.1.0 initializes quote/data before trading login completes. Its
        # public alias is installed only after login, but _logout also stops
        # the quote worker and clears the partial facade. Raw trading Logout
        # alone is not sufficient when that worker already exists.
        logout = getattr(api, "_logout", None)
    if not callable(logout):
        require(not hasattr(api, "_Q"), "KGI_SESSION_CLOSE_UNVERIFIED")
        logout = getattr(getattr(api, "_ObjOrder", None), "Logout", None)
    require(callable(logout), "KGI_SESSION_CLOSE_UNVERIFIED")
    logout()


class NativeSessionFactory:
    def __init__(self, settings, *, owner_lease, sdk_loader=load_sdk, current_day=taipei_day, market=None):
        require(type(owner_lease) is OwnerLease and owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
        require(market in {None, "TW", "US"}, "UNSUPPORTED_ACCOUNT_MARKET")
        require(market != "US" or (not settings.simulation and settings.us_enabled), "US_DISABLED")
        self.market = market
        self._owner_lease = owner_lease
        self.settings = settings
        self._sdk_loader = sdk_loader
        self.current_day = current_day
        self.trade_date = current_day()
        self._prepared = None
        self._selected_account = None
        self._selected_us_account = None
        self._us_requested = False
        self._failed = False
        self._window_recovery_code = None
        self._unknown_recovery_used = False
        self._unknown_recovery_pending = False

    def reassess_blocked(self, code):
        """Called only by the existing owner, once in a later connection window.

        A positive login flag and completed facade cleanup can qualify an
        incomplete interface for another attempt. Unknown login never acquires
        this window-reset permission; _connect owns its separate one-shot retry.
        Constructor unknown, rejection and unverified cleanup stay fatal.
        """
        require(self._owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
        if self._prepared is not None:
            return False
        if self._failed:
            if code != self._window_recovery_code or self._window_recovery_code is None:
                return False
            self._failed = False
            self._window_recovery_code = None
            return True
        return code in {"SESSION_DISCONNECTED", "SESSION_NOT_STARTED",
                        "KGI_CONNECT_FAILED", "KGI_CONNECT_TIMEOUT"}

    def prepare(self):
        """Discover account once under the process lease, then hand off this session."""
        require(self._prepared is None and self._selected_account is None, "KGI_ALREADY_PREPARED")
        self._prepared = self._connect()
        return self._prepared

    def __call__(self):
        if self._prepared is not None:
            binding, self._prepared = self._prepared, None
            return binding
        return self._connect()

    def close_unclaimed(self):
        if self._prepared is not None:
            close_api(self._prepared.api)
            self._prepared = None

    def _bind_us(self, api, sdk, accounts):
        us_account = select_account(accounts, self.settings.us_account, market="US")
        # The SDK's set_SubAccount indexes all discovered rows by account, so
        # duplicate short accounts with different branches are ambiguous.
        brokers = {r.get("broker_id") for r in accounts if isinstance(r, dict) and r.get("account") == us_account}
        require(len(brokers) == 1, "KGI_US_ACCOUNT_BINDING_AMBIGUOUS")
        broker_id = next(iter(brokers))
        customer = broker_id + us_account if isinstance(broker_id, str) and broker_id else None
        require(self._selected_us_account in {None, us_account}, "KGI_US_RECONNECT_ACCOUNT_CHANGED")
        require(callable(getattr(api, "set_SubAccount", None)), "KGI_US_INTERFACE_UNAVAILABLE")
        api.set_SubAccount(us_account)
        sub, sub_account = getattr(api, "SubOrder", None), getattr(api, "SubAccount", None)
        require(all(callable(getattr(sub, name, None)) for name in
                    ("set_event", "create_order", "get_trades", "cancel_order", "contract"))
                and all(callable(getattr(sub_account, name, None)) for name in ("OrderReport", "ExecReport"))
                and all(hasattr(getattr(sdk, "Currency", None), name) for name in ("TWD", "MUT")),
                "KGI_US_INTERFACE_UNAVAILABLE")
        self._selected_us_account = us_account
        return UsAccountBinding(us_account, "PRODUCTION", report_customer_id=customer)

    def prepare_us_probe(self, binding):
        """Explicit read-only discovery inside the existing owner's SDK lane.

        No second login, settings change, effect admission or journal creation.
        Probe-only binding is not an operational US context and does not change
        the TW date-rollover policy.
        """
        require(self._owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
        require(not self.settings.simulation and binding.native_session, "US_PROBE_REQUIRES_NATIVE_PRODUCTION")
        require(self.market != "TW", "COMMAND_MARKET_MISMATCH")
        require(binding.account_id == self._selected_account, "SESSION_BINDING_MISMATCH")
        return self._bind_us(binding.api, binding.sdk, binding.api.show_account())

    def prepare_us_execution(self, binding, probe_context=None):
        """Bind the requested manual market on the existing production login."""
        require(self._owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
        require(not self.settings.simulation and binding.native_session, "US_SIMULATION_UNAVAILABLE")
        require(self.market != "TW", "COMMAND_MARKET_MISMATCH")
        require(binding.account_id == self._selected_account, "SESSION_BINDING_MISMATCH")
        context = probe_context or self._bind_us(binding.api, binding.sdk, binding.api.show_account())
        require(context.account_id == self._selected_us_account, "SESSION_BINDING_MISMATCH")
        self._us_requested = True
        return replace(context, trade_date=us_submission_day(), current_day=us_submission_day)

    def _connect(self):
        require(self._owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
        require(not self._failed, "KGI_FACTORY_FAILED_NO_RETRY")
        retrying_unknown = self._unknown_recovery_pending
        self._unknown_recovery_pending = False
        # A new binding gets today's TW date; existing intents keep their date.
        self.trade_date = self.current_day()
        api = None
        login_entered = False
        known_incomplete_login = False
        self._window_recovery_code = None
        try:
            sdk = self._sdk_loader()
            login_entered = True
            api = sdk.login(self.settings.person_id, self.settings.password, self.settings.simulation)
            if not all(callable(getattr(api, name, None)) for name in
                       ("show_account", "set_SubAccount" if self.market == "US" else "set_Account",
                        "logout", "set_disconnect_cb")):
                # SDK 2.1.0 CA._login returns a partial facade when Connect fails
                # before Login. Exact tri-state flags distinguish this from an
                # auth rejection or an unknown login response. Missing/malformed
                # fields fail closed; never infer transient from exception text.
                owner = getattr(api, "_ObjOrder", None)
                missing = object()
                connected = getattr(owner, "FIsConnected", missing)
                logged_on = getattr(owner, "FIsLogon", missing)
                known_incomplete_login = connected is True and logged_on is True
                if logged_on is False:
                    raise ExecutionRejected("KGI_LOGIN_REJECTED")
                if logged_on is None:
                    if connected is False:
                        raise SessionTransportError("KGI_CONNECT_FAILED")
                    if connected is None:
                        raise SessionTransportError("KGI_CONNECT_TIMEOUT")
                    if connected is True:
                        raise ExecutionRejected("KGI_LOGIN_RESPONSE_UNKNOWN")
                raise ExecutionRejected("KGI_LOGIN_INCOMPLETE")
            # The SDK owns the connection before account discovery/subscription.
            # Install one session-scoped latch now and hand that same latch off.
            disconnect_latch = Event()
            api.set_disconnect_cb(disconnect_latch.set)
            if getattr(getattr(api, "_ObjOrder", None), "FIsConnected", None) is False:
                disconnect_latch.set()  # Disconnect before registration.
            if disconnect_latch.is_set():
                raise SessionTransportError("KGI_CONNECT_FAILED")
            accounts = api.show_account()
            if self.market == "US":
                # SDK login initializes its shared facade; set_SubAccount only
                # needs a discovered sub-account. Do not bind or query TW.
                us = self._bind_us(api, sdk, accounts)
                us = replace(us, trade_date=self.trade_date, current_day=self.current_day)
                self._selected_account = us.account_id
                if disconnect_latch.is_set():
                    raise SessionTransportError("KGI_CONNECT_FAILED")
                return SessionBinding(api, sdk, us.account_id, self.trade_date, self.current_day,
                                      us=us, us_reason=None, native_session=True, disconnect_latch=disconnect_latch)
            selected = select_account(accounts, self.settings.account)
            require(self._selected_account in {None, selected}, "KGI_RECONNECT_ACCOUNT_CHANGED")
            api.set_Account(selected)
            order, account = getattr(api, "Order", None), getattr(api, "Account", None)
            require(all(callable(getattr(order, name, None)) for name in
                        ("set_event", "create_order", "get_trades", "cancel_order"))
                    and callable(getattr(account, "OrderReport", None))
                    and (callable(getattr(order, "ExecReport", None))
                         or callable(getattr(account, "ExecReport", None))), "KGI_ORDER_INTERFACE_UNAVAILABLE")
            for name, members in (("Action", ("Buy", "Sell")), ("TimeInForce", ("ROD",)),
                                  ("OrderCond", ("CASH",)), ("OddLot", ("Odd", "Common"))):
                require(all(hasattr(getattr(sdk, name, None), member) for member in members),
                        "KGI_CONSTANTS_UNAVAILABLE")
            self._selected_account = selected
            us, us_reason = None, "US_DISABLED"
            if self.market is None and (self.settings.us_enabled or self._us_requested):
                try:
                    us = self._bind_us(api, sdk, accounts)
                    us = replace(us, trade_date=us_submission_day(), current_day=us_submission_day)
                    us_reason = None
                except Exception as exc:
                    us_reason = exc.code if isinstance(exc, ExecutionRejected) else "KGI_US_BINDING_FAILED"
            if disconnect_latch.is_set():
                raise SessionTransportError("KGI_CONNECT_FAILED")
            return SessionBinding(api, sdk, selected, self.trade_date, self.current_day,
                                  cash_inventory_required=True, us=us, us_reason=us_reason, native_session=True,
                                  disconnect_latch=disconnect_latch)
        except BaseException as exc:
            # Unknown login is a separate classification, never a transport
            # error. Its single recovery attempt fails closed on any failure.
            unknown = isinstance(exc, ExecutionRejected) and exc.code == "KGI_LOGIN_RESPONSE_UNKNOWN"
            self._failed = retrying_unknown or not isinstance(exc, (TimeoutError, ConnectionError))
            if login_entered and api is None:
                # SDK login is a constructor: an exception can leave native
                # resources alive without returning an object we can close.
                self._failed = True
                raise ExecutionRejected("KGI_LOGIN_OUTCOME_UNKNOWN") from None
            if api is not None:
                try:
                    old_order = getattr(api, "_ObjOrder", None) if unknown else None
                    close_api(api)
                    if unknown:
                        # SDK 2.1.0 _logout stops quote APIs and clears these
                        # facade references. A no-op/raw Logout is not proof.
                        require(not hasattr(api, "_ObjOrder") and not hasattr(api, "_Q")
                                and getattr(old_order, "FIsConnected", None) is False,
                                "KGI_SESSION_CLOSE_UNVERIFIED")
                except BaseException:
                    self._failed = True
                    raise ExecutionRejected("KGI_SESSION_CLOSE_UNVERIFIED") from None
                if unknown and not self._unknown_recovery_used:
                    require(self._owner_lease.held, "KGI_OWNER_LEASE_REQUIRED")
                    self._unknown_recovery_used = True  # Never reset on window rollover.
                    self._unknown_recovery_pending = True
                    self._failed = False
                    raise SessionRecoveryRequired() from None
                if (not retrying_unknown and known_incomplete_login and isinstance(exc, ExecutionRejected)
                        and exc.code == "KGI_LOGIN_INCOMPLETE"):
                    self._window_recovery_code = exc.code
            if retrying_unknown and not isinstance(exc, ExecutionRejected):
                raise ExecutionRejected(exc.code if isinstance(exc, SessionTransportError)
                                        else "KGI_UNKNOWN_RECOVERY_FAILED") from None
            raise


def market_runtime(settings, market, state_path, lease, *, strategy_effects, exit_plan_effects, startup_id,
                   sdk_loader=None, current_day=None, clock=None, connection_windows=None):
    """Single-market production composition. Construction never logs in."""
    from pathlib import Path
    from .runtime import ExecutionRuntime
    require(market in {"TW", "US"}, "UNSUPPORTED_ACCOUNT_MARKET")
    factory = NativeSessionFactory(settings, owner_lease=lease, market=market,
        sdk_loader=sdk_loader or load_sdk, current_day=current_day or (taipei_day if market == "TW" else us_submission_day))
    filename = "production.us.sqlite" if market == "US" else "simulation.sqlite" if settings.simulation else "production.sqlite"
    runtime = ExecutionRuntime(Path(state_path) / filename, account_id=None, trade_date=factory.current_day(),
        session_factory=factory, market=market, startup_id=startup_id, native_prices=True,
        clock=clock, connection_windows=connection_windows, strategy_effects=strategy_effects if market == "TW" else False,
        exit_plan_effects=exit_plan_effects if market == "TW" else False)
    return runtime, factory
