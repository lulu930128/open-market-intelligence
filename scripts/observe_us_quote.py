"""One scheduled sample through the running Native owner. Never retries a dispatched observation."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time

from execution_runtime.control import request_control
from execution_runtime.ipc import ROOT
from execution_runtime.runtime import ExecutionRuntime, replay, replay_strategies
from execution_runtime.service import replace_receipt


def now():
    return datetime.now(timezone.utc)


def ledger():
    result = {}
    occupied = set()
    for market, filename in (("TW", "production.sqlite"), ("US", "production.us.sqlite")):
        path = ROOT / "data" / "execution-runtime" / filename
        db = None
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            strategies = replay_strategies(ExecutionRuntime._strategy_records(db),
                                          replay(ExecutionRuntime._review_records(db)))
            enabled = [s for s in strategies.values() if s.rules.enabled]
            if market == "US":
                occupied.update(s.entry.symbol for s in enabled)
            result[market] = dict(strategies=len(strategies), individually_enabled=len(enabled),
                                  orders=db.execute("SELECT count(*) FROM orders").fetchone()[0],
                                  fills=db.execute("SELECT count(*) FROM fills").fetchone()[0],
                                  claims=dict(db.execute("SELECT kind,count(*) FROM journal WHERE kind IN "
                                                         "('SUBMIT_CLAIMED','CANCEL_CLAIMED') GROUP BY kind")))
        except (sqlite3.Error, ValueError) as exc:
            if market == "US":
                raise  # The sampled market's own strategy conflict check is required.
            result[market] = {"available": False, "error_type": type(exc).__name__}
        finally:
            if db is not None:
                db.close()
    return result, occupied


def rpc(operation, pid=None, **params):
    response = request_control(dict(operation=operation, market="US", **params), expected_pid=pid,
                               timeout=60 + params.get("seconds", 0))
    if not response["ok"]:
        raise RuntimeError(response["code"])
    return response["result"]


def status():
    s = rpc("status")
    c = s["connection"]
    if not s.get("pid") or s.get("broker_session") == "UNVERIFIED":
        raise RuntimeError(c.get("last_error") or "US_OWNER_UNVERIFIED")
    return dict(pid=s["pid"], gateway_pid=s["gateway_pid"],
                loaded_source=s["loaded_source"], source_matches=s["source_matches"],
                environment=s["environment"], strategy_effects=s["strategy_effects"],
                observed_at=s["observed_at"], actual=c["actual"], desired=c["desired"],
                connected=s["broker_session"] == "CONNECTED", generation=c["session_generation"],
                scheduled_online=c["schedule"]["required_online"], manual_active=c["manual_demand"]["active"],
                manual_expires_at=c["manual_demand"].get("expires_at"), last_error=c["last_error"])


def collect(target, end, seconds, path, only_symbol=None):
    if not target.tzinfo or not end.tzinfo or end <= target or seconds <= 0:
        raise ValueError("INVALID_WINDOW")
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(state="PREPARING", target=target.isoformat(), window_end=end.isoformat(),
                  launched_at=now().isoformat(), seconds=seconds)
    try:
        with path.open("x", encoding="utf-8") as f:
            json.dump(record, f)
    except FileExistsError:
        return 0  # Another invocation owns this receipt, even if its result is unknown.

    def publish():
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record, ensure_ascii=True, indent=2), encoding="utf-8")
        replace_receipt(temp, path)

    try:
        requested = False
        while now() < end:
            s = status()
            record["owner"] = s
            if s["environment"] != "PRODUCTION" or not s["source_matches"] or s["desired"] != "ONLINE":
                raise RuntimeError("OWNER_NOT_CURRENT")
            if s["strategy_effects"]:
                raise RuntimeError("STRATEGY_CONFLICT")
            if not requested and not s["scheduled_online"]:
                rpc("reconnect", s["gateway_pid"], expected_market_pid=s["pid"])
                requested = True
                record["managed_demand_requested"] = True
            if now() >= target and s["connected"] and s["actual"] == "ONLINE":
                break
            publish()
            remaining = (target - now()).total_seconds()
            if remaining > 0 and s["connected"]:
                time.sleep(remaining)
            else:
                time.sleep(min(2, remaining) if remaining > 0 else 2)
        else:
            raise RuntimeError("WINDOW_MISSED")
        record["before"], occupied = ledger()
        candidates = (only_symbol,) if only_symbol else ("NVDA", "AAPL")
        symbol = next((x for x in candidates if x not in occupied), None)
        if not symbol or s["strategy_effects"]:
            raise RuntimeError("STRATEGY_CONFLICT")
        if (end - now()).total_seconds() < seconds:
            raise RuntimeError("WINDOW_MISSED")
        record.update(state="DISPATCHED", symbol=symbol, dispatched_at=now().isoformat())
        publish()
        record["sample"] = rpc("us-quote-observe", s["gateway_pid"], expected_market_pid=s["pid"],
                               symbol=symbol, seconds=seconds)
        record["state"] = "SAMPLED"
        publish()
        record["after"], _ = ledger()
        covered = all(value.get("available", True) for key in ("before", "after") for value in record[key].values())
        record["ledger_counts_unchanged"] = (record["after"] == record["before"]) if covered else None
        record["owner_after"] = status()
        record["state"] = "FINISHED"
    except Exception as exc:
        record["error"] = type(exc).__name__
        if type(exc) is RuntimeError and str(exc).replace("_", "").isalnum() and str(exc).isupper():
            record["reason"] = str(exc)
        record["state"] = {"DISPATCHED": "RESULT_UNKNOWN", "SAMPLED": "POSTCHECK_FAILED"}.get(
            record["state"], "NOT_DISPATCHED")
    finally:
        record["finished_at"] = now().isoformat()
        publish()
    return int(record["state"] != "FINISHED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=datetime.fromisoformat)
    parser.add_argument("end", type=datetime.fromisoformat)
    parser.add_argument("seconds", type=int)
    parser.add_argument("path", type=Path)
    parser.add_argument("--only-symbol", choices=("NVDA", "AAPL"), help="Skip on conflict instead of switching symbols")
    raise SystemExit(collect(**vars(parser.parse_args())))
