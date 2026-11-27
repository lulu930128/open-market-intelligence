"""One bounded, resumable US watchlist acquisition and observation workflow."""
from datetime import date, datetime
import json
from time import monotonic
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import JobRun, utc_now
from app.config import settings
from app.jobs import service as jobs
from app.us_market import observation_research
from app.us_market.history_platform import ensure_watchlist_history
from app.us_market.market_data.descriptors import ALPACA_ACTIONS_DESCRIPTOR, ALPACA_BATCH_DAILY_DESCRIPTOR
from app.us_market.providers.alpaca import ALPACA_BAR_PAGE_SIZE
from app.jobs.us_program_nomination import analyze_inline
from app.jobs.owner_continuation import owner_continuation_arguments
from app.utils.owner_checkpoint import OwnerWork
from app.db.write_coordination import run_with_sqlite_write_retry
from app.research.trade_journal_http_service import JournalHttpError
from app.research.trade_proposal import content_hash
from app.research.observation_screening import read_settings
from app.us_market.trading_calendar import expected_us_daily_price_date
from app.us_market.research_schedule import postclose_schedule
from app.us_market.watchlist_store import list_us_watchlist_symbols

JOB_TYPE = "us.watchlist_observation"
BATCH_SIZE = 10
MAX_CALLS = 800
MAX_RUNTIME_SECONDS = 7200
_scan_command_lock = Lock()


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbols: tuple[str, ...] | None = Field(default=None, min_length=1)


def read_latest(db):
    job = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE).order_by(JobRun.id.desc()).first()
    receipt = jobs.serialize_job(job) if job else None
    if receipt and receipt["status"] in jobs.ACTIVE_STATUSES:
        result = receipt.get("result") or {}
        totals = (result.get("owner_continuation_v1") or {}).get("totals")
        if totals:
            receipt["result"] = {**result, "created": totals["created"], "nominated": totals["nominated"],
                "data_blocked": totals["blocked"], "rejected": totals["rejected"], "count_basis": "completed_batches"}
    schedule = postclose_schedule(utc_now())
    schedule.update(enabled=settings.enable_us_watchlist_research_scheduler,
                    state="waiting_window" if not schedule["in_window"] else "ready")
    if receipt:
        if receipt["status"] in jobs.ACTIVE_STATUSES:
            schedule["state"] = "running"
        elif receipt["request"].get("basis_trade_date") == schedule["basis_trade_date"]:
            if receipt["status"] != "success":
                schedule["state"] = "requires_attention"
            elif (receipt.get("result") or {}).get("stop_reason"):
                schedule["state"] = "requires_attention"
            elif (receipt.get("result") or {}).get("next_cursor") is None:
                schedule["state"] = "completed_subset" if receipt["request"].get("selection") == "subset" else "completed_for_session"
            if schedule["state"] in {"requires_attention", "completed_for_session"}:
                schedule["next_check_at"] = schedule["following_window_at"]
    if not schedule["enabled"]:
        schedule.update(state="disabled", next_check_at=None)
    return {"scope": "enabled_us_watchlist", "schedule": schedule, "job": receipt}


def enqueue_scan(db, request: ScanRequest):
    with _scan_command_lock:
        return _enqueue_scan(db, request)


def _enqueue_scan(db, request):
    # One active scan, regardless of repeated clicks or a scheduler tick.
    active = db.query(JobRun).filter(JobRun.job_type == JOB_TYPE,
        JobRun.status.in_(jobs.ACTIVE_STATUSES)).order_by(JobRun.id.desc()).first()
    if active:
        return jobs.serialize_job(active)
    now = utc_now()
    enabled = list_us_watchlist_symbols(db, enabled_only=True)
    symbols = sorted(set(request.symbols)) if request.symbols is not None else enabled
    if not set(symbols) <= set(enabled):
        raise JournalHttpError(422, "US_ENABLED_WATCHLIST_MEMBERSHIP_REQUIRED", "Only enabled watchlist symbols are admitted.")
    depth = observation_research.history_requirement()
    batch_size = max(1, min(ALPACA_BAR_PAGE_SIZE // depth, ALPACA_ACTIONS_DESCRIPTOR.max_symbols_per_call))
    payload = {"symbols": symbols, "membership_hash": content_hash(symbols),
        "basis_trade_date": expected_us_daily_price_date(now=now).isoformat(),
        "requested_at": now.isoformat(), "scope": "enabled_us_watchlist",
        "selection": "subset" if request.symbols is not None else "watchlist",
        "history_bars": depth, "batch_size": batch_size}
    job, _ = jobs.enqueue_job(db, job_type=JOB_TYPE,
        target=content_hash([payload["membership_hash"], payload["basis_trade_date"]]), request=payload,
        progress_total=len(symbols) or 1, task=run_scan, task_args=(payload,),
        message="US watchlist: acquire history, screen liquidity, score technicals, analyze Price Map.", dedupe_active=True)
    return jobs.serialize_job(job)


def scan_slice(db, payload, progress, *, continuation=None):
    # This name remains the callable seam used by tests. There are no timed
    # slices or new per-cursor jobs: the entire frozen membership stays here.
    symbols = payload["symbols"]
    basis = date.fromisoformat(payload["basis_trade_date"])
    # Preserve the exact ledger identity of already admitted jobs.
    batch_size = payload.get("batch_size", BATCH_SIZE)
    batches = [symbols[i:i+batch_size] for i in range(0, len(symbols), batch_size)]
    items = [str(i) for i in range(len(batches))]
    calls_per_batch = 2 * ALPACA_BATCH_DAILY_DESCRIPTOR.max_external_calls_per_attempt + ALPACA_ACTIONS_DESCRIPTOR.max_external_calls_per_attempt
    planned_calls = len(batches) * calls_per_batch
    io_seconds = max(1, len(batches)) * (2 * ALPACA_BATCH_DAILY_DESCRIPTOR.max_timeout_seconds + ALPACA_ACTIONS_DESCRIPTOR.max_timeout_seconds)
    legacy = "batch_size" not in payload
    identity = {"contract": JOB_TYPE, "date": str(basis), "release": str(basis),
        "universe": items, "budget": {"symbols": len(items), "calls": MAX_CALLS if legacy else planned_calls,
        "runtime": MAX_RUNTIME_SECONDS if legacy else io_seconds, "attempts": 60 if legacy else calls_per_batch},
        "options": [payload["membership_hash"], payload["history_bars"]]}
    work = OwnerWork("us_observation_batches", identity, items,
        context={"membership_hash": payload["membership_hash"]},
        **(continuation or {}))
    db.rollback()
    work.notify("save")
    stopped = None
    for item in items[len(work.state["results"]):]:
        if legacy and (work.state["elapsed"] >= MAX_RUNTIME_SECONDS or work.state["totals"]["calls"] + 60 > MAX_CALLS):
            stopped = "US_SCAN_BOUNDED_BUDGET_EXHAUSTED"
            break
        batch = batches[int(item)]
        started = monotonic()
        calls, acquisition_error, rows = 0, None, []
        reservation = identity["budget"]["attempts"]
        work.begin(reservation)
        try:
            result = ensure_watchlist_history(db, symbols=batch, basis=basis, bars=20, include_actions=False)
            calls += result["external_calls"]
        except Exception as exc:
            db.rollback()
            acquisition_error = str(exc)
        liquid = {}
        for symbol in batch:
            try:
                liquid[symbol] = observation_research.liquidity_screen(db, symbol=symbol, basis=basis)
            except (ValueError, LookupError) as exc:
                liquid[symbol] = {"status": "data_blocked", "reason_codes": [str(exc)]}
        admitted = [s for s in batch if liquid[s]["status"] == "qualified"]
        db.rollback()
        if admitted:
            try:
                result = ensure_watchlist_history(db, symbols=admitted, basis=basis, bars=payload["history_bars"])
                calls += result["external_calls"]
            except Exception as exc:
                db.rollback()
                acquisition_error = str(exc)
        for symbol in batch:
            row = {"symbol": symbol, "liquidity": liquid[symbol], "status": liquid[symbol]["status"],
                   "reason_codes": liquid[symbol].get("reason_codes", []),
                   "created": 0, "observations": [], "analyses": []}
            if symbol in admitted:
                try:
                    # Acquisition has completed. Never reuse the enqueue-time cutoff.
                    cutoff = utc_now()
                    assessment = observation_research.evaluate_observation(db, symbol=symbol, basis=basis, cutoff=cutoff)
                    row.update(score=assessment["signed_score"], reason_codes=assessment["missing"])
                    row["status"] = "data_blocked" if not assessment["decision_usable"] else "qualified" if assessment["qualified_directions"] else "technical_rejected"
                    if assessment["qualified_directions"]:
                        saved = run_with_sqlite_write_retry(db, lambda: observation_research.save_observation(
                            db, symbol=symbol, basis=basis, cutoff=cutoff, assessment=assessment), reset_session_before_attempt=True)
                        row["created"] = saved["created"]
                        for candidate in saved["candidates"]:
                            version = candidate["proposal"]["proposal"]
                            row["observations"].append(version["creation_id"])
                            if read_settings(db, market="US").automatic_analysis:
                                receipt = analyze_inline(db, version["creation_id"], version["revision_id"])
                                row["analyses"].append({"job_id": receipt["id"], "status": (receipt.get("result") or {}).get("status", receipt["status"])})
                except Exception as exc:
                    db.rollback()
                    row.update(status="data_blocked", reason_codes=[str(exc)])
            if acquisition_error:
                row["acquisition_error"] = acquisition_error
            rows.append(row)
            db.rollback()
            progress(current=int(item)*batch_size+len(rows), total=len(symbols), message=f"US watchlist: {symbol} / {row['status']}")
            db.rollback()
        # If a provider failed before a receipt, preserve the conservative
        # reservation; never claim zero usage or reset its budget on resume.
        delta = {"checked": len(rows), "created": sum(r["created"] for r in rows),
            "nominated": sum(a["status"] == "nominated" for r in rows for a in r["analyses"]),
            "rejected": sum(r["status"] in {"rejected", "technical_rejected"} for r in rows),
            "blocked": sum(r["status"] == "data_blocked" for r in rows), "calls": reservation if acquisition_error else calls}
        work.state["elapsed"] += monotonic() - started
        work.finish(delta, {"rows": rows, "acquisition_error": acquisition_error})
        work.notify("save")
        work.notify("checkpoint")
    totals = work.state["totals"]
    return {"status": "partial" if stopped else "completed", "scope": "enabled_us_watchlist",
        "basis_trade_date": str(basis), "membership_hash": payload["membership_hash"],
        "total_symbols": len(symbols), "processed_symbols": totals["checked"],
        "created": totals["created"], "nominated": totals["nominated"], "data_blocked": totals["blocked"],
        "rejected": totals["rejected"], "provider_calls": totals["calls"], "stop_reason": stopped,
        "remaining_symbols": symbols[totals["checked"]:], "next_cursor": None,
        "scenarios": [row for result in work.state["results"] for row in result["outcome"]["rows"]],
        "quality_status": "partial" if stopped or totals["blocked"] else "complete", "execution_ready": False,
        "owner_continuation_v1": work.state}


def run_scan(job_id, payload):
    jobs.run_tracked_job(job_id, lambda db, progress: scan_slice(db, payload, progress,
        continuation=owner_continuation_arguments(db, "us_observation_batches")))


def run_scheduled_scan():
    """Post-close scheduler: finish frozen membership, then wait for a new session.

    Errors require an explicit retry; a timer does not replay an unknown outcome.
    """
    if not settings.enable_us_watchlist_research_scheduler:
        return
    window = postclose_schedule(utc_now())
    if not window["in_window"]:
        return
    from app.db.session import SessionLocal
    with SessionLocal() as db:
        latest = read_latest(db)["job"]
        expected = window["basis_trade_date"]
        if latest and latest["request"]["basis_trade_date"] == expected and (
                latest["status"] in jobs.ACTIVE_STATUSES or latest["request"].get("selection") != "subset"):
            return  # One complete logical workflow per session, no slice jobs.
        return enqueue_scan(db, ScanRequest())
