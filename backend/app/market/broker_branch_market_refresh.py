from __future__ import annotations

from datetime import date
import logging
from time import monotonic, sleep
from typing import Callable

from sqlalchemy.orm import Session

from app.db.models import BrokerBranchTradeDaily, BrokerBranchSnapshotQuality, SourceRegistry
from app.market.broker_branch import (
    NSTOCK_BRANCH_SOURCE_NAME,
    NSTOCK_BRANCH_TOP15_URL,
    ensure_broker_branch_daily,
    prior_branch_release_receipts,
    probe_broker_branch_release,
)
from app.market.broker_branch_quality import (
    reconcile_nstock_snapshot_quality_from_trade_rows,
    NSTOCK_BROKER_BRANCH_CONTRACT_VERSION,
    BROKER_BRANCH_FETCH_EMPTY, BROKER_BRANCH_FETCH_SUCCESS, BROKER_BRANCH_FETCH_PARTIAL,
)
from app.market.tw_universe import (
    TAIWAN_STOCK_INSTRUMENT_TYPE,
    TAIWAN_STOCK_MARKETS,
    list_taiwan_stock_ids,
)
from app.observability.provider_health import record_provider_event


logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int | None, int | None, str | None], None]


def list_taiwan_broker_branch_stock_ids(db: Session) -> list[str]:
    """Return the active TWSE/TPEx ordinary-stock universe in stable order."""
    return list_taiwan_stock_ids(db)


def _covered_stock_ids(
    db: Session,
    *,
    trade_date: date,
    universe: list[str],
) -> set[str]:
    if not universe:
        return set()

    return {
        row[0]
        for row in (
            db.query(BrokerBranchTradeDaily.stock_id)
            .filter(BrokerBranchTradeDaily.trade_date == trade_date)
            .filter(BrokerBranchTradeDaily.stock_id.in_(universe))
            .distinct()
            .all()
        )
    }


def get_taiwan_broker_branch_market_coverage(
    db: Session,
    *,
    trade_date: date,
    plan_acquisition: bool = False,
) -> dict:
    universe = list_taiwan_broker_branch_stock_ids(db)
    covered = _covered_stock_ids(db, trade_date=trade_date, universe=universe)
    missing = [stock_id for stock_id in universe if stock_id not in covered]
    return {
        "trade_date": trade_date,
        "expected_count": len(universe),
        "covered_count": len(covered),
        "missing_count": len(missing),
        "complete": bool(universe) and not missing,
        **(_collection_state(db, trade_date, universe, covered)[1] if plan_acquisition else {}),
    }


def _completed_snapshot_ids(db: Session, trade_date: date, universe: list[str]) -> set[str]:
    """Valid same-date acquisition (including empty) is not full coverage."""
    return {row[0] for row in db.query(BrokerBranchSnapshotQuality.stock_id).join(
        SourceRegistry, SourceRegistry.id == BrokerBranchSnapshotQuality.source_id,
    ).filter(
        SourceRegistry.source_name == NSTOCK_BRANCH_SOURCE_NAME,
        BrokerBranchSnapshotQuality.stock_id.in_(universe),
        BrokerBranchSnapshotQuality.expected_trade_date == trade_date,
        BrokerBranchSnapshotQuality.provider_trade_date == trade_date,
        BrokerBranchSnapshotQuality.source_contract_version == NSTOCK_BROKER_BRANCH_CONTRACT_VERSION,
        BrokerBranchSnapshotQuality.fetch_status.in_(
            (BROKER_BRANCH_FETCH_EMPTY, BROKER_BRANCH_FETCH_SUCCESS, BROKER_BRANCH_FETCH_PARTIAL)),
    ).all()}


def _collection_state(
    db: Session, trade_date: date, universe: list[str], covered: set[str],
) -> tuple[set[str], dict]:
    """Keep ranking coverage, same-day acquisition and dated non-trading evidence separate."""
    missing = set(universe) - covered
    acquired = _completed_snapshot_ids(db, trade_date, sorted(missing)) if missing else set()
    prior = prior_branch_release_receipts(db, stock_ids=missing - acquired, trade_date=trade_date)
    unavailable = {}
    if prior:
        from app.market.daily_ohlcv_platform import qualify_taiwan_eod_universe

        proofs = qualify_taiwan_eod_universe(db, trade_date=trade_date)["collection_dispositions"]
        for symbol, receipt in prior.items():
            proof = proofs.get(symbol, {})
            if proof.get("symbol") != symbol or proof.get("trade_date") != trade_date.isoformat():
                continue
            # A regular board-lot bar can be absent while odd lots still traded.
            if (proof.get("reason") == "VERIFIED_NO_TRADE"
                    and proof.get("full_share_activity") == (0, 0, 0)
                    and proof.get("consolidated_receipts")) or (
                proof.get("reason") == "OFFICIAL_SUSPENSION" and proof.get("receipt_id") and proof.get("sha256")
            ):
                unavailable[symbol] = {"provider": receipt, "exchange": proof}
    completed = covered | acquired | set(unavailable)
    remaining = len(set(universe) - completed)
    return completed, {
        "acquisition_remaining_count": remaining,
        "acquisition_complete": bool(universe) and remaining == 0,
        "acquired_without_rows_count": len(acquired),
        "no_trade_count": sum(v["exchange"]["reason"] == "VERIFIED_NO_TRADE" for v in unavailable.values()),
        "suspended_count": sum(v["exchange"]["reason"] == "OFFICIAL_SUSPENSION" for v in unavailable.values()),
        "unavailable_receipts": unavailable,
    }


def _record_collection_event(
    db: Session,
    *,
    trade_date: date,
    status: str,
    message: str,
    detail: dict,
    job_run_id: int | None,
    error_message: str | None = None,
) -> None:
    try:
        record_provider_event(
            db,
            market="tw",
            provider="nstock",
            resource="broker_branch_trade_daily",
            target="all-stocks",
            status=status,
            event_type="scheduled_collection",
            source_url=NSTOCK_BRANCH_TOP15_URL,
            message=message,
            error_message=error_message,
            detail={"trade_date": trade_date.isoformat(), **detail},
            job_run_id=job_run_id,
        )
    except Exception:
        db.rollback()
        logger.warning(
            "Failed to record Taiwan broker-branch collection event.",
            exc_info=True,
        )


def _reconcile_existing_snapshot_quality(
    db: Session,
    *,
    trade_date: date,
    covered_stock_ids: set[str],
) -> dict[str, int | str]:
    try:
        result = reconcile_nstock_snapshot_quality_from_trade_rows(
            db,
            source_name=NSTOCK_BRANCH_SOURCE_NAME,
            expected_trade_date=trade_date,
            stock_ids=sorted(covered_stock_ids),
            max_stocks=max(len(covered_stock_ids), 1),
        )
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def refresh_taiwan_broker_branch_market(
    db: Session,
    *,
    trade_date: date,
    sleep_seconds: float = 0.5,
    max_stocks: int = 2500,
    max_runtime_seconds: int = 7200,
    progress: ProgressCallback | None = None,
    job_run_id: int | None = None,
    checkpoint: Callable[[dict], None] | None = None,
    resume_checkpoint: dict | None = None,
) -> dict:
    """Collect the latest nStock Top15 snapshot for the ordinary-stock universe.

    The upstream endpoint exposes only its latest trading date, so this routine
    intentionally validates the provider date before starting the all-market
    loop. Existing stock/date rows are never fetched again.
    """
    state = resume_checkpoint.get("state") if resume_checkpoint else None
    offset = (state["offset"] if state else
              resume_checkpoint.get("current", 0) if resume_checkpoint else 0)
    current = max(offset + state["completed"] if state else offset,
                  resume_checkpoint.get("current", 0) if resume_checkpoint else 0)
    progress_floor = current
    total = offset + len(state["candidates"]) if state else max(
        resume_checkpoint.get("total", 1) if resume_checkpoint else 1, 1)

    def safe_point(name, current, total, **detail):
        nonlocal progress_floor
        progress_floor = max(progress_floor, current)
        if checkpoint:
            db.commit()
            checkpoint({"safe_point": name, "current": progress_floor, "total": total,
                        **({"state": state.copy()} if state else {}), **detail})

    safe_point("before_universe", current, total)
    universe = list_taiwan_broker_branch_stock_ids(db)
    covered_before = _covered_stock_ids(
        db,
        trade_date=trade_date,
        universe=universe,
    )
    quality_reconciliation = state["quality_reconciliation"] if state else _reconcile_existing_snapshot_quality(
        db,
        trade_date=trade_date,
        covered_stock_ids=covered_before,
    )
    completed_before, acquisition = _collection_state(db, trade_date, universe, covered_before)
    missing = [stock_id for stock_id in universe if stock_id not in completed_before]
    request_budget = max(int(max_stocks), 1)
    candidates = state["candidates"] if state else missing[:max(request_budget - offset, 0)]
    total = max(offset + len(candidates), 1)

    if not universe:
        result = {
            "status": "partial",
            "reason": "empty_universe",
            **acquisition,
            "trade_date": trade_date,
            "source_name": NSTOCK_BRANCH_SOURCE_NAME,
            "expected_count": 0,
            "covered_before_count": 0,
            "covered_count": 0,
            "remaining_count": 0,
            "request_count": 0,
            "success_count": 0,
            "no_data_count": 0,
            "no_data_stock_ids": [],
            "no_data_samples_are_capped": False,
            "error_count": 0,
            "error_samples_are_capped": False,
            "errors": [],
            "quality_reconciliation": quality_reconciliation,
        }
        _record_collection_event(
            db,
            trade_date=trade_date,
            status="error",
            message="Taiwan broker-branch collection has no eligible stock universe.",
            detail=result,
            job_run_id=job_run_id,
            error_message="No active TWSE/TPEx ordinary stocks were found.",
        )
        return result

    if not missing and state is None:
        if progress:
            progress(max(current, 1), max(total, current, 1),
                     "Taiwan broker-branch snapshots already persisted; coverage may remain partial.")
        return {
            "status": "completed" if len(covered_before) == len(universe) else "partial",
            "reason": "already_complete" if len(covered_before) == len(universe) else "snapshots_attempted",
            **acquisition,
            "trade_date": trade_date,
            "source_name": NSTOCK_BRANCH_SOURCE_NAME,
            "expected_count": len(universe),
            "covered_before_count": len(covered_before),
            "covered_count": len(covered_before),
            "remaining_count": len(universe) - len(covered_before),
            "request_count": 0,
            "success_count": 0,
            "no_data_count": 0,
            "no_data_stock_ids": [],
            "no_data_samples_are_capped": False,
            "error_count": 0,
            "error_samples_are_capped": False,
            "errors": [],
            "quality_reconciliation": quality_reconciliation,
        }

    probe_stock_id = "2330" if "2330" in universe else universe[0]
    safe_point("before_probe", current, total)
    try:
        # A slice continues the same date-validated loop, not a new collection.
        probe = ({"trade_date": date.fromisoformat(state["provider_trade_date"])} if state else
                 probe_broker_branch_release(probe_stock_id))
    except Exception as exc:
        db.rollback()
        result = {
            "status": "partial",
            "reason": "provider_probe_failed",
            **acquisition,
            "trade_date": trade_date,
            "source_name": NSTOCK_BRANCH_SOURCE_NAME,
            "expected_count": len(universe),
            "covered_before_count": len(covered_before),
            "covered_count": len(covered_before),
            "remaining_count": len(universe) - len(covered_before),
            "request_count": 1,
            "success_count": 0,
            "no_data_count": 0,
            "no_data_stock_ids": [],
            "no_data_samples_are_capped": False,
            "error_count": 1,
            "error_samples_are_capped": False,
            "errors": [{"stock_id": probe_stock_id, "error": str(exc)}],
            "quality_reconciliation": quality_reconciliation,
        }
        _record_collection_event(
            db,
            trade_date=trade_date,
            status="error",
            message="Taiwan broker-branch provider readiness probe failed.",
            detail=result,
            job_run_id=job_run_id,
            error_message=str(exc),
        )
        return result

    provider_trade_date = probe["trade_date"]
    if provider_trade_date != trade_date:
        result = {
            "status": "partial",
            "reason": "provider_not_ready",
            **acquisition,
            "trade_date": trade_date,
            "provider_trade_date": provider_trade_date,
            "source_name": NSTOCK_BRANCH_SOURCE_NAME,
            "expected_count": len(universe),
            "covered_before_count": len(covered_before),
            "covered_count": len(covered_before),
            "remaining_count": len(universe) - len(covered_before),
            "request_count": 1,
            "success_count": 0,
            "no_data_count": 0,
            "no_data_stock_ids": [],
            "no_data_samples_are_capped": False,
            "error_count": 0,
            "error_samples_are_capped": False,
            "errors": [],
            "quality_reconciliation": quality_reconciliation,
        }
        _record_collection_event(
            db,
            trade_date=trade_date,
            status="stale",
            message="Taiwan broker-branch provider has not released the expected date yet.",
            detail=result,
            job_run_id=job_run_id,
        )
        return result

    started_at = monotonic()
    if state is None:
        state = dict(candidates=candidates, completed=0, offset=offset,
                     provider_trade_date=provider_trade_date.isoformat(),
                     covered_before_count=len(covered_before), missing_count=len(missing),
                     quality_reconciliation=quality_reconciliation, elapsed_seconds=0.0,
                     attempted_count=0, success_count=0, no_data_count=0, error_count=0,
                     no_data_stock_ids=[], errors=[])
    elapsed_before = state["elapsed_seconds"]
    attempted_count = state["attempted_count"]
    success_count = state["success_count"]
    no_data_count = state["no_data_count"]
    error_count = state["error_count"]
    no_data_stock_ids: list[str] = list(state["no_data_stock_ids"])
    errors: list[dict[str, str]] = list(state["errors"])
    stopped_reason: str | None = None
    delay_seconds = max(float(sleep_seconds), 0.0)
    runtime_limit = max(int(max_runtime_seconds), 1)

    for index in range(state["completed"] + 1, len(candidates) + 1):
        stock_id = candidates[index - 1]
        safe_point("before_stock", offset + index - 1, total, trade_date=trade_date.isoformat())
        if elapsed_before + monotonic() - started_at >= runtime_limit:
            stopped_reason = "max_runtime_reached"
            break

        restart_checkpoint = None
        before_stock = state.copy()
        try:
            # Source DB remains the authority if another original job persisted
            # this stock while the continuation was waiting (including empty).
            rows = [] if stock_id in completed_before else ensure_broker_branch_daily(
                db,
                stock_id=stock_id,
                trade_date=trade_date,
                force=False,
            )
            if stock_id not in completed_before:
                attempted_count += 1
            if rows:
                success_count += 1
            elif stock_id not in completed_before:
                no_data_count += 1
                if len(no_data_stock_ids) < 100:
                    no_data_stock_ids.append(stock_id)
        except Exception as exc:
            db.rollback()
            attempted_count += 1
            error_count += 1
            if len(errors) < 50:
                errors.append({"stock_id": stock_id, "error": str(exc)})
            logger.warning(
                "Taiwan broker-branch collection failed stock_id=%s trade_date=%s: %s",
                stock_id,
                trade_date,
                exc,
            )
            restart_checkpoint = {"safe_point": "before_stock", "state": before_stock,
                                  "trade_date": trade_date.isoformat(),
                                  "current": offset + index, "total": total}

        state.update(completed=index, elapsed_seconds=elapsed_before + monotonic() - started_at,
                     attempted_count=attempted_count, success_count=success_count,
                     no_data_count=no_data_count, error_count=error_count,
                     no_data_stock_ids=list(no_data_stock_ids), errors=list(errors))

        if progress and (index == 1 or index % 10 == 0 or index == len(candidates)):
            progress(
                offset + index,
                total,
                (
                    "Collecting Taiwan broker-branch daily snapshots "
                    f"({offset + index}/{total}; saved={success_count}; "
                    f"empty={no_data_count}; errors={error_count})."
                ),
            )

        # ensure_* owns stock commit/rollback; end progress/read transactions
        # before acknowledging, never interrupt provider IO.
        safe_point("stock_transaction_complete", offset + index, total, stock_id=stock_id,
                   trade_date=trade_date.isoformat(),
                   **({"restart_checkpoint": restart_checkpoint} if restart_checkpoint else {}))

        if delay_seconds > 0 and index < len(candidates):
            sleep(delay_seconds)

    covered_after = _covered_stock_ids(
        db,
        trade_date=trade_date,
        universe=universe,
    )
    remaining_count = len(universe) - len(covered_after)
    _, acquisition = _collection_state(db, trade_date, universe, covered_after)
    if remaining_count == 0:
        status = "completed"
        reason = "coverage_complete"
    else:
        status = "partial"
        reason = stopped_reason or (
            "batch_limit_reached"
            if state["missing_count"] > len(candidates)
            else "missing_provider_data"
        )

    result = {
        "status": status,
        "reason": reason,
        "trade_date": trade_date,
        "provider_trade_date": provider_trade_date,
        "source_name": NSTOCK_BRANCH_SOURCE_NAME,
        "expected_count": len(universe),
        "covered_before_count": state["covered_before_count"],
        "covered_count": len(covered_after),
        "remaining_count": remaining_count,
        **acquisition,
        "request_count": attempted_count + 1,
        "success_count": success_count,
        "no_data_count": no_data_count,
        "no_data_stock_ids": no_data_stock_ids,
        "no_data_samples_are_capped": no_data_count > len(no_data_stock_ids),
        "error_count": error_count,
        "error_samples_are_capped": error_count > len(errors),
        "errors": errors,
        "quality_reconciliation": quality_reconciliation,
        "max_stocks": request_budget,
        "max_runtime_seconds": runtime_limit,
        "sleep_seconds": delay_seconds,
    }
    _record_collection_event(
        db,
        trade_date=trade_date,
        status="success" if status == "completed" else "partial_success",
        message=(
            "Taiwan broker-branch daily coverage completed."
            if status == "completed"
            else "Taiwan broker-branch daily coverage remains partial."
        ),
        detail=result,
        job_run_id=job_run_id,
        error_message=(
            f"{remaining_count} stock(s) remain without broker-branch rows."
            if remaining_count
            else None
        ),
    )
    return result
