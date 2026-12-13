"""Persistence and cached projection of the existing market coverage checkpoint."""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.db.models import MarketDatasetCoverageCheckpoint, utc_now
from app.db.postgres_coordination import eod_write_key, reserve_market_writes
from app.market_data.eod_coverage import (
    CHECKPOINT_VERSION, FULL_MARKET_SCOPE_KIND, TW_DATASET_ID, TW_SCOPE_KEY, US_DATASET_ID, US_SCOPE_KEY,
    CoverageComputation, _lifecycle_detail,
    evaluate_eod_lifecycle, normalize_coverage_market,
)


def _decode_detail(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {"raw_detail": value}
    return parsed if isinstance(parsed, dict) else {"detail": parsed}


def _encode_detail(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def persist_eod_coverage(
    db: Session,
    computation: CoverageComputation,
    *,
    detail_extra: dict[str, Any] | None = None,
) -> MarketDatasetCoverageCheckpoint:
    reserve_market_writes(db, [eod_write_key(computation.market, computation.expected_trade_date)])
    row = (
        db.query(MarketDatasetCoverageCheckpoint).populate_existing()
        .filter(MarketDatasetCoverageCheckpoint.dataset_id == computation.dataset_id)
        .filter(MarketDatasetCoverageCheckpoint.scope_key == computation.scope_key)
        .filter(
            MarketDatasetCoverageCheckpoint.expected_trade_date
            == computation.expected_trade_date
        )
        .filter(MarketDatasetCoverageCheckpoint.universe_hash == computation.universe_hash)
        .first()
    )
    if row is None:
        row = MarketDatasetCoverageCheckpoint(
            checkpoint_version=CHECKPOINT_VERSION,
            dataset_id=computation.dataset_id,
            market=computation.market,
            scope_kind=FULL_MARKET_SCOPE_KIND,
            scope_key=computation.scope_key,
            expected_trade_date=computation.expected_trade_date,
            universe_source=computation.universe_source,
            universe_hash=computation.universe_hash,
            status=computation.status,
        )
        db.add(row)

    detail = computation.detail()
    coverage_detail = dict(detail)
    if computation.market == "TW":
        detail["published_breadth"] = computation.published_breadth
    detail["dataset_lifecycle"] = _lifecycle_detail(
        evaluate_eod_lifecycle(computation)
    )
    previous_detail = _decode_detail(row.detail_json)
    # The US owner materializes its distribution in this same checkpoint. A
    # routine coverage reconcile must not erase it, nor carry it across a
    # changed universe/date or changed member qualification. Reads never repair.
    snapshot = previous_detail.get("us_sector_distribution")
    if (computation.market == "US" and isinstance(snapshot, dict)
            and snapshot.get("expected_trade_date") == computation.expected_trade_date.isoformat()
            and snapshot.get("coverage", {}).get("universe_hash") == computation.universe_hash
            and all(previous_detail.get(key) == value for key, value in coverage_detail.items())):
        detail["us_sector_distribution"] = snapshot
        for projection in ("us_eod_screening", "us_eod_volume_state"):
            if projection in previous_detail:
                detail[projection] = previous_detail[projection]
    for key in ("repair", "last_error", "last_provider_failure", "venue_route_states"):
        if key in previous_detail:
            if key == "venue_route_states" and computation.market == "TW" and (
                    (previous_detail.get("etf_coverage") or {}).get("universe_hash")
                    != (computation.etf_detail() or {}).get("universe_hash")):
                continue  # New collection membership must start a fresh bounded route round.
            detail[key] = previous_detail[key]
    if detail_extra:
        detail.update(detail_extra)

    row.latest_data_date = computation.latest_data_date
    row.universe_count = computation.universe_count
    row.current_count = computation.current_count
    row.partial_count = computation.partial_count
    row.stale_count = computation.stale_count
    row.missing_count = computation.missing_count
    row.status = computation.status
    if computation.market == "TW" and row.repair_status == "complete" and not computation.postcondition_met:
        row.repair_status = "pending"
    row.detail_json = _encode_detail(detail)
    row.checked_at = utc_now()
    row.updated_at = utc_now()
    db.commit()
    db.refresh(row)
    return row


def serialize_eod_checkpoint(row: MarketDatasetCoverageCheckpoint) -> dict[str, Any]:
    denominator = max(int(row.universe_count or 0), 1)
    return {
        "checkpoint_version": row.checkpoint_version,
        "id": row.id,
        "dataset_id": row.dataset_id,
        "market": row.market,
        "scope_kind": row.scope_kind,
        "scope_key": row.scope_key,
        "expected_trade_date": row.expected_trade_date,
        "latest_data_date": row.latest_data_date,
        "universe_source": row.universe_source,
        "universe_hash": row.universe_hash,
        "universe_count": row.universe_count,
        "current_count": row.current_count,
        "partial_count": row.partial_count,
        "stale_count": row.stale_count,
        "missing_count": row.missing_count,
        "coverage_ratio": row.current_count / denominator,
        "observed_ratio": (row.current_count + row.partial_count) / denominator,
        "status": row.status,
        "repair_status": row.repair_status,
        "repair_provider": row.repair_provider,
        "cursor_symbol": row.cursor_symbol,
        "attempted_count": row.attempted_count,
        "succeeded_count": row.succeeded_count,
        "failed_count": row.failed_count,
        "consecutive_error_count": row.consecutive_error_count,
        "last_job_id": row.last_job_id,
        "last_attempt_at": row.last_attempt_at,
        "last_success_at": row.last_success_at,
        "next_retry_at": row.next_retry_at,
        "detail": _decode_detail(row.detail_json),
        "checked_at": row.checked_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _result_coverage_counts(row: MarketDatasetCoverageCheckpoint) -> dict[str, int]:
    return {
        "universe_count": row.universe_count,
        "current_count": row.current_count,
        "partial_count": row.partial_count,
        "stale_count": row.stale_count,
        "missing_count": row.missing_count,
    }


def list_cached_eod_checkpoints(
    db: Session,
    *,
    market: str | None = None,
) -> list[dict[str, Any]]:
    normalized = normalize_coverage_market(market) if market else None
    # The same table contains per-instrument action proofs. Rank only the
    # registered market-wide checkpoints, before hydrating any detail JSON.
    row = MarketDatasetCoverageCheckpoint
    scopes = (("TW", TW_DATASET_ID, TW_SCOPE_KEY), ("US", US_DATASET_ID, US_SCOPE_KEY))
    ranked = db.query(row.id, func.row_number().over(partition_by=row.market,
        order_by=(row.expected_trade_date.desc(), row.checked_at.desc(), row.id.desc())).label("position")
    ).filter(row.scope_kind == FULL_MARKET_SCOPE_KIND,
        or_(*(and_(row.market == region, row.dataset_id == dataset, row.scope_key == scope)
              for region, dataset, scope in scopes if not normalized or region == normalized))).subquery()
    rows = db.query(row).join(ranked, ranked.c.id == row.id).filter(ranked.c.position == 1).order_by(row.market)
    return [serialize_eod_checkpoint(item) for item in rows]


def cached_eod_coverage_projection(
    db: Session,
    *,
    market: str | None = None,
) -> dict[str, Any]:
    checkpoints = list_cached_eod_checkpoints(db, market=market)
    return {
        "contract_version": CHECKPOINT_VERSION,
        "status": "ready" if checkpoints else "empty",
        "cache_only": True,
        "checkpoint_count": len(checkpoints),
        "checkpoints": checkpoints,
        "limitations": [
            "This GET projection never starts provider I/O or a repair job.",
            "When the computer is off, only reconstructable completed-session EOD data can be repaired after the backend starts again.",
        ],
    }


def _update_repair_state(
    db: Session,
    row: MarketDatasetCoverageCheckpoint,
    *,
    repair_status: str,
    repair_provider: str | None,
    job_id: int | None,
    cursor_symbol: str | None = None,
    attempted_delta: int = 0,
    succeeded_delta: int = 0,
    failed_delta: int = 0,
    consecutive_error_count: int | None = None,
    next_retry_at: datetime | None = None,
    detail_update: dict[str, Any] | None = None,
    mark_success: bool = False,
) -> None:
    if db.get_bind().dialect.name == "postgresql":
        reserve_market_writes(db, [eod_write_key(row.market, row.expected_trade_date)])
        db.refresh(row)
    now = utc_now()
    row.repair_status = repair_status
    row.repair_provider = repair_provider
    row.last_job_id = job_id
    if cursor_symbol is not None:
        row.cursor_symbol = cursor_symbol
    row.attempted_count += attempted_delta
    row.succeeded_count += succeeded_delta
    row.failed_count += failed_delta
    if consecutive_error_count is not None:
        row.consecutive_error_count = consecutive_error_count
    row.last_attempt_at = now
    if mark_success:
        row.last_success_at = now
    row.next_retry_at = next_retry_at
    detail = _decode_detail(row.detail_json)
    if detail_update:
        detail.update(detail_update)
    row.detail_json = _encode_detail(detail)
    row.updated_at = now
    db.commit()
