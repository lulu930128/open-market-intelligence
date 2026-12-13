from app.us_market import (
    daily_price_quality as us_daily_price_quality,
    watchlist_operations as us_watchlist_operations,
)
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
import json
from time import monotonic

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import JobRun, utc_now
from app.jobs.cooperative import period_checkpoint_arguments, radar_outcome_checkpoint_arguments
from app.jobs.service import JobExecutionError, ProgressCallback, run_tracked_job
from app.jp_market import service as jp_market_service
from app.kr_market import service as kr_market_service
from app.market.backfill import backfill_tpex_trading_stock, backfill_twse_stock_day
from app.market.broker_branch_market_refresh import (
    refresh_taiwan_broker_branch_market,
)
from app.market.broker_branch_behavior import (
    materialize_broker_branch_behavior_shadow,
)
from app.market.daily_metrics_backfill import (
    ensure_daily_metrics,
    ensure_latest_daily_metrics,
    ensure_stock_daily_metrics,
    evaluate_daily_metrics_postcondition,
)
from app.market.financial_metrics_history_backfill import ensure_stock_financial_metrics_history
from app.market.fundamental_metrics_backfill import (
    ensure_fundamental_metrics,
    ensure_stock_fundamental_metrics,
)
from app.market.monthly_revenue_history_backfill import ensure_stock_monthly_revenue_history
from app.market.cross_market.refresh import refresh_cross_market_context_sources
from app.market.market_chips import refresh_market_chip_daily
from app.market.indices import refresh_market_index_summary
from app.market.taiwan_market_state import persist_taiwan_market_minute_state, reconcile_taiwan_market_minutes
from app.market.shareholding_history_backfill import ensure_stock_shareholding_history
from app.market.stock_selection_refresh import refresh_selected_stock_data
from app.market.taiwan_fundamental_snapshot_refresh import (
    refresh_taiwan_fundamental_snapshot,
)
from app.market.tw_derivatives import (
    refresh_taiwan_derivatives,
)
from app.us_market import ownership_service as us_ownership_service
from app.us_market.daily_ohlcv_chart import read_us_daily_ohlcv_chart
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.intraday_maintenance import (
    repair_us_index_intraday_volume_semantics,
    repair_us_yahoo_intraday_minute_integrity,
)
from app.us_market.ohlc_priority import reconcile_us_priority_ohlc
from app.us_market import ownership_13f_analytics as us_13f_analytics
from app.us_market import ownership_13f_mapping as us_13f_mapping
from app.us_market import ownership_13f_service as us_13f_service
from app.watchlists.backfill_service import (
    backfill_watchlist_group_twse,
    refresh_watchlist_group_daily_prices,
)
from app.watchlists.radar_automation import (
    reconcile_watchlist_radar_v2_outcomes,
    run_watchlist_radar_automation,
)


def run_twse_daily_price_job(
    job_id: int,
    stock_id: str,
    start_date: date,
    end_date: date,
    source_id: int | None,
    sleep_seconds: float,
    skip_existing_months: bool,
    missing_only: bool = False,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling TWSE daily prices.")
        return backfill_twse_stock_day(
            db=db,
            stock_id=stock_id,
            start_date=start_date,
            end_date=end_date,
            source_id=source_id,
            sleep_seconds=sleep_seconds,
            skip_existing_months=skip_existing_months,
            missing_only=missing_only,
            **period_checkpoint_arguments(db, 'twse_price_month', yield_after_period=missing_only),
        )

    run_tracked_job(job_id, worker)


def run_tpex_daily_price_job(
    job_id: int,
    stock_id: str,
    start_date: date,
    end_date: date,
    source_id: int | None,
    sleep_seconds: float,
    skip_existing_months: bool,
    missing_only: bool = False,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling TPEx daily prices.")
        from app.market.providers.tw_official_daily import TPEX_DATED_DAILY_DESCRIPTOR
        return backfill_tpex_trading_stock(
            db=db,
            stock_id=stock_id,
            start_date=start_date,
            end_date=end_date,
            source_id=source_id,
            sleep_seconds=sleep_seconds,
            skip_existing_months=skip_existing_months,
            missing_only=missing_only,
            **period_checkpoint_arguments(db, 'tpex_price_month', yield_after_period=missing_only),
            **({"timeout_seconds": TPEX_DATED_DAILY_DESCRIPTOR.max_timeout_seconds,
                "recover_transport_failures": True} if missing_only else {}),
        )

    run_tracked_job(job_id, worker)


def interrupted_quantity_descriptor(db, job):
    """Bind a crashed missing-only GET job to its original canonical range."""
    import json
    from math import isfinite
    from app.jobs.resumption import RESUME_KEY, describe, period_binding, validate
    from app.market.backfill import native_quantity_window
    from app.market.tw_instrument import resolve_taiwan_instrument

    tasks = {"market.twse_daily_price_backfill": run_twse_daily_price_job,
             "market.tpex_daily_price_backfill": run_tpex_daily_price_job}
    task = tasks.get(job.job_type)
    if task is None:
        return None
    try:
        instrument = resolve_taiwan_instrument(db, job.target)
        window = native_quantity_window(db, instrument=instrument, job_type=job.job_type,
                                        target=job.target, request_json=job.request_json)
        if not window or (window[1] - window[0]).days > 5000:
            return None
        request = json.loads(job.request_json)
        delay = request.get("sleep_seconds", 0.8)
        if type(delay) not in (int, float) or not isfinite(delay) or delay < 0:
            return None
        args = (job.target, *window, request.get("source_id"), float(delay), False, True)
        previous = json.loads(job.result_json) if job.result_json else None
        if isinstance(previous, dict) and RESUME_KEY in previous:
            saved = previous[RESUME_KEY]
            if validate(saved) != (task, args) or saved["checkpoint"].get("job_id", job.id) != job.id:
                return None
            return saved
        descriptor = describe(task, args, "default")
        descriptor.update(previous_status=job.status, previous_result=previous,
                          checkpoint={"safe_point": "tw_quantity_replan_from_store",
                                      "job_id": job.id, "binding": period_binding((task.__module__, task.__name__), args)})
        validate(descriptor)
        return descriptor
    except (ValueError, KeyError, TypeError):
        return None


def admit_taiwan_quantity_repair(db, *, stock_id, start, end, deadline):
    """Cover a technical input window using the native missing-only period workers."""
    from app.jobs import service as jobs
    from app.market.backfill import _missing_price_plan, native_quantity_window
    from app.market.tw_instrument import resolve_taiwan_instrument
    from app.market.taiwan_rules import expected_daily_price_date
    from app.market_data.contracts import InstrumentType

    instrument = resolve_taiwan_instrument(db, stock_id)
    if instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        raise ValueError("TW_DAILY_QUANTITY_UNSUPPORTED_INSTRUMENT")
    if not start <= end <= expected_daily_price_date():
        raise ValueError("TW_DAILY_QUANTITY_INVALID_RELEASE_WINDOW")
    job_type = f"market.{instrument.venue.lower()}_daily_price_backfill"
    task = run_twse_daily_price_job if instrument.venue == "TWSE" else run_tpex_daily_price_job
    missing = range(start.toordinal(), end.toordinal() + 1)
    blocked = []
    period_checked = False
    receipts = []
    position = 0
    admission_error = None
    while position < len(missing):
        cursor = date.fromordinal(missing[position])
        # Each claim commits independently. Re-read overlapping obligations under
        # the same target reservation after every commit, including across processes.
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            # The initial window, or the remainder after an active reservation,
            # can fit one native period. Check it outside the writer reservation.
            if not period_checked and cursor.replace(day=1) == end.replace(day=1):
                plan = _missing_price_plan(db, stock_id, cursor, end)
                db.rollback()
                missing = [day.toordinal() for day in plan["dates"]]
                blocked = plan["blocked"]
                position = 0
                period_checked = True
                continue
            with jobs.job_target_transaction(db, max_wait_seconds=remaining):
                active = db.query(JobRun.id, JobRun.status, JobRun.request_json).filter(
                    JobRun.job_type == job_type, JobRun.target == stock_id,
                    JobRun.status.in_(jobs.ACTIVE_STATUSES)).all()
                spans = []
                for job_id, status, payload in active:
                    window = native_quantity_window(db, instrument=instrument, job_type=job_type,
                                                    target=stock_id, request_json=payload)
                    if window is None:
                        continue
                    span_start, span_end = window
                    if span_end >= cursor and span_start <= end:
                        spans.append((span_start, span_end, job_id, status))
                covering = [span for span in spans if span[0] <= cursor]
                if covering:
                    _, through, job_id, status = max(covering, key=lambda span: span[1])
                    created = False
                else:
                    # Same range contract as both public stock backfill commands.
                    through = min(date.fromordinal(missing[-1]), cursor + timedelta(days=5000))
                    if spans:
                        through = min(through, min(span[0] for span in spans) - timedelta(days=1))
                    through = date.fromordinal(missing[bisect_right(missing, through.toordinal()) - 1])
                    request = dict(stock_id=stock_id, start_date=cursor, end_date=through,
                                   source_id=None, sleep_seconds=0.8, skip_existing_months=False, missing_only=True)
                    job, created = jobs.enqueue_job(
                        db, job_type=job_type, target=stock_id, request=request, task=task,
                        task_args=(stock_id, cursor, through, None, 0.8, False, True))
                    job_id, status = job.id, job.status
                through = min(through, end)
                receipts.append(dict(job_id=job_id, status=status, deduplicated=not created,
                                     from_date=cursor.isoformat(), to_date=through.isoformat(),
                                     status_url=f"/api/ai/refresh-status/{job_id}"))
                position = bisect_right(missing, through.toordinal())
        except (jobs.JobExecutionCapacityFull, jobs.JobAdmissionClosed):
            if not receipts:
                raise
            break
        except (OperationalError, jobs.SqliteWriteBusyError) as exc:
            db.rollback()
            cause = getattr(exc, "orig", exc)
            admission_error = {"from_date": cursor.isoformat(), "status": "admission_unconfirmed",
                               "reason": getattr(cause, "sqlite_errorname", None) or type(cause).__name__}
            break
    pending = date.fromordinal(missing[position]) if position < len(missing) else None
    return receipts, pending, blocked, admission_error


def run_market_daily_metrics_job(
    job_id: int,
    start_date: date | None,
    end_date: date | None,
    categories: list[str],
    lookback_days: int,
    include_today: bool,
    sleep_seconds: float,
    skip_existing: bool,
    expected_trade_date: date | None = None,
    repair_context: dict | None = None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling market daily metrics.")

        if start_date is not None:
            result = ensure_daily_metrics(
                db=db,
                start_date=start_date,
                end_date=end_date or start_date,
                categories=categories,
                sleep_seconds=sleep_seconds,
                skip_existing=skip_existing,
                **period_checkpoint_arguments(db, "daily_metric_source_date"),
                required_trade_dates=(expected_trade_date,) if expected_trade_date else None,
            )
        else:
            result = ensure_latest_daily_metrics(
                db=db,
                categories=categories,
                to_date=end_date,
                lookback_days=lookback_days,
                include_today=include_today,
                sleep_seconds=sleep_seconds,
                skip_existing=skip_existing,
                **period_checkpoint_arguments(db, "daily_metric_source_date"),
                expected_trade_date=expected_trade_date,
            )

        if expected_trade_date is not None:
            postcondition = result.get("postcondition")
            if not isinstance(postcondition, dict):
                postcondition = evaluate_daily_metrics_postcondition(
                    db,
                    categories=categories,
                    expected_trade_date=expected_trade_date,
                )
                result["postcondition"] = postcondition
                result["postcondition_met"] = postcondition["postcondition_met"]
                result["expected_trade_date"] = expected_trade_date
                result["observed_max_trade_date"] = postcondition[
                    "observed_max_trade_date"
                ]

            if repair_context is not None:
                result["repair"] = {
                    **repair_context,
                    "resolved_at": (
                        utc_now() if postcondition["postcondition_met"] else None
                    ),
                }

            if not postcondition["postcondition_met"]:
                result["status"] = (
                    "partial_success"
                    if postcondition.get("satisfied_source_count", 0) > 0
                    else "error"
                )
                result["message"] = (
                    "Daily metric refresh finished without satisfying the expected-date contract."
                )
                observed = postcondition.get("observed_max_trade_date")
                raise JobExecutionError(
                    "Daily metric postcondition failed: "
                    f"expected={expected_trade_date.isoformat()} "
                    f"observed={observed.isoformat() if observed else 'none'} "
                    f"coverage={postcondition.get('coverage_ratio', 0.0)}.",
                    result=result,
                )

        return result

    run_tracked_job(job_id, worker)


def run_market_chip_daily_refresh_job(
    job_id: int,
    index_ids: list[str],
    trade_date: date | None,
    include_today: bool | None,
    force: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, len(index_ids) or 1, "Refreshing market chip daily.")
        return refresh_market_chip_daily(
            db=db,
            index_ids=index_ids,
            trade_date=trade_date,
            include_today=include_today,
            force=force,
            progress=progress,
        )

    run_tracked_job(job_id, worker)


def run_market_index_summary_refresh_job(job_id: int, trade_date: date | None = None, volume_replay: dict | None = None) -> None:
    def worker(db: Session, progress: ProgressCallback):
        if volume_replay is not None:
            if (current_day := volume_replay.get("volume_current_trade_date")):
                from app.market.tw_index_volume_history import refresh_intraday_index_amounts
                from app.market.taiwan_market_state import read_taiwan_market_volume_state
                from app.market.trading_calendar import TAIWAN_TZ

                started = datetime.now(timezone.utc)
                if started.astimezone(TAIWAN_TZ).date().isoformat() != current_day:
                    return {"status": "partial", "reason": "VOLUME_CURRENT_SESSION_CHANGED", "external_call_count": 0}
                acquired = refresh_intraday_index_amounts(db, as_of=started)
                checked = datetime.now(timezone.utc)
                after = read_taiwan_market_volume_state(db, requested_at=checked)
                baseline = after.get("same_time_baseline_20d") or {}
                endpoint = baseline.get("comparison_endpoint")
                return {**acquired, "status": "completed" if endpoint else "partial",
                        "comparison_checked_at": checked.isoformat(), "comparison_minute": after.get("comparison_minute"),
                        "volume_postcondition": {"comparison_endpoint": endpoint, "next_fill": after.get("next_fill"),
                                                 "missing": after.get("missing", [])}}
            if history := volume_replay.get("historical_acquisition"):
                from app.jobs.cooperative import JobPaused, checkpoint_after_transaction, current_job_stop
                from app.jobs.resumption import period_binding
                from app.market.tw_index_volume_history import refresh_taiwan_index_volume_history
                from app.market.taiwan_market_state import read_taiwan_market_volume_state
                dates = [date.fromisoformat(day) for day in history["trade_dates"]]
                if trade_date != dates[0]:
                    raise ValueError("VOLUME_HISTORY_DATE_BINDING_MISMATCH")
                checked = datetime.fromisoformat(history["checked_at"])
                minute = history["comparison_minute"]
                token = current_job_stop.get()
                saved = token.resume_checkpoint if token else None
                earlier_calls = saved.get("external_call_count", 0) if saved else 0
                calls = earlier_calls
                def venue_committed(venue, external_calls):
                    nonlocal calls
                    calls += external_calls
                    if token is not None:
                        checkpoint_after_transaction(db, {"safe_point": "volume_history_venue_complete", "job_id": job_id,
                            "binding": period_binding(token.task_identity, token.task_args), "venue": venue,
                            "external_call_count": calls})
                def readback():
                    visible = datetime.now(timezone.utc)
                    return read_taiwan_market_volume_state(db, requested_at=checked, replay_visible_at=visible,
                        requested_comparison_minute=minute, historical_visible_at=visible)
                before = readback()
                obligation = (before.get("baseline_diagnostics") or {}).get("historical_acquisition") or {}
                due = obligation.get("trade_dates", [])
                outstanding = [day for day in dates if day.isoformat() in due]
                receipt = {"external_call_count": 0}
                if outstanding:
                    if obligation["required_external_calls"] > history["required_external_calls"]:
                        receipt["admission_reason"] = "VOLUME_HISTORY_PROVIDER_BUDGET_CHANGED"
                    else:
                        receipt = refresh_taiwan_index_volume_history(db, trade_dates=outstanding, comparison_minute=minute,
                                                                     after_venue=venue_committed)
                receipt["attempt_external_call_count"] = receipt["external_call_count"]
                receipt["external_call_count"] += earlier_calls
                if saved:
                    receipt["raw_result_ids"] = sorted(set(saved.get("raw_result_ids", [])) | set(receipt.get("raw_result_ids", [])))
                    receipt["attempted_dates"] = sorted(set(saved.get("attempted_dates", [])) | set(receipt.get("attempted_dates", [])))
                after = readback()
                sessions = (after.get("baseline_diagnostics") or {}).get("sessions", [])
                qualified = {row["trade_date"] for row in sessions if row["usable"]}
                remaining = [day for day in history["trade_dates"] if day not in qualified]
                pending = [(venue, datetime.fromisoformat(component["retry_at"])) for row in sessions
                           if row["trade_date"] in remaining for venue, component in (row.get("historical_components") or {}).items()
                           if component.get("amount") is None and component.get("retry_at")]
                if pending:
                    receipt["retryable"] = True
                    receipt["retryable_venues"] = sorted(set(receipt.get("retryable_venues", [])) | {venue for venue, _ in pending})
                    if not receipt.get("next_retry_at"):
                        receipt["next_retry_at"] = min(due for _, due in pending).isoformat()
                if remaining and token is not None and receipt.get("retryable"):
                    from app.market.indices import TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
                    next_retry = receipt.get("next_retry_at") or (
                        datetime.now(timezone.utc) + timedelta(seconds=TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS)).isoformat()
                    db.rollback()
                    raise JobPaused({"safe_point": "volume_history_retry", "job_id": job_id,
                        "binding": period_binding(token.task_identity, token.task_args),
                        "external_call_count": receipt["external_call_count"], "next_retry_at": next_retry,
                        "remaining_dates": remaining, "raw_result_ids": receipt.get("raw_result_ids", []),
                        "attempted_dates": receipt.get("attempted_dates", []),
                        "retryable_venues": receipt.get("retryable_venues", [])}, reason="volume_history_provider_retry")
                return {**receipt, "status": "partial" if remaining else "completed", "historical_acquisition": True,
                        "requested_dates": history["trade_dates"], "remaining_dates": remaining,
                        "qualified_date_count": len(dates) - len(remaining), "comparison_checked_at": history["checked_at"],
                        "comparison_trade_date": history["comparison_trade_date"], "comparison_minute": minute}
            if not trade_date or trade_date.isoformat() != volume_replay["candidates"][0]["trade_date"]:
                raise ValueError("VOLUME_REPLAY_DATE_BINDING_MISMATCH")
            return _replay_volume_window(db, job_id, volume_replay, progress)
        if trade_date is not None:
            progress(0, 1, "Replaying Taiwan market minute receipts.")
            result = reconcile_taiwan_market_minutes(db, trade_date=trade_date, as_of=utc_now())
            if not result["verified_keys"]:
                raise JobExecutionError("No eligible market minutes for the requested date.", result=result)
            progress(1, 1, "Taiwan market minutes verified.")
            return result
        progress(0, 1, "Refreshing Taiwan market index summary.")
        payload = refresh_market_index_summary(db=db)
        persistence = persist_taiwan_market_minute_state(db, payload=payload)
        if persistence.get("outcome") == "no_eligible_evidence":
            raise JobExecutionError("No eligible Taiwan market minute evidence.", result=persistence)
        from app.market.taiwan_market_state import read_taiwan_market_volume_state
        amount = read_taiwan_market_volume_state(db, requested_at=datetime.now(timezone.utc))
        progress(1, 1, "Taiwan market index summary refreshed.")
        return {
            "status": "success",
            "as_of": payload.get("as_of"),
            "source": payload.get("source"),
            "index_count": len(payload.get("indices") or []),
            "volume_postcondition": {
                "trade_date": amount.get("trade_date"), "as_of": amount.get("as_of"),
                "qualification": amount.get("trade_value_qualification"),
                "missing": amount.get("missing", []), "next_fill": amount.get("next_fill"),
            },
            "minute_state_outcome": persistence.get("outcome"),
            "minute_state_skipped": persistence.get("skipped", []),
            "minute_state_rows": persistence.get("inserted_count", 0)
            + persistence.get("updated_count", 0),
        }

    run_tracked_job(job_id, worker)


def _replay_volume_window(db, job_id, replay, progress):
    from app.jobs.cooperative import checkpoint_after_transaction, current_job_stop
    from app.jobs.resumption import period_binding
    from app.market.taiwan_market_state import read_taiwan_market_volume_state

    checked_at = datetime.fromisoformat(replay["checked_at"])
    candidates = replay["candidates"]
    token = current_job_stop.get()
    saved = token.resume_checkpoint if token else None
    start = saved["next_index"] if saved and saved.get("safe_point") == "volume_replay_date_complete" else 0
    evaluated_indices = list(saved.get("evaluated_indices", [])) if saved else []
    for index in range(start, len(candidates)):
        candidate = candidates[index]
        state = read_taiwan_market_volume_state(db, requested_at=checked_at, replay_visible_at=datetime.now(timezone.utc),
                                                requested_comparison_minute=candidate["comparison_minute"])
        if candidate in (state.get("baseline_diagnostics") or {}).get("replay_candidates", []):
            reconcile_taiwan_market_minutes(db, trade_date=date.fromisoformat(candidate["trade_date"]), as_of=checked_at)
            evaluated_indices.append(index)
        db.rollback()  # End the owner's final read transaction; materialization committed its batches.
        progress(index + 1, len(candidates), f"Checked Taiwan volume receipts for {candidate['trade_date']}.")
        if token is not None:
            db.rollback()
            checkpoint_after_transaction(db, {"safe_point": "volume_replay_date_complete", "job_id": job_id,
                "binding": period_binding(token.task_identity, token.task_args), "next_index": index + 1,
                "evaluated_indices": evaluated_indices.copy()})
    after = read_taiwan_market_volume_state(db, requested_at=checked_at, replay_visible_at=datetime.now(timezone.utc),
                                           requested_comparison_minute=candidates[0]["comparison_minute"])
    diagnostics = after.get("baseline_diagnostics") or {}
    comparable = {row["trade_date"] for row in diagnostics.get("sessions", []) if row["usable"]}
    dates = [row["trade_date"] for row in candidates]
    remaining = [day for day in dates if day not in comparable]
    limitations = {row["trade_date"]: row.get("exclusion_reasons") or [] for row in diagnostics.get("sessions", [])
                   if row["trade_date"] in remaining}
    return {"status": "partial" if remaining else "completed", "comparison_checked_at": replay["checked_at"],
            "comparison_minute": candidates[0]["comparison_minute"], "requested_dates": dates,
            "remaining_dates": remaining, "date_limitations": limitations,
            "evaluated_receipt_pairs": [candidates[index] for index in evaluated_indices],
            "qualified_date_count": len(dates) - len(remaining), "external_call_count": 0}


def admit_taiwan_volume_replay(db: Session, *, replay: dict | None, external_budget: int,
                              current_day: str | None = None, history: dict | None = None) -> dict:
    """Preserve independently actionable current, receipt replay and provider history work."""
    from app.market.taiwan_market_state import read_taiwan_market_volume_state

    if replay is None and current_day is None and history is None:
        state = read_taiwan_market_volume_state(db, requested_at=datetime.now(timezone.utc))
        diagnostics = state.get("baseline_diagnostics") or {}
        if diagnostics.get("replay_candidates") and diagnostics.get("replay_checked_at"):
            replay = {"checked_at": diagnostics["replay_checked_at"], "candidates": diagnostics["replay_candidates"]}
        history = diagnostics.get("historical_acquisition")
        if state.get("next_fill") == "refresh_current_market_trade_value":
            current_day = state.get("trade_date")
        if not any((replay, current_day, history)):
            return {"jobs": [], "external_call_count": 0, "remaining_dates": []}
    obligations = [{name: value} for name, value in (
        ("replay", replay), ("history", history), ("current_day", current_day)
    ) if value is not None]
    if len(obligations) == 1:
        return _admit_volume_obligation(db, external_budget=external_budget, **obligations[0])
    result = {"jobs": [], "requested_dates": [], "reserved_external_fetches": 0, "obligations": []}
    for part in obligations:
        admitted = _admit_volume_obligation(db, external_budget=external_budget - result["reserved_external_fetches"], **part)
        result["obligations"].append({"kind": next(iter(part)), **admitted})
        result["jobs"].extend(admitted["jobs"])
        result["reserved_external_fetches"] += admitted.get("reserved_external_fetches", 0)
        result["requested_dates"].extend(admitted.get("requested_dates", []))
        if admitted.get("admission_reason"):
            result["admission_reason"] = admitted["admission_reason"]
    return result


def _admit_volume_obligation(db: Session, *, external_budget: int, replay: dict | None = None,
                             history: dict | None = None, current_day: str | None = None) -> dict:
    from app.jobs import service
    from app.market.taiwan_market_state import read_taiwan_market_volume_state

    now = datetime.now(timezone.utc)
    checked_at = now
    read_args = {}
    if replay is not None or history is not None:
        if sum(item is not None for item in (replay, history, current_day)) != 1:
            raise ValueError("INVALID_VOLUME_FILL_CONTEXT")
        if replay is not None and (not isinstance(replay, dict) or not replay.get("candidates")
                                   or not isinstance(replay["candidates"], list) or not isinstance(replay["candidates"][0], dict)):
            raise ValueError("INVALID_VOLUME_REPLAY_CONTEXT")
        if history is not None and (not isinstance(history, dict) or not history.get("trade_dates")
                                    or not isinstance(history["trade_dates"], list)):
            raise ValueError("INVALID_VOLUME_HISTORY_CONTEXT")
        checked_at = datetime.fromisoformat(str((replay or history).get("checked_at")))
        if checked_at.tzinfo is None or checked_at > now:
            raise ValueError("INVALID_VOLUME_REPLAY_CUTOFF")
        minute = replay["candidates"][0].get("comparison_minute") if replay else history.get("comparison_minute")
        read_args = {"replay_visible_at": now, "requested_comparison_minute": minute}
        if history is not None:
            read_args["historical_visible_at"] = now
    state = read_taiwan_market_volume_state(db, requested_at=checked_at, **read_args)
    diagnostics = state.get("baseline_diagnostics") or {}
    eligible = diagnostics.get("replay_candidates") or []
    candidates = eligible if replay is None else [row for row in eligible if row in replay["candidates"]]
    historical = diagnostics.get("historical_acquisition") or {}
    if history is not None:
        candidates = []
        if any(history.get(key) != historical.get(key) for key in ("comparison_trade_date", "comparison_minute")):
            historical = {}
        else:
            historical = {**historical, "trade_dates": [day for day in historical.get("trade_dates", []) if day in history["trade_dates"]],
                          "checked_at": history["checked_at"]}
    if current_day is not None:
        if current_day != state.get("trade_date") or replay is not None:
            raise ValueError("VOLUME_REPLAY_COMPARISON_DATE_CHANGED")
        candidates = []
    request = {"scope": "tw_market_indices"}
    if candidates:
        requested_dates = [row["trade_date"] for row in candidates]
        jobs = []
        target = "tw_volume_baseline:" + candidates[0]["comparison_minute"]
        with service.job_target_transaction(db):
            prior = db.query(JobRun.id, JobRun.status, JobRun.request_json, JobRun.result_json).filter(
                JobRun.job_type == "market.index_summary_refresh", JobRun.target == target,
                JobRun.status.in_((*service.ACTIVE_STATUSES, "success")),
            ).order_by(JobRun.id.desc())
            for job_id, status, request_json, result_json in prior:
                covered = (json.loads(request_json).get("volume_baseline_replay") or {}).get("candidates", [])
                result = json.loads(result_json or "{}")
                if status == "success" and result.get("remaining_dates"):
                    # An unverified partial result cannot discharge a date.
                    # Suppress only completed dates and the exact receipts the worker actually materialized.
                    covered = [row for row in covered if row["trade_date"] not in result["remaining_dates"]
                               or row in result.get("evaluated_receipt_pairs", [])]
                remaining = [row for row in candidates if row not in covered]
                if len(remaining) < len(candidates):
                    incomplete = [day for day in result.get("remaining_dates", []) if day in requested_dates]
                    jobs.append({"job_id": job_id, "status": "partial" if incomplete else status, "deduplicated": True,
                                 **({"remaining_dates": incomplete, "reason": "receipt_pair_previously_replayed_without_qualification"}
                                    if incomplete else {}),
                                 "status_url": f"/api/ai/refresh-status/{job_id}"})
                candidates = remaining
                if not candidates:
                    break
            if candidates:
                first_day = date.fromisoformat(candidates[0]["trade_date"])
                request.update(trade_date=first_day.isoformat(), volume_baseline_replay={"candidates": candidates})
                args = (first_day, {"checked_at": checked_at.isoformat(), "candidates": candidates})
                job, created = service.enqueue_job(db, job_type="market.index_summary_refresh", target=target, request=request,
                    progress_total=len(candidates), task=run_market_index_summary_refresh_job, task_args=args, dedupe_active=True)
                jobs.append({"job_id": job.id, "status": job.status, "deduplicated": not created,
                             "status_url": f"/api/ai/refresh-status/{job.id}"})
        return {"jobs": jobs, "requested_dates": requested_dates, "external_call_count": 0}
    elif replay is None and current_day is None and historical.get("trade_dates"):
        required_calls = historical["required_external_calls"]
        if external_budget < required_calls:
            return {"jobs": [], "external_call_count": 0, "admission_reason": "EXTERNAL_FETCH_BUDGET_EXHAUSTED"}
        # One provider history request per index covers the entire original date range.
        first_day = date.fromisoformat(historical["trade_dates"][0])
        target = "tw_volume_history:" + historical["comparison_trade_date"] + ":" + historical["comparison_minute"]
        request.update(trade_date=first_day.isoformat(), volume_history_dates=historical["trade_dates"])
        job, created = service.enqueue_job(db, job_type="market.index_summary_refresh", target=target, request=request,
            task=run_market_index_summary_refresh_job, task_args=(first_day, {"historical_acquisition": historical}), dedupe_active=True)
        return {"jobs": [{"job_id": job.id, "status": job.status, "deduplicated": not created,
                          "status_url": f"/api/ai/refresh-status/{job.id}"}], "requested_dates": historical["trade_dates"],
                "admission_external_call_count": 0, "reserved_external_fetches": required_calls if created else 0}
    elif replay is None and history is None and state.get("next_fill") == "refresh_current_market_trade_value":
        from app.market.trading_calendar import taiwan_market_session_phase
        phase = taiwan_market_session_phase(now)
        if external_budget < 1:
            return {"jobs": [], "external_call_count": 0, "remaining_dates": [], "session_phase": phase,
                    "admission_reason": "EXTERNAL_FETCH_BUDGET_EXHAUSTED"}
        from app.market.tw_index_volume_history import _closed_minute
        if _closed_minute(now) is not None:
            if external_budget < 2:
                return {"jobs": [], "external_call_count": 0, "admission_reason": "EXTERNAL_FETCH_BUDGET_EXHAUSTED"}
            target = "tw_volume_current:" + current_day
            job, created = service.enqueue_job(db, job_type="market.index_summary_refresh", target=target,
                request={**request, "volume_current_trade_date": current_day}, progress_total=1,
                task=run_market_index_summary_refresh_job, task_args=(None, {"volume_current_trade_date": current_day}),
                dedupe_active=True)
            return {"jobs": [{"job_id": job.id, "status": job.status, "deduplicated": not created,
                              "status_url": f"/api/ai/refresh-status/{job.id}"}],
                    "reserved_external_fetches": 2 if created else 0}
        args = ()
    else:
        return {"jobs": [], "external_call_count": 0, "remaining_dates": []}
    # Share the undated endpoint's active/short-term deduplication window.
    job, created = service.enqueue_job(
        db, job_type="market.index_summary_refresh", target="all", request=request,
        progress_total=1, task=run_market_index_summary_refresh_job,
        task_args=args, dedupe_active=True, reuse_success_within_seconds=45,
    )
    return {"jobs": [{"job_id": job.id, "status": job.status, "deduplicated": not created,
                      "status_url": f"/api/ai/refresh-status/{job.id}"}],
            "requested_dates": [], "admission_external_call_count": 0, "reserved_external_fetches": int(created)}


def run_taiwan_futures_daily_job(job_id: int, expected: date, symbols: list[str]) -> None:
    from app.market.tw_futures import (
        TAIWAN_FUTURES_DAILY_CHART_BARS, taiwan_futures_daily_dates, taiwan_futures_daily_coverage,
        refresh_taiwan_futures_daily_bars,
    )

    def worker(db: Session, progress: ProgressCallback):
        dates = taiwan_futures_daily_dates(expected, TAIWAN_FUTURES_DAILY_CHART_BARS)
        failures, attempts = [], []
        rows = refresh_taiwan_futures_daily_bars(
            db, symbols=symbols, start_date=dates[0], end_date=expected, failures=failures, attempts=attempts)
        coverage = taiwan_futures_daily_coverage(db, symbols=symbols, start=dates[0], end=expected)
        complete = coverage["postcondition_met"] and not failures
        progress(coverage["covered_count"], coverage["expected_count"], "Checked released TAIFEX active contracts.")
        return {"status": "success" if complete else "partial", "postcondition_met": complete,
                "symbols": symbols, "expected_trade_date": expected.isoformat(), "coverage": coverage,
                "refreshed_count": len(rows), "external_call_count": len(attempts), "failures": failures}
    run_tracked_job(job_id, worker)


def run_taiwan_derivatives_refresh_job(
    job_id: int,
    expected_trade_date: date,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 5, "Refreshing TAIFEX post-close derivatives datasets.")
        result = refresh_taiwan_derivatives(db, trade_date=expected_trade_date)
        result["expected_trade_date"] = expected_trade_date
        result["is_stale"] = (
            bool(result.get("is_stale"))
            or result.get("as_of") != expected_trade_date
        )
        progress(
            int(result.get("successful_request_count") or 0),
            5,
            "TAIFEX post-close derivatives refresh completed provider requests.",
        )

        if result["is_stale"]:
            raise JobExecutionError(
                "TAIFEX derivatives refresh did not reach the expected trade date: "
                f"expected={expected_trade_date.isoformat()} "
                f"actual={result.get('as_of') or 'missing'}.", result=result
            )
        if result.get("status") != "ready":
            errors = result.get("errors") or {}
            detail = "; ".join(f"{key}: {value}" for key, value in errors.items())
            raise JobExecutionError(
                "TAIFEX derivatives refresh was incomplete"
                + (f": {detail}" if detail else "."), result=result
            )

        progress(5, 5, "TAIFEX post-close derivatives data is ready.")
        return result

    run_tracked_job(job_id, worker)


def run_taiwan_broker_branch_market_refresh_job(
    job_id: int,
    trade_date: date,
    sleep_seconds: float,
    max_stocks: int,
    max_runtime_seconds: int,
) -> None:
    from app.jobs.cooperative import JobPaused, checkpoint_after_transaction, current_job_stop

    def worker(db: Session, progress: ProgressCallback):
        token = current_job_stop.get()
        saved = token.resume_checkpoint if token else None
        slice_started = monotonic()
        slice_stocks = 0

        def checkpoint(evidence):
            nonlocal slice_stocks
            # A restart retries a rolled-back stock as before; ordinary slices
            # retain attempted failures so a failing prefix cannot loop forever.
            restart = evidence.pop("restart_checkpoint", evidence)
            checkpoint_after_transaction(db, restart if token and token.requested.is_set() else evidence)
            if token and evidence["safe_point"] == "stock_transaction_complete":
                slice_stocks += 1
                if (evidence["current"] < evidence["total"]
                        and (slice_stocks >= 8 or monotonic() - slice_started >= 60)):
                    raise JobPaused(evidence, reason="work_slice")

        if saved is None:
            progress(0, 1, "Preparing Taiwan all-market broker-branch collection.")
        return refresh_taiwan_broker_branch_market(
            db,
            trade_date=trade_date,
            sleep_seconds=sleep_seconds,
            max_stocks=max_stocks,
            max_runtime_seconds=max_runtime_seconds,
            progress=progress,
            job_run_id=job_id,
            checkpoint=checkpoint,
            resume_checkpoint=saved,
        )

    run_tracked_job(job_id, worker)


def run_taiwan_broker_branch_behavior_shadow_job(
    job_id: int,
    as_of_trade_date: date,
    lookback_sessions: int,
    methodology_version: str,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Preparing broker-branch shadow behavior materialization.")
        return materialize_broker_branch_behavior_shadow(
            db,
            as_of_trade_date=as_of_trade_date,
            lookback_sessions=lookback_sessions,
            methodology_version=methodology_version,
            progress=progress,
        )

    run_tracked_job(job_id, worker)


def run_stock_daily_metrics_history_job(
    job_id: int,
    stock_id: str,
    start_date: date,
    end_date: date,
    categories: list[str],
    sleep_seconds: float,
    skip_existing: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling stock daily metrics.")
        result = ensure_stock_daily_metrics(
            db=db,
            stock_id=stock_id,
            start_date=start_date,
            end_date=end_date,
            categories=categories,
            sleep_seconds=sleep_seconds,
            skip_existing=skip_existing,
        )
        dates = [date.fromisoformat(item["trade_date"]) for item in result.get("institutional_share_readback", ())
                 if item["status"] == "qualified"]
        if dates:
            from app.jobs.service import SessionLocal
            from app.jobs.tw_fixed_research import wake_after_institutional
            # The venue owner committed its receipts. Release the read snapshot
            # before the independent fixed-research admission rechecks evidence.
            db.rollback()
            result["fixed_research_dispatched"] = wake_after_institutional(
                SessionLocal, stock_ids=[stock_id], trade_dates=dates, now=utc_now())
        if result.get("institutional_share_postcondition_met") is False:
            raise JobExecutionError("TPEX_INSTITUTIONAL_EXACT_SYMBOL_NOT_VERIFIED", result=result)
        return result

    run_tracked_job(job_id, worker)


def run_market_fundamental_metrics_job(
    job_id: int,
    categories: list[str],
    force: bool,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling market fundamental metrics.")
        return ensure_fundamental_metrics(
            db=db,
            categories=categories,
            force=force,
            sleep_seconds=sleep_seconds,
        )

    run_tracked_job(job_id, worker)


def run_taiwan_fundamental_snapshot_refresh_job(
    job_id: int,
    category: str,
    dataset: str,
    expected_key: str,
    completion_target: str,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing Taiwan scheduled fundamental snapshot.")
        result = refresh_taiwan_fundamental_snapshot(
            db,
            category=category,
            dataset=dataset,
            expected_key=expected_key,
            completion_target=completion_target,
            sleep_seconds=sleep_seconds,
            job_run_id=job_id,
        )
        progress(1, 1, "Taiwan scheduled fundamental snapshot finished.")
        return result

    run_tracked_job(job_id, worker)


def run_stock_fundamental_metrics_job(
    job_id: int,
    stock_id: str,
    categories: list[str],
    force: bool,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling stock fundamental metrics.")
        return ensure_stock_fundamental_metrics(
            db=db,
            stock_id=stock_id,
            categories=categories,
            force=force,
            sleep_seconds=sleep_seconds,
        )

    run_tracked_job(job_id, worker)


def run_stock_shareholding_history_job(
    job_id: int,
    stock_id: str,
    from_date: date | None,
    to_date: date | None,
    lookback_weeks: int,
    sleep_seconds: float,
    skip_existing: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling stock shareholding history.")
        return ensure_stock_shareholding_history(
            db=db,
            stock_id=stock_id,
            from_date=from_date,
            to_date=to_date,
            lookback_weeks=lookback_weeks,
            sleep_seconds=sleep_seconds,
            skip_existing=skip_existing,
            **period_checkpoint_arguments(db, 'shareholding_week'),
        )

    run_tracked_job(job_id, worker)


def run_stock_monthly_revenue_history_job(
    job_id: int,
    stock_id: str,
    from_period: date | None,
    to_period: date | None,
    lookback_months: int,
    sleep_seconds: float,
    skip_existing: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling stock monthly revenue history.")
        return ensure_stock_monthly_revenue_history(
            db=db,
            stock_id=stock_id,
            from_period=from_period,
            to_period=to_period,
            lookback_months=lookback_months,
            sleep_seconds=sleep_seconds,
            skip_existing=skip_existing,
            **period_checkpoint_arguments(db, 'revenue_month'),
        )

    run_tracked_job(job_id, worker)


def run_stock_financial_metrics_history_job(
    job_id: int,
    stock_id: str,
    from_fiscal_year: int | None,
    from_quarter: int | None,
    to_fiscal_year: int | None,
    to_quarter: int | None,
    lookback_quarters: int,
    sleep_seconds: float,
    skip_existing: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling stock financial metrics history.")
        return ensure_stock_financial_metrics_history(
            db=db,
            stock_id=stock_id,
            from_fiscal_year=from_fiscal_year,
            from_quarter=from_quarter,
            to_fiscal_year=to_fiscal_year,
            to_quarter=to_quarter,
            lookback_quarters=lookback_quarters,
            sleep_seconds=sleep_seconds,
            skip_existing=skip_existing,
            **period_checkpoint_arguments(db, 'financial_quarter'),
        )

    run_tracked_job(job_id, worker)


def run_stock_selection_refresh_job(
    job_id: int,
    stock_id: str,
    include_today: bool | None,
    sleep_seconds: float,
    profile: str = "full",
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, None, "Refreshing selected stock data.")
        return refresh_selected_stock_data(
            db=db,
            stock_id=stock_id,
            include_today=include_today,
            sleep_seconds=sleep_seconds,
            profile=profile,
            progress=progress,
        )

    run_tracked_job(job_id, worker)


def run_watchlist_group_backfill_job(
    job_id: int,
    group_id: int,
    start_date: date,
    end_date: date,
    source_id: int | None,
    tpex_source_id: int | None,
    include_children: bool,
    enabled_only: bool,
    sleep_seconds: float,
    skip_existing_months: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Backfilling watchlist group daily prices.")
        return backfill_watchlist_group_twse(
            db=db,
            group_id=group_id,
            start_date=start_date,
            end_date=end_date,
            source_id=source_id,
            tpex_source_id=tpex_source_id,
            include_children=include_children,
            enabled_only=enabled_only,
            sleep_seconds=sleep_seconds,
            skip_existing_months=skip_existing_months,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_watchlist_group_refresh_latest_job(
    job_id: int,
    group_id: int,
    to_date: date | None,
    lookback_days: int,
    include_today: bool,
    source_id: int | None,
    tpex_source_id: int | None,
    include_children: bool,
    enabled_only: bool,
    sleep_seconds: float,
    skip_existing_months: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing watchlist group daily prices.")
        refresh_result = refresh_watchlist_group_daily_prices(
            db=db,
            group_id=group_id,
            to_date=to_date,
            lookback_days=lookback_days,
            include_today=include_today,
            source_id=source_id,
            tpex_source_id=tpex_source_id,
            include_children=include_children,
            enabled_only=enabled_only,
            sleep_seconds=sleep_seconds,
            skip_existing_months=skip_existing_months,
            progress_callback=progress,
        )
        reconcile_result = reconcile_watchlist_radar_v2_outcomes(
            db=db,
            group_ids=[group_id],
            modes="action",
            limit=200,
            initialize_limit=200,
        )
        refresh_status = str(refresh_result.get("status") or "success")
        reconcile_status = str(
            reconcile_result.get("status") or "success"
        )
        combined_status = refresh_status
        if refresh_status == "success" and reconcile_status in {
            "partial_success",
            "error",
        }:
            combined_status = "partial_success"
        return {
            **refresh_result,
            "status": combined_status,
            "radar_v2_outcome_reconcile": reconcile_result,
        }

    run_tracked_job(job_id, worker)


def run_watchlist_radar_auto_snapshot_job(
    job_id: int,
    group_ids: str | list[int] | None,
    modes: str,
    include_children: bool,
    enabled_only: bool,
    max_results: int,
    calculation_limit: int,
    use_intraday: bool,
    intraday_limit: int,
    evaluate_before_date: date,
    evaluate_lookback_days: int,
    save_snapshots: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        checkpoint_args = period_checkpoint_arguments(db, "radar_snapshot_scope", yield_after_period=True)
        request = json.loads(db.get(JobRun, job_id).request_json or "{}")
        if checkpoint_args.get("resume_state") is None:
            progress(0, 1, "Running watchlist radar snapshot automation.")
        result = run_watchlist_radar_automation(
            db=db,
            group_ids=group_ids,
            modes=modes,
            include_children=include_children,
            enabled_only=enabled_only,
            max_results=max_results,
            calculation_limit=calculation_limit,
            use_intraday=use_intraday,
            intraday_limit=intraday_limit,
            evaluate_before_date=evaluate_before_date,
            evaluate_lookback_days=evaluate_lookback_days,
            save_snapshots=save_snapshots,
            scheduled=request.get("schedule") == "watchlist_radar_auto_snapshot",
            progress_callback=progress,
            **checkpoint_args,
        )
        if result.get("status") == "error":
            raise JobExecutionError("Radar snapshot collection failed.", result=result)
        if result.get("status") == "partial_success":
            result["status"] = "partial"
            coverage = result["coverage"]
            if coverage["complete"] and coverage["pending_evaluation_count"] and not result["error_count"]:
                result["message"] = (
                    f"Saved all {coverage['covered_count']} radar scopes. "
                    f"{coverage['pending_evaluation_count']} scope outcomes remain pending."
                )
            else:
                result["message"] = "Radar snapshot run partially completed. See scope coverage and errors."
        return result

    run_tracked_job(job_id, worker)


def run_watchlist_radar_outcome_reconcile_job(
    job_id: int,
    group_ids: str | list[int] | None,
    modes: str,
    limit: int,
    initialize_limit: int,
    as_of_trade_date: date | None,
) -> None:
    from app.watchlists.radar_outcome_v2_service import RadarOutcomeWorkSlice

    def worker(db: Session, progress: ProgressCallback):
        job = db.get(JobRun, job_id)
        request = json.loads(job.request_json or "{}")
        work_slice = RadarOutcomeWorkSlice(
            drain_due=request.get("schedule") == "watchlist_radar_v2_outcome_reconcile",
        )
        progress(0, 1, "Reconciling Radar v2 outcomes.")
        result = reconcile_watchlist_radar_v2_outcomes(
            db=db,
            group_ids=group_ids,
            modes=modes,
            limit=limit,
            initialize_limit=initialize_limit,
            as_of_trade_date=as_of_trade_date,
            progress_callback=progress,
            work_slice=work_slice,
            **radar_outcome_checkpoint_arguments(db),
        )
        if result["status"] == "error":
            raise JobExecutionError("Radar v2 outcome reconciliation failed.", result=result)
        if (result["status"] == "partial_success" or result.get("remaining_due_count")
                or result.get("initialization_pending_count") or result.get("yielded")):
            # Preserve the existing JobRun status enum; public_status carries
            # the incomplete data outcome through both summary and detail APIs.
            result["status"] = "partial"
        return result

    run_tracked_job(job_id, worker)


def run_us_watchlist_daily_refresh_job(
    job_id: int,
    group_id: int | None,
    include_children: bool,
    enabled_only: bool,
    outputsize: str,
    adjusted: bool,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing US watchlist daily prices.")
        job = db.get(JobRun, job_id)
        return us_watchlist_operations.refresh_us_watchlist_daily_prices(
            db=db,
            group_id=group_id,
            include_children=include_children,
            enabled_only=enabled_only,
            outputsize=outputsize,
            adjusted=adjusted,
            sleep_seconds=sleep_seconds,
            progress_callback=progress,
            # The POST owner fixes this durable type; scheduler jobs use a
            # different type. No request flag or rollout mode grants scope.
            explicit_operation=(job is not None and job.job_type == "us_market.watchlist_daily_refresh"),
        )

    run_tracked_job(job_id, worker)


def _us_ohlc_repair_snapshot(chart: dict) -> dict:
    return {
        key: chart.get(key)
        for key in (
            "symbol",
            "timeframe",
            "requested_bar_count",
            "available_bar_count",
            "expected_data_date",
            "latest_trade_date",
            "latest_expected_date_present",
            "coverage_status",
            "request_coverage_status",
            "continuity_status",
            "history_status",
            "history_fetch_scope",
            "missing_trade_date_count",
            "missing_trade_dates",
            "missing_trade_dates_truncated",
            "expected_previous_close_trade_date",
            "previous_close_trade_date",
            "previous_close_status",
            "freshness_status",
            "is_current",
            "refresh_recommended",
            "selected_provider",
            "selected_source",
            "selected_event_at",
            "facts_usable",
            "decision_usable",
            "usability_status",
            "limitations",
        )
    }


def _us_ohlc_repair_postcondition(snapshot: dict) -> bool:
    return bool(
        snapshot.get("is_current")
        and snapshot.get("coverage_status") in {"complete", "best_available"}
        and (
            snapshot.get("timeframe") != "daily"
            or snapshot.get("previous_close_status") == "current"
        )
    )


def _run_canonical_us_ohlc_repair(
    db: Session,
    *,
    symbol: str,
    timeframe: str,
    bars: int,
    provider: str | None,
    adjusted: bool,
    max_provider_calls: int,
    force_full: bool,
) -> dict:
    if provider not in {None, "auto", "alphavantage", "yahoo_chart"}:
        raise ValueError("legacy provider path is compatibility-only")
    if adjusted:
        raise ValueError(
            "canonical US daily repair currently supports price_basis=raw only"
        )
    before = _us_ohlc_repair_snapshot(
        read_us_daily_ohlcv_chart(
            db,
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
        )
    )
    if _us_ohlc_repair_postcondition(before):
        return {
            "status": "noop",
            "symbol": before.get("symbol") or symbol,
            "timeframe": timeframe,
            "bars": bars,
            "provider": "canonical",
            "provider_path_compatibility": provider,
            "provider_call_budget": max_provider_calls,
            "provider_call_count": 0,
            "before": before,
            "after": before,
            "refreshes": [],
            "postcondition_met": True,
            "message": "Canonical US OHLC contracts were already satisfied.",
        }

    source_multiplier = {"daily": 1, "weekly": 6, "monthly": 24}[timeframe]
    source_bars = (
        5000
        if force_full
        else min(5000, max(bars + 1, bars * source_multiplier))
    )
    refreshed = USDailyOhlcvPlatform(db).ensure_history_coverage(
        symbol=symbol,
        bars=source_bars,
        max_provider_calls=max_provider_calls,
    )
    after = _us_ohlc_repair_snapshot(
        read_us_daily_ohlcv_chart(
            db,
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
        )
    )
    postcondition_met = _us_ohlc_repair_postcondition(after)
    acquisition = refreshed.result.acquisition
    persistence = refreshed.result.persistence
    return {
        "status": "success" if postcondition_met else "partial_success",
        "symbol": refreshed.identity.instrument.symbol,
        "timeframe": timeframe,
        "bars": bars,
        "provider": "canonical",
        "provider_path_compatibility": provider,
        "provider_call_budget": max_provider_calls,
        "provider_call_count": acquisition.external_calls,
        "inserted_count": persistence.observations_inserted,
        "updated_count": persistence.observations_updated,
        "unchanged_count": persistence.observations_unchanged,
        "before": before,
        "after": after,
        "refreshes": [
            {
                "selected_provider": refreshed.projection.get("selected_provider"),
                "selected_source": refreshed.projection.get("selected_source"),
                "fallback_used": bool(refreshed.projection.get("fallback_used")),
                "selection_reason": refreshed.projection.get("selection_reason"),
                "external_calls": acquisition.external_calls,
                "providers_attempted": list(acquisition.providers_attempted),
                "persistence_committed": persistence.committed,
                "inserted_count": persistence.observations_inserted,
                "updated_count": persistence.observations_updated,
                "unchanged_count": persistence.observations_unchanged,
                "raw_result_ids": list(persistence.raw_result_ids),
                "postcondition_satisfied": refreshed.postcondition_satisfied,
                "temporal_postcondition_satisfied": refreshed.temporal_postcondition_satisfied,
                "coverage_postcondition_satisfied": refreshed.coverage_postcondition_satisfied,
            }
        ],
        "postcondition_met": postcondition_met,
        "message": (
            "Canonical US OHLC repair satisfied cache reread and chart coverage."
            if postcondition_met
            else "Canonical US OHLC refresh completed but chart coverage remains limited."
        ),
    }


def run_us_ohlc_history_repair_job(
    job_id: int,
    symbol: str,
    timeframe: str,
    bars: int,
    provider: str | None,
    adjusted: bool,
    max_provider_calls: int,
    force_full: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, f"Repairing {symbol} US OHLC continuity.")
        result = _run_canonical_us_ohlc_repair(
            db,
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            provider=provider,
            adjusted=adjusted,
            max_provider_calls=max_provider_calls,
            force_full=force_full,
        )
        progress(1, 1, f"Checked {symbol} US OHLC continuity.")
        if not result.get("postcondition_met"):
            after = result.get("after") or {}
            raise JobExecutionError(
                "US OHLC repair postcondition failed: "
                f"symbol={symbol} timeframe={timeframe} bars={bars} "
                f"coverage={after.get('coverage_status')} "
                f"missing_dates={after.get('missing_trade_date_count')}.",
                result=result,
            )
        return result

    run_tracked_job(job_id, worker)


def run_us_priority_ohlc_reconcile_job(
    job_id: int,
    max_runtime_seconds: int | None,
    cursor_symbol: str | None,
    max_symbols: int = 20,
    max_external_calls: int = 20,
    max_provider_attempts: int = 2,
    required_symbols: list[str] | None = None,
    continuation_remaining_count: int | None = None,
    expected_trade_date: str | None = None,
) -> None:
    def worker(_db: Session, progress: ProgressCallback):
        from app.jobs.owner_continuation import owner_continuation_arguments

        import json
        job = _db.get(JobRun, job_id)
        previous_pass = reference = None
        scheduled = isinstance(job, JobRun) and job.target == "priority-research"
        if isinstance(job, JobRun):
            request = json.loads(job.request_json or "{}")
            prior_id = request.get("prior_pass_job_id") or request.get("reference_pass_job_id")
            prior = _db.get(JobRun, prior_id) if prior_id else None
            if prior and prior.job_type == job.job_type and prior.target == job.target and prior.status == "success":
                result = json.loads(prior.result_json or "{}")
                if request.get("prior_pass_job_id"):
                    previous_pass = result.get("pass_audit")
                elif scheduled:
                    reference = result
            _db.rollback()
        return reconcile_us_priority_ohlc(
            batch_research_history=True,
            previous_pass=previous_pass,
            scheduled_validation=scheduled,
            reference_result=reference,
            max_runtime_seconds=max_runtime_seconds,
            cursor_symbol=cursor_symbol,
            max_symbols=max_symbols,
            max_external_calls=max_external_calls,
            max_provider_attempts=max_provider_attempts,
            required_symbols=required_symbols,
            continuation_remaining_count=continuation_remaining_count,
            to_date=date.fromisoformat(expected_trade_date) if expected_trade_date else None,
            progress_callback=progress,
            **owner_continuation_arguments(_db, "us_priority_symbols"),
        )

    run_tracked_job(job_id, worker)


def run_us_intraday_minute_repair_job(
    job_id: int,
    apply: bool,
    max_groups: int,
    max_candidate_rows: int,
    after_group_id: int | None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        operation = "Applying" if apply else "Planning"
        progress(0, 1, f"{operation} bounded US intraday minute repair.")
        audit_manifest_path = None
        if apply:
            audit_manifest_path = (
                settings.us_intraday_minute_repair_audit_dir
                / f"job-{job_id}.json"
            )
        result = repair_us_yahoo_intraday_minute_integrity(
            db,
            apply=apply,
            max_groups=max_groups,
            max_candidate_rows=max_candidate_rows,
            after_group_id=after_group_id,
            audit_manifest_path=audit_manifest_path,
        )
        progress(1, 1, f"{operation} US intraday minute repair completed.")
        return result

    run_tracked_job(job_id, worker)


def run_us_index_intraday_volume_repair_job(
    job_id: int,
    apply: bool,
    max_rows: int,
    after_bar_id: int | None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        operation = "Applying" if apply else "Planning"
        progress(0, 1, f"{operation} bounded US index intraday volume repair.")
        audit_manifest_path = None
        if apply:
            audit_manifest_path = (
                settings.us_index_intraday_volume_repair_audit_dir
                / f"job-{job_id}.json"
            )
        result = repair_us_index_intraday_volume_semantics(
            db,
            apply=apply,
            max_rows=max_rows,
            after_bar_id=after_bar_id,
            audit_manifest_path=audit_manifest_path,
        )
        progress(1, 1, f"{operation} US index intraday volume repair completed.")
        return result

    run_tracked_job(job_id, worker)


def run_cross_market_context_refresh_job(
    job_id: int,
    stock_ids: list[str],
    max_symbols: int,
    provider: str,
    outputsize: str,
    max_runtime_seconds: int,
    requested_capabilities: list[str] | None = None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        return refresh_cross_market_context_sources(
            db,
            stock_ids,
            max_symbols=max_symbols,
            provider=provider,
            outputsize=outputsize,
            max_runtime_seconds=max_runtime_seconds,
            requested_capabilities=requested_capabilities,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_us_daily_price_quality_repair_job(
    job_id: int,
    symbol: str | None,
    dry_run: bool,
    limit: int,
    refresh: bool,
    outputsize: str,
    adjusted: bool,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Repairing US daily price quality.")
        return us_daily_price_quality.repair_us_daily_price_quality(
            db=db,
            symbol=symbol,
            dry_run=dry_run,
            limit=limit,
            refresh=refresh,
            outputsize=outputsize,
            adjusted=adjusted,
            sleep_seconds=sleep_seconds,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_us_watchlist_resource_refresh_job(
    job_id: int,
    group_id: int | None,
    include_children: bool,
    enabled_only: bool,
    include_daily: bool,
    include_sec_facts: bool,
    include_profile: bool,
    include_actions: bool,
    outputsize: str,
    adjusted: bool,
    sleep_seconds: float,
    symbols_filter: list[str] | None = None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing US watchlist resources.")
        return us_watchlist_operations.refresh_us_watchlist_resources(
            db=db,
            **({"symbols_filter": symbols_filter} if symbols_filter is not None else {}),
            group_id=group_id,
            include_children=include_children,
            enabled_only=enabled_only,
            include_daily=include_daily,
            include_sec_facts=include_sec_facts,
            include_profile=include_profile,
            include_actions=include_actions,
            outputsize=outputsize,
            adjusted=adjusted,
            sleep_seconds=sleep_seconds,
            progress_callback=progress,
            **period_checkpoint_arguments(db, "us_watchlist_resource_symbol",
                                          yield_after_period=include_sec_facts and not sleep_seconds),
        )

    run_tracked_job(job_id, worker)


def run_us_sec_sic_sync_job(job_id: int, symbols: list[str] | None = None, coverage_request: dict | None = None) -> None:
    from app.us_market.classification_sync import USSicSyncRequest, sync_us_sic_classification

    def worker(db: Session, progress: ProgressCallback):
        if coverage_request is not None:
            from app.us_market.classification_sync import USSicCoverageSyncRequest, sync_us_sic_coverage
            return sync_us_sic_coverage(db, request=USSicCoverageSyncRequest.model_validate(coverage_request),
                                       progress_callback=progress)
        request = USSicSyncRequest(symbols=symbols)
        progress(0, len(symbols), "Refreshing bounded SEC SIC classifications.")
        result = sync_us_sic_classification(db, request=request, progress_callback=progress)
        return result.model_dump(mode="json")

    run_tracked_job(job_id, worker)


def run_us_sec_form4_sync_job(
    job_id: int,
    scope: str,
    symbol: str | None,
    group_id: int | None,
    include_children: bool,
    enabled_only: bool,
    from_date: date | None,
    to_date: date | None,
    max_symbols: int,
    max_filings_per_symbol: int,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, max(max_symbols, 1), "Refreshing SEC Form 4 filings.")
        return us_ownership_service.sync_form4_scope(
            db,
            scope=scope,
            symbol=symbol,
            group_id=group_id,
            include_children=include_children,
            enabled_only=enabled_only,
            from_date=from_date,
            to_date=to_date,
            max_symbols=max_symbols,
            max_filings_per_symbol=max_filings_per_symbol,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_us_sec_13f_quarter_sync_job(
    job_id: int,
    period_key: str,
    source_url: str,
    force_download: bool,
    force_rebuild: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 5, f"Synchronizing SEC Form 13F release {period_key}.")
        return us_13f_service.sync_13f_release(
            db,
            period_key=period_key,
            source_url=source_url,
            force_download=force_download,
            force_rebuild=force_rebuild,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_us_sec_13f_history_sync_job(
    job_id: int,
    max_releases: int,
    refresh_manifest: bool,
    include_completed: bool,
    force_download: bool,
    force_rebuild: bool,
    stop_on_error: bool,
    rebuild_projections: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, max(max_releases, 1), "Synchronizing SEC Form 13F history manifest.")
        return us_13f_service.sync_13f_history(
            db,
            max_releases=max_releases,
            refresh_manifest=refresh_manifest,
            include_completed=include_completed,
            force_download=force_download,
            force_rebuild=force_rebuild,
            stop_on_error=stop_on_error,
            rebuild_projections=rebuild_projections,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_us_sec_13f_mapping_sync_job(
    job_id: int,
    cusips: list[str],
    max_identifiers: int,
    refresh: bool,
    rebuild_projections: bool,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 2, "Synchronizing OpenFIGI CUSIP mappings for SEC Form 13F.")
        mapping = us_13f_mapping.sync_13f_identifier_mappings(
            db,
            cusips=cusips or None,
            max_identifiers=max_identifiers,
            refresh=refresh,
        )
        progress(1, 2, "Rebuilding bounded SEC Form 13F symbol projections.")
        projection = (
            us_13f_analytics.rebuild_13f_symbol_quarter_projections(db)
            if rebuild_projections
            else None
        )
        progress(2, 2, "SEC Form 13F identifier mapping sync completed.")
        return {"mapping": mapping, "projection": projection}

    run_tracked_job(job_id, worker)


def run_jp_watchlist_resource_refresh_job(
    job_id: int,
    group_id: int | None,
    include_children: bool,
    enabled_only: bool,
    include_daily: bool,
    include_fundamentals: bool,
    outputsize: str,
    provider: str,
    sleep_seconds: float,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing JP watchlist resources.")
        return jp_market_service.refresh_jp_watchlist_resources(
            db=db,
            group_id=group_id,
            include_children=include_children,
            enabled_only=enabled_only,
            include_daily=include_daily,
            include_fundamentals=include_fundamentals,
            outputsize=outputsize,
            provider=provider,
            sleep_seconds=sleep_seconds,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)


def run_kr_watchlist_resource_refresh_job(
    job_id: int,
    group_id: int | None,
    include_children: bool,
    enabled_only: bool,
    include_daily: bool,
    include_investors: bool,
    include_fundamentals: bool,
    outputsize: str,
    provider: str,
    sleep_seconds: float,
    max_symbols: int | None = None,
) -> None:
    def worker(db: Session, progress: ProgressCallback):
        progress(0, 1, "Refreshing KR watchlist resources.")
        return kr_market_service.refresh_kr_watchlist_resources(
            db=db,
            group_id=group_id,
            include_children=include_children,
            enabled_only=enabled_only,
            include_daily=include_daily,
            include_investors=include_investors,
            include_fundamentals=include_fundamentals,
            outputsize=outputsize,
            provider=provider,
            sleep_seconds=sleep_seconds,
            max_symbols=max_symbols,
            progress_callback=progress,
        )

    run_tracked_job(job_id, worker)
