"""One local, read-only OMI observation. No retries, broker operations or raw payloads."""
import argparse
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import requests


def fields(row, names):
    return {name: row[name] for name in names.split()}


def catalog(data):
    plans = []
    for plan in data["plans"]:
        if (plan["archived"] and not plan["has_outstanding_orders"] and not plan["protection_enabled"]
                and plan["managed_quantity_upper"] == 0 and plan["managed_quantity"] == 0):
            continue
        # A completed Taiwan plan may still be ARMED in the journal. Preserve
        # the execution owner's classification even during an inventory outage.
        plans.append(dict(symbol=plan["plan"]["symbol"], history_only=plan.get("history_only"),
            entry_state=plan.get("entry_state"), **fields(plan,
            "state archived entry_filled managed_quantity managed_quantity_upper protection_enabled protection_ready "
            "tp_working_quantity stop_monitoring_ready stop_triggered has_outstanding_orders reasons")))
    positions = [row for row in data["positions"] if not row["retired"] or row["broker_reported_quantity"]]
    return {
        "plans": plans,
        "position_states": Counter(row["state"] for row in positions),
        "unknown_quantity_records": sum(row["broker_reported_quantity"] is None for row in positions),
        "observed": [dict(**fields(row, "symbol position_type broker_reported_quantity managed_quantity "
                            "unmanaged_quantity disputed_quantity protection_enabled reconciliation_status"),
                          broker_raw_quantity=row.get("broker_raw_quantity"),
                          included_sell_quantity=row.get("included_sell_quantity"))
                     for row in positions if row["broker_reported_quantity"] is not None],
    }


def fixed(data):
    roster = (data["session"] or {}).get("enabled_stock_ids")
    items = data["items"]
    return dict(**fields(data, "basis session_recorded has_more"),
                statuses=Counter(row["status"] for row in items),
                roster_match=None if roster is None or data["has_more"] else
                Counter(roster) == Counter(row["stock_id"] for row in items))


def tw_scan():
    root = Path(__file__).resolve().parents[2] / "data/tw_swing_discovery_checkpoint/mid_swing"
    path = max(root.glob("????-??-??.json"))
    data = json.loads(path.read_bytes())
    return dict(**fields(data, "basis_trade_date last_tick_at scan_status quality_status sample_only"),
                **fields(data["progress"], "universe considered official_eod_unknown "
                         "eligible_detail_total eligible_detail_remaining research_work_complete"))


def paired_latency(port, timeout, count):
    """Two separate clients, one request per endpoint at a time. Keep timeouts in the sample."""
    def read(client, endpoint):
        start = time.perf_counter()
        try:
            with client.get(f"http://127.0.0.1:{port}/api/system/{endpoint}",
                            timeout=timeout, allow_redirects=False) as response:
                status = response.status_code
        except requests.RequestException as exc:
            status = type(exc).__name__
        return {"result": status, "ms": round(1000 * (time.perf_counter() - start))}

    rows = []
    with requests.Session() as live, requests.Session() as ready, ThreadPoolExecutor(2) as pool:
        live.trust_env = ready.trust_env = False
        for i in range(count):
            if i:
                time.sleep(.65)
            pair = {k: pool.submit(read, client, k) for k, client in (("livez", live), ("readyz", ready))}
            rows.append({k: v.result() for k, v in pair.items()})
    return rows


def observe(session, port, timeout, timeframe):
    base = f"http://127.0.0.1:{port}/api/"
    desk = "research/conditional-candidates/"
    research = "research/trade-proposals/"
    report = {}

    def probe(name, path, project):
        start = time.monotonic()
        result = report[name] = {"at": datetime.now().astimezone().isoformat(timespec="seconds")}
        try:
            if path is None:
                result["data"] = tw_scan()
            else:
                with session.get(base + path, timeout=timeout, allow_redirects=False) as response:
                    result["http"] = response.status_code
                    if response.status_code == 200:
                        result["data"] = project(response.json())
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            result["error"] = type(exc).__name__
        result["ms"] = round((time.monotonic() - start) * 1000)

    probe("database", "system/health", lambda d: fields(
        d["runtime"]["database_binding"]["target"], "kind revision verified_at"))
    for market in ("TW", "US"):
        probe(market + "_owner", desk + "desk/status?market=" + market, lambda d: dict(
            **fields(d, "market source_matches callback_registered broker_session trade_date"),
            holding_monitor=fields(d["price_source"]["holding_monitor"], "inventory_status inventory_complete "
                "observed_held_quote_count registered_held_quote_count qualified_held_quote_count as_of"),
            **fields(d["connection"], "actual session_bound")))
        probe(market + "_execution", desk + "trade-plans?market=" + market, catalog)
    probe("eod", "market-data/eod-coverage", lambda d: [
        fields(row, "market expected_trade_date latest_data_date universe_count current_count "
               "partial_count stale_count missing_count status repair_status") for row in d["checkpoints"]])
    probe("TW_scan", None, None)
    probe("US_scan", research + "us-watchlist-scan", lambda d: dict(
        job_status=d["job"]["status"], **fields(d["job"]["result"],
            "basis_trade_date processed_symbols total_symbols data_blocked quality_status")))
    for market in ("TW", "US"):
        probe(market + "_fixed", research + "fixed-postclose?market=" + market, fixed)
    probe("map", "market/screening/price-map?lane=completed_daily&limit=1&timeframe=" + timeframe,
          lambda d: fields(d, "structure_timeframe expected_basis_date status coverage decision_usable"))
    probe("2330", "market/technical/2330/price-map?timeframe=" + timeframe,
          lambda d: fields(d, "requested_timeframe status structure_input_usable decision_usable"))
    probe("ready", "system/readyz", lambda d: fields(d, "status checks"))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8400)
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--latency-samples", type=int, default=0, metavar="N",
                        help="Only compare livez and readyz, 1 to 100 pairs")
    parser.add_argument("--timeframe", choices=("daily", "weekly", "monthly"), default="daily")
    args = parser.parse_args()
    if not 0 <= args.latency_samples <= 100 or args.timeout <= 0:
        parser.error("use 0 to 100 samples and a positive timeout")
    if args.latency_samples:
        samples = paired_latency(args.port, args.timeout, args.latency_samples)
        print(json.dumps(samples))
        raise SystemExit(int(any(r["result"] != 200 for pair in samples for r in pair.values())))
    with requests.Session() as client:
        client.trust_env = False
        observations = observe(client, args.port, args.timeout, args.timeframe)
    print(json.dumps(observations, ensure_ascii=True, indent=2))
    # Exit status describes collection only. Partial coverage remains explicit in the output.
    raise SystemExit(int(any("data" not in item for item in observations.values())))
