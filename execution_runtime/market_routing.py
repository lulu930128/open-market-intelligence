"""Resolve an existing control request to exactly one Native market owner.

No SDK, login, Journal writes, request replay or cross-market call fan-out.
An old caller lacking a market may name an immutable local identity. Resolve
that identity from the source Journals, never by probing another sender after
a failed or unknown operation.
"""
from contextlib import closing
from functools import cache
from pathlib import Path
import sqlite3

from execution.contracts import ExecutionRejected
from execution.validation import identifier, require
from .cli import json_value, parser
from .review import draft_from
from .storage import APPLICATION_ID, SCHEMA_VERSION
from .us_contracts import UsCommand

_parser = cache(parser)


_DESK = {"desk-stage-executions", "desk-order", "desk-cancel", "desk-protection", "desk-protection-draft"}
_TW = {"trade-market", "protection-catalog", "protection-market",
       "desk-statement", "strategy-management", "strategy-manage-daily", "exit-plan-create",
       "exit-plan-list", "exit-plan-status", "exit-plan-market", "exit-plan-arm",
       "exit-plan-pause", "exit-plan-evaluate"}
_US = {"us-probe", "us-order", "us-status", "us-cancel", "us-quote-observe"}
_LOOKUP = {
    "execution": ("SELECT 1 FROM orders WHERE execution_id=?", "UNKNOWN_EXECUTION"),
    "review": ("SELECT 1 FROM journal WHERE kind='REVIEW_DRAFTED' "
               "AND json_extract(payload,'$.review_id')=? LIMIT 1", "REVIEW_NOT_FOUND"),
    "strategy": ("SELECT 1 FROM journal WHERE kind='STRATEGY_CREATED' "
                 "AND json_extract(payload,'$.strategy_id')=? LIMIT 1", "STRATEGY_NOT_FOUND"),
}


def _market(value):
    require(value in ("TW", "US"), "INVALID_MARKET")
    return value


def _find_market(kind, identity, state_path, simulation):
    """Only for unscoped legacy identities. Never connect to a market worker here."""
    identifier(identity)
    sql, missing = _LOOKUP[kind]
    found = []
    stem = "simulation" if simulation else "production"
    # Disabling a worker does not erase its history or disambiguate an ID.
    for market in (("TW",) if simulation else ("TW", "US")):
        path = Path(state_path) / (stem + (".us.sqlite" if market == "US" else ".sqlite"))
        try:
            path.stat()
        except FileNotFoundError:
            continue  # never create an absent Journal
        # Match Journal.connection's normal SQLite busy handling. A callback
        # can still be committing when the submitting client asks by ID.
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
            con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN")
            require(con.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
                    and con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION,
                    "MARKET_JOURNAL_IDENTITY_UNVERIFIED")
            scope = con.execute("SELECT value FROM metadata WHERE key='scope'").fetchone()
            if market == "US":
                require(scope is not None and json_value(scope[0]) == {
                    "market": "US", "environment": "SIMULATION" if simulation else "PRODUCTION"},
                        "MARKET_JOURNAL_IDENTITY_UNVERIFIED")
            else:
                require(scope is None, "MARKET_JOURNAL_IDENTITY_UNVERIFIED")
            if con.execute(sql, (identity,)).fetchone():
                found.append(market)
    require(found, missing)
    require(len(found) == 1, "AMBIGUOUS_MARKET_IDENTITY")
    return found[0]


def _command(request, selected, lookup):
    body = request.get("request")
    require(set(request) == {"operation", "request"} and type(body) is dict and set(body) == {"id", "argv"},
            "INVALID_PROTOCOL_REQUEST")
    identifier(body["id"])
    argv = body["argv"]
    require(type(argv) is list and argv and all(type(v) is str for v in argv), "INVALID_PROTOCOL_ARGV")
    require(not any(v in ("--help", "-h") for v in argv), "HELP_USE_ENTRYPOINT")
    args = _parser().parse_args(argv)
    name = args.route
    if name in _DESK:
        market = args.market
        if market is None:  # Legacy desk-order may contain only the execution ID.
            market = selected or lookup("execution", args.execution_id)
            request = {**request, "request": {**body, "argv": [*argv, "--market", market]}}
    elif name in {"trade-status", "trade-change"}:
        market = selected or "TW"
    elif name in _TW:
        market = "TW"
    elif name == "desk-submit":
        order = json_value(args.order_json)
        require(type(order) is dict, "INVALID_DESK_ORDER")
        market = _market(order.get("market", "TW"))
    elif name in {"draft", "candidate-prepare", "revise"}:
        # Use the same versioned codec as the receiver. US v2 may omit
        # default-valued fields (including market); old TW v1 has no discriminator.
        draft = draft_from(json_value(args.draft_json))
        market = "US" if isinstance(draft.command, UsCommand) else "TW"
    elif name == "cancel":
        market = selected or lookup("execution", args.execution_id)
    elif name in {"preview", "reject", "confirm", "status"}:
        market = selected or lookup("review", args.review_id)
    elif name == "strategy-create":
        market = selected or lookup("review", args.identity)
    elif name in {"strategy-status", "strategy-revise", "strategy-exit", "strategy-price"}:
        market = selected or lookup("strategy", args.identity)
    else:
        require(name in {"list", "query"}, "INVALID_CONTROL_REQUEST")
        market = selected or "TW"
    return market, request


def route(request, call, markets, *, state_path, simulation):
    """Return the original wire envelope. Forward once, without changing IDs."""
    try:
        require(type(request) is dict, "INVALID_CONTROL_REQUEST")
        selected = _market(request["market"]) if "market" in request else None
        request = {k: v for k, v in request.items() if k != "market"}
        operation = request.get("operation")
        require(type(operation) is str, "INVALID_CONTROL_REQUEST")
        if operation == "command":
            def lookup(kind, identity):
                return _find_market(kind, identity, state_path, simulation)
            market, request = _command(request, selected, lookup)
        elif operation in _US:
            market = "US"
        elif operation in {"inventory-refresh", "inventory-snapshot"}:
            market = "TW"
        else:
            require(operation in {"readback", "query", "reconnect"}, "INVALID_CONTROL_REQUEST")
            market = selected or "TW"
        require(selected is None or market == selected, "COMMAND_MARKET_MISMATCH")
        require(market in markets, "US_ACCOUNT_UNAVAILABLE" if market == "US" else "TW_ACCOUNT_UNAVAILABLE")
    except (sqlite3.Error, OSError):
        return {"ok": False, "code": "MARKET_JOURNAL_LOOKUP_UNAVAILABLE", "error_type": "OSError",
                "retry_policy": "CHECK_STATUS_DO_NOT_RESEND"}
    except (ValueError, ExecutionRejected) as exc:
        return {"ok": False, "code": getattr(exc, "code", "INVALID_CONTROL_REQUEST"), "error_type": "ExecutionRejected",
                "retry_policy": "CHECK_STATUS_DO_NOT_RESEND"}
    # The gateway owns transport uncertainty. Nothing catches an unknown result
    # to dispatch a second attempt, even to the same market.
    return call(market, request)
