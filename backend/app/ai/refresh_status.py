from __future__ import annotations

from datetime import datetime, timezone

from numbers import Real
from typing import Any

from sqlalchemy.orm import Session

from app.ai import agentic_policy, capability_contract
from app.jobs import service as job_service
from app.jobs.taiwan_intraday_demand import consumer_request, safe_demand_failure, FAILURE_REASONS


AI_REFRESH_JOB_TYPE = "ai.tool_refresh"
PUBLIC_STATUS_VERSION = "omi.ai.refresh.status.v1"
PUBLIC_DEMAND_REASONS = frozenset({
    "CANONICAL_CURRENT_SESSION_READY", "CURRENT_SESSION_BASELINE_NOT_READY",
    "COMPLETED_SESSION_COVERAGE_INCOMPLETE",
    "CANONICAL_PERSISTENCE_REJECTED", "TW_INTRADAY_DEMAND_EXPIRED",
    "TW_INTRADAY_DEMAND_SUBMIT_FAILED", "TW_INTRADAY_DEMAND_TIMEOUT",
    "TW_INTRADAY_DEMAND_ACQUISITION_FAILED", "TW_INTRADAY_DEMAND_PROVIDER_BACKOFF",
    "TW_INTRADAY_DEMAND_INSTRUMENT_UNAVAILABLE", "TW_INTRADAY_DEMAND_FAILED",
    "TW_INTRADAY_DEMAND_CAPACITY_WAIT",
})


def _demand_coverage(result: dict) -> dict:
    """Project only recorded Base-1m coverage, independent of write counts."""
    summary = {key: result[key] for key in (
        "target_expected_bucket_count", "target_covered_bucket_count",
        "verified_no_trade_bucket_count", "latest_tail_missing_bucket_count",
    ) if type(result.get(key)) is int and result[key] >= 0}
    if type(result.get("market_semantics_usable")) is bool:
        summary["market_semantics_usable"] = result["market_semantics_usable"]

    def timestamp(value):
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        return parsed.isoformat() if parsed.tzinfo else None

    end = timestamp(result.get("target_coverage_end_at"))
    if end:
        summary["target_coverage_end_at"] = end
    ranges = result.get("missing_ranges")
    if isinstance(ranges, list):
        summary["missing_range_count"] = len(ranges)
        if ranges and isinstance(ranges[0], dict):
            gap = ranges[0]
            start, stop = timestamp(gap.get("start_at")), timestamp(gap.get("end_at"))
            count = gap.get("bucket_count")
            if start and stop and type(count) is int and count > 0:
                summary["first_missing_range"] = dict(start_at=start, end_at=stop, bucket_count=count)
    return summary


class AiRefreshJobNotFoundError(Exception):
    """Raised when an id is unknown or is not a public AI refresh job."""


def _operation(
    *,
    request: dict[str, Any],
    result: dict[str, Any],
) -> str | None:
    result_tool = str(result.get("tool") or "").strip()
    if result_tool in agentic_policy.ALLOWED_TOOLS:
        return result_tool
    for value in request.get("requested_capabilities") or []:
        candidate = str(value or "").strip()
        if candidate in agentic_policy.ALLOWED_TOOLS:
            return candidate
    return None


def _target_type(operation: str | None) -> str | None:
    if operation == "tw.refresh_index_intraday_bars":
        return "tw_index"
    if operation == "tw.refresh_watchlist_evidence":
        return "watchlist"
    if operation == "cross_market.refresh_context" or str(operation).startswith(
        "tw."
    ):
        return "tw_stock"
    if str(operation).startswith("us."):
        return "us_stock"
    if str(operation).startswith("jp."):
        return "jp_index" if "index" in str(operation) else "jp_stock"
    if str(operation).startswith("kr."):
        return "kr_index" if "index" in str(operation) else "kr_stock"
    if str(operation).startswith("crypto."):
        return "crypto_asset"
    return None


def _requested_capabilities(request: dict[str, Any]) -> list[str]:
    return list(
        dict.fromkeys(
            str(value).strip()
            for value in request.get("requested_capabilities") or []
            if str(value).strip() in capability_contract.CAPABILITIES
        )
    )


def _numeric_summary(value: Any) -> dict[str, Real]:
    if not isinstance(value, dict):
        return {}
    summary: dict[str, Real] = {}
    for key, item in value.items():
        if (
            isinstance(item, Real)
            and not isinstance(item, bool)
            and (
                str(key).endswith("_count")
                or str(key)
                in {
                    "rows",
                    "points",
                    "requested",
                    "returned",
                }
            )
        ):
            summary[str(key)] = item
    nested = value.get("result")
    if isinstance(nested, dict):
        for key, item in _numeric_summary(nested).items():
            summary.setdefault(key, item)
    return summary


def _operation_status(public_status: str) -> str:
    return {
        "queued": "queued",
        "running": "running",
        "completed": "succeeded",
        "partial": "partial",
        "failed": "failed",
        "cancelled": "cancelled",
        "expired": "expired",
    }.get(public_status, "unknown")


def _evidence_status(public_status: str) -> str:
    return {
        "completed": "rebuild_required",
        "partial": "partial_rebuild_required",
    }.get(public_status, "unobserved")


def taiwan_intraday_resume(
    *, target: dict[str, Any], trade_date: str, requested_interval: str,
) -> dict[str, Any]:
    """Caller-owned read shape, separate from the shared Base-1m job."""
    return {
        "tool": "omi.ask",
        "arguments": {
            "contract_version": "omi.decision.v4",
            "question": "Rebuild evidence after the selected background refresh.",
            "target": target,
            "selection": {"include": ["intraday.bars"]},
            "output": "evidence_only",
            "analysis_horizon": "intraday",
            "realtime_policy": "cache_only",
            "mode": "data_only",
            "refresh_if_missing": False,
            "market_data_params": {
                "trade_date": trade_date, "include_intraday": True,
                "intraday_interval": requested_interval,
            },
        },
    }


def read_refresh_status(
    *,
    db: Session,
    job_id: int,
) -> dict[str, Any]:
    try:
        job = job_service.get_job(db, job_id)
    except job_service.JobRunNotFoundError as exc:
        raise AiRefreshJobNotFoundError(
            f"AI refresh job id={job_id} not found."
        ) from exc
    demand = consumer_request(job)
    quantity_range = None
    if job.job_type in {"market.twse_daily_price_backfill", "market.tpex_daily_price_backfill"}:
        from app.market.tw_instrument import resolve_taiwan_instrument
        from app.market.backfill import native_quantity_window
        try:
            instrument = resolve_taiwan_instrument(db, job.target)
            window = native_quantity_window(db, instrument=instrument, job_type=job.job_type,
                                            target=job.target, request_json=job.request_json)
            if window:
                quantity_range = {"from": window[0].isoformat(), "to": window[1].isoformat()}
        except ValueError:
            pass
    serialized = job_service.serialize_job(job, include_payload=True)
    request = serialized.get("request") or {}
    volume_job = (job.job_type == "market.index_summary_refresh" and
                  (job.target == "all" or str(job.target or "").startswith(("tw_volume_baseline:", "tw_volume_history:", "tw_volume_current:")))
                  and isinstance(request, dict) and request.get("scope") == "tw_market_indices")
    if str(job.job_type) != AI_REFRESH_JOB_TYPE and demand is None and quantity_range is None and not volume_job:
        # Deliberately hide whether a non-AI job id exists.
        raise AiRefreshJobNotFoundError(
            f"AI refresh job id={job_id} not found."
        )

    request = (
        serialized.get("request")
        if isinstance(serialized.get("request"), dict)
        else {}
    )
    result = (
        serialized.get("result")
        if isinstance(serialized.get("result"), dict)
        else {}
    )
    public_status = str(serialized.get("public_status") or "unknown")
    if demand is not None and public_status == "queued" and datetime.now(timezone.utc) >= datetime.fromisoformat(demand["expires_at"]):
        # Expiration is a read projection; only a command may terminalize a row.
        public_status = "expired"
    operation = _operation(request=request, result=result)
    capabilities = _requested_capabilities(request)
    target_id = str(serialized.get("target") or "").strip() or None
    target_type = _target_type(operation)
    if volume_job:
        operation = "market.index_summary_refresh"
        capabilities = ["market.volume_state"]
        target_id = "TW"
        target_type = "market"
        if job.status == "paused":
            public_status = "queued"
    if demand is not None:
        operation = "tw.refresh_intraday_bars"
        capabilities = ["intraday.bars"]
        target_id = demand["stock_id"]
        target_type = "tw_stock"
    if quantity_range is not None:
        operation = "tw.refresh_daily_price"
        capabilities = ["technical.indicators"]
        target_type = "tw_stock"
        if job.status == "paused":
            public_status = "queued"
    target = {
        **({"type": target_type} if target_type else {}),
        **({"id": target_id} if target_id else {}),
        **({"market": "TW"} if volume_job else {}),
    }
    evidence_rebuild_required = public_status in {"completed", "partial"}
    resume = None
    resume_requirements = None
    if evidence_rebuild_required and target_type and target_id and capabilities:
        resume = {
            "tool": "omi.ask",
            "arguments": {
                "contract_version": "omi.decision.v4",
                "question": "Rebuild evidence after the selected background refresh.",
                "target": target,
                "selection": {"include": capabilities},
                "output": "evidence_only",
                "realtime_policy": "cache_only",
                "mode": "data_only",
                "refresh_if_missing": False,
            },
        }
        if volume_job and result.get("comparison_checked_at") and result.get("comparison_minute"):
            readback_key = "volume_history_readback" if result.get("historical_acquisition") else "volume_replay_readback"
            resume["arguments"]["market_data_params"] = {readback_key: {
                "checked_at": result["comparison_checked_at"], "comparison_minute": result["comparison_minute"]}}
        elif demand is not None:
            # A coalesced job can serve callers requesting different intervals.
            # Its stored interval=1m describes acquisition, not any caller's read.
            resume = None
            resume_requirements = {
                "reason_code": "ORIGINAL_REQUEST_CONTEXT_REQUIRED",
                "target": target, "trade_date": demand["trade_date"],
                "required_fields": ["market_data_params.intraday_interval"],
                "instruction": (
                    "Use the originating action's job.resume, or reissue its "
                    "omi.ask with this exact target/date and the original requested "
                    "interval under cache_only with external fetch disabled. "
                    "The materialization interval cannot restore the caller interval."
                ),
            }
        elif quantity_range is not None:
            resume = None
            resume_requirements = {
                "reason_code": "ORIGINAL_REQUEST_CONTEXT_REQUIRED", "target": target,
                "required_fields": ["selection.parameters.technical.indicators"],
                "instruction": "Repeat the original intervals, methods and price basis with cache_only.",
            }
        elif operation == "tw.refresh_index_intraday_bars":
            params = request.get("market_data_params") if isinstance(request.get("market_data_params"), dict) else {}
            if params.get("trade_date") and params.get("intraday_interval"):
                resume = taiwan_intraday_resume(
                    target=target, trade_date=params["trade_date"],
                    requested_interval=params["intraday_interval"],
                )
            else:
                resume = None
                resume_requirements = {
                    "reason_code": "ORIGINAL_REQUEST_CONTEXT_REQUIRED",
                    "required_fields": ["market_data_params.trade_date", "market_data_params.intraday_interval"],
                }

    error = None
    demand_failure = safe_demand_failure(result.get("last_failure")) if demand else None
    demand_reason = result.get("reason_code")
    if not isinstance(demand_reason, str) or demand_reason not in PUBLIC_DEMAND_REASONS:
        demand_reason = None
    if public_status in {"failed", "cancelled", "expired"}:
        error = {
            "code": f"AI_REFRESH_{public_status.upper()}",
            "message": (
                "Background refresh did not complete. Inspect OMI provider events "
                "or source health for redacted diagnostics."
            ),
            "retryable": public_status == "failed",
        }
    if demand and public_status in {"partial", "failed"} and demand_reason in FAILURE_REASONS:
        error = {
            "code": demand_reason,
            "message": "Background materialization failed; cached evidence may still be available.",
            "retryable": True,
            "diagnostic": demand_failure,
        }

    if quantity_range is not None:
        summary = {key: result[key] for key in ("requested_month_count", "fetched_month_count", "inserted_count")
                   if type(result.get(key)) is int}
        months = result.get("months")
        if isinstance(months, list) and months and all(
                isinstance(row, dict) and type(row.get("external_call_count")) is int for row in months):
            summary["external_call_count"] = sum(row["external_call_count"] for row in months)
        if isinstance(result.get("remaining_dates"), list):
            summary["remaining_date_count"] = len(result["remaining_dates"])
            summary["remaining_date_count_basis"] = "original_job_receipt"
            summary["remaining_date_count_as_of"] = serialized.get("ended_at") or serialized.get("updated_at")
    elif volume_job:
        summary = {key: result[key] for key in ("verified_keys", "minute_state_rows", "index_count",
            "requested_dates", "remaining_dates", "qualified_date_count", "comparison_checked_at", "comparison_minute",
            "external_call_count", "volume_postcondition", "attempted_dates", "historical_acquisition",
            "comparison_trade_date", "raw_result_ids", "date_limitations", "admission_reason",
            "attempt_external_call_count", "next_retry_at", "retryable_venues") if key in result}
    elif demand is not None:
        summary = {key: result[key] for key in ("attempt_count", "external_call_count", "external_call_budget_used",
                   "bars_written_count", "reread_count", "current_session_bar_count") if type(result.get(key)) is int}
        summary.update(_demand_coverage(result))
    else:
        summary = _numeric_summary(result)
    return {
        "kind": "ai_refresh_status",
        "version": PUBLIC_STATUS_VERSION,
        "job_id": int(job.id),
        "job_type": str(job.job_type),
        "status": public_status,
        "operation_status": _operation_status(public_status),
        "evidence_status": _evidence_status(public_status),
        "operation": operation,
        "target": target,
        "requested_capabilities": capabilities,
        "produced_capabilities": list(
            capability_contract.canonical_fill_operation_produced_capabilities().get(
                operation or "",
                (),
            )
        ),
        "provider_set": [] if demand is not None or quantity_range is not None else [
            str(value)
            for value in request.get("provider_set") or []
            if str(value).strip()
        ],
        "date_range": quantity_range or ({"from": demand["trade_date"], "to": demand["trade_date"]} if demand is not None else (
            request.get("date_range")
            if isinstance(request.get("date_range"), dict)
            else {}
        )),
        "include_today": request.get("include_today"),
        "progress": {
            "current": int(serialized.get("progress_current") or 0),
            "total": int(serialized.get("progress_total") or 0),
        },
        "result_summary": summary,
        "requested_trade_date": demand["trade_date"] if demand else None,
        "reason_code": (
            demand_reason if demand else None
        ),
        "next_retry_at": result.get("next_retry_at") if demand and public_status == "queued" else None,
        "expires_at": demand["expires_at"] if demand else None,
        "retry_not_before_at": result.get("retry_not_before_at") if demand else None,
        "materialization": ({
            **{key: result.get(key) for key in (
                "reread_ready", "reread_trade_date", "snapshot_phase", "snapshot_revision",
                "external_call_count", "bars_written_count",
            )},
            "last_failure": demand_failure,
        } if demand else None),
        "evidence_rebuild_required": evidence_rebuild_required,
        "retryable": bool(error and error.get("retryable")),
        "error": error,
        "created_at": serialized.get("created_at"),
        "started_at": serialized.get("started_at"),
        "finished_at": serialized.get("ended_at"),
        "updated_at": serialized.get("updated_at"),
        "poll_url": f"/api/ai/refresh-status/{job.id}",
        "resume": resume,
        "resume_requirements": resume_requirements,
    }
