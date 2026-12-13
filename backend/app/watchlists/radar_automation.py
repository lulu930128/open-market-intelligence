from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.watchlists.radar_outcome_v2_service import RadarOutcomeWorkSlice

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.utils.backfill_checkpoint import BackfillContextChanged, BackfillProgress

from app.db.write_coordination import SqliteWriteBusyError, is_sqlite_locked_error, run_with_sqlite_write_retry
from sqlalchemy.exc import OperationalError
from app.db.models import (
    RadarOutcomePath,
    RadarUniverseObservation,
    WatchlistGroup,
    WatchlistRadarOutcome,
    WatchlistRadarSnapshotItem,
    WatchlistRadarSnapshotRun,
)
from app.market.tw_daily_freshness import latest_taiwan_daily_date
from app.market.trading_calendar import taiwan_presentation_session
from app.watchlists.radar_rule_contract import (
    RADAR_V1_FROZEN_AT,
    RADAR_V1_LIFECYCLE_STATUS,
    RADAR_V1_RULE_VERSION,
    RADAR_V1_WRITE_ENABLED,
    RADAR_V2_ACTIVE_RULE_CONFIG_HASH,
    RADAR_V2_ACTIVE_RULE_VERSION,
    RADAR_V2_ACTIVE_CONTRACT,
)
from app.watchlists import (
    radar_active_v2_service,
    radar_outcome_service,
    radar_service,
    radar_shadow_v2_service,
    service as watchlist_service,
)


ProgressCallback = Callable[[int | None, int | None, str | None], None]
logger = logging.getLogger(__name__)


def _split_csv(value: str | Sequence[str] | None) -> list[str]:
    if value is None:
        return []

    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]

    return [str(item).strip() for item in value if str(item).strip()]


def _parse_group_ids(value: str | Sequence[int | str] | None) -> list[int] | None:
    items = _split_csv(value) if isinstance(value, str) else value
    if not items:
        return None

    group_ids: list[int] = []
    for item in items:
        try:
            group_id = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid watchlist radar group id: {item!r}.") from exc
        if group_id <= 0:
            raise ValueError(f"Invalid watchlist radar group id: {item!r}.")
        group_ids.append(group_id)

    return list(dict.fromkeys(group_ids))


def _normalize_modes(value: str | Sequence[str] | None) -> list[str]:
    modes = [mode.lower() for mode in _split_csv(value)]
    return list(dict.fromkeys(modes or ["action"]))


def _active_group_ids(db: Session) -> list[int]:
    groups = watchlist_service.list_groups(db=db, is_active=True)
    return [
        int(group.id)
        for group in groups
        if isinstance(group, WatchlistGroup)
    ]


def _resolve_group_ids(
    db: Session,
    group_ids: str | Sequence[int | str] | None,
) -> list[int]:
    parsed_group_ids = _parse_group_ids(group_ids)
    if parsed_group_ids is not None:
        for group_id in parsed_group_ids:
            watchlist_service.get_group(db=db, group_id=group_id)
        return parsed_group_ids

    return _active_group_ids(db)


def get_watchlist_radar_v2_outcome_due_coverage(
    *,
    db: Session,
    group_ids: str | Sequence[int | str] | None = None,
    modes: str | Sequence[str] | None = "action",
    as_of_trade_date: date | None = None,
) -> dict[str, Any]:
    resolved_group_ids = _resolve_group_ids(db=db, group_ids=group_ids)
    resolved_modes = _normalize_modes(modes)
    latest_available_trade_date = as_of_trade_date
    if latest_available_trade_date is None:
        latest_available_trade_date = latest_taiwan_daily_date(db)
    query = (
        db.query(RadarOutcomePath)
        .join(
            RadarUniverseObservation,
            RadarUniverseObservation.evaluation_id
            == RadarOutcomePath.evaluation_id,
        )
        .filter(
            RadarUniverseObservation.group_id.in_(resolved_group_ids)
        )
        .filter(RadarUniverseObservation.mode.in_(resolved_modes))
        .filter(
            RadarUniverseObservation.rule_version
            == RADAR_V2_ACTIVE_RULE_VERSION
        )
        .filter(
            RadarUniverseObservation.rule_config_hash
            == RADAR_V2_ACTIVE_RULE_CONFIG_HASH
        )
        .filter(RadarOutcomePath.status == "pending")
        .filter(RadarOutcomePath.outcome_contract_version == RADAR_V2_ACTIVE_CONTRACT["outcome_contract_version"],
                RadarOutcomePath.outcome_config_hash == RADAR_V2_ACTIVE_CONTRACT["outcome_config_hash"])
    )
    if latest_available_trade_date is not None:
        query = query.filter(
            RadarOutcomePath.horizon_end_trade_date
            <= latest_available_trade_date
        )
    else:
        query = query.filter(False)
    due_count, oldest_due_trade_date = query.with_entities(
        func.count(func.distinct(RadarOutcomePath.id)),
        func.min(RadarOutcomePath.horizon_end_trade_date),
    ).one()
    initialization_query = radar_shadow_v2_service.radar_v2_initialization_query(
        db, rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
    ).filter(
        RadarUniverseObservation.group_id.in_(resolved_group_ids),
        RadarUniverseObservation.mode.in_(resolved_modes),
    )
    initialization_pending_count = initialization_query.count()
    return {
        "status": "pending" if due_count or initialization_pending_count else "complete",
        "group_ids": resolved_group_ids,
        "modes": resolved_modes,
        "latest_available_trade_date": latest_available_trade_date,
        "due_count": due_count,
        "initialization_pending_count": initialization_pending_count,
        "oldest_due_trade_date": oldest_due_trade_date,
    }


def reconcile_watchlist_radar_v2_outcomes(
    *,
    db: Session,
    group_ids: str | Sequence[int | str] | None = None,
    modes: str | Sequence[str] | None = "action",
    limit: int = 200,
    initialize_limit: int = 200,
    as_of_trade_date: date | None = None,
    progress_callback: ProgressCallback | None = None,
    work_slice: RadarOutcomeWorkSlice | None = None,
    checkpoint=None,
) -> dict[str, Any]:
    from app.watchlists.radar_outcome_v2_service import measure_outcome_phase

    timing = work_slice.record if work_slice is not None else None
    resolved_group_ids = _resolve_group_ids(db=db, group_ids=group_ids)
    resolved_modes = _normalize_modes(modes)
    scopes = [
        (group_id, mode)
        for group_id in resolved_group_ids
        for mode in resolved_modes
    ]
    if work_slice is not None:
        # Resume using the ledger's attempt order across groups as well as paths.
        # Missing-bar attempts move to the back; no new cursor/queue is required.
        with measure_outcome_phase(timing, "scope_query"):
            due_before = as_of_trade_date or latest_taiwan_daily_date(db)
            attempted = dict(((group_id, mode), attempted_at) for group_id, mode, attempted_at in (
                db.query(RadarUniverseObservation.group_id, RadarUniverseObservation.mode,
                         func.min(RadarOutcomePath.evaluated_at))
                .join(RadarOutcomePath, RadarOutcomePath.evaluation_id == RadarUniverseObservation.evaluation_id)
                .filter(RadarUniverseObservation.group_id.in_(resolved_group_ids),
                        RadarUniverseObservation.mode.in_(resolved_modes),
                        RadarUniverseObservation.rule_version == RADAR_V2_ACTIVE_RULE_VERSION,
                        RadarUniverseObservation.rule_config_hash == RADAR_V2_ACTIVE_RULE_CONFIG_HASH,
                        RadarOutcomePath.status == "pending",
                        RadarOutcomePath.outcome_contract_version == RADAR_V2_ACTIVE_CONTRACT["outcome_contract_version"],
                        RadarOutcomePath.outcome_config_hash == RADAR_V2_ACTIVE_CONTRACT["outcome_config_hash"],
                        RadarOutcomePath.horizon_end_trade_date <= due_before if due_before is not None else False)
                .group_by(RadarUniverseObservation.group_id, RadarUniverseObservation.mode).all()
            ))
            scopes.sort(key=lambda scope: (
                scope not in attempted, (attempted.get(scope) or datetime.min).replace(tzinfo=None), scope))
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    aggregate_keys = (
        "requested_count",
        "evaluated_count",
        "initialized_evaluation_count",
        "initialized_path_count",
        "due_count_before",
        "attempted_evaluation_count",
        "attempted_path_count",
        "finalized_count",
        "awaiting_daily_bar_count",
        "unevaluable_count",
        "remaining_due_count",
    )
    totals = {key: 0 for key in aggregate_keys}
    latest_available_trade_date: date | None = as_of_trade_date
    oldest_due_trade_date: date | None = None
    completed_scope_count = 0
    due_count_before_slice = None
    if work_slice is not None:
        with measure_outcome_phase(timing, "coverage_query"):
            initial_coverage = get_watchlist_radar_v2_outcome_due_coverage(
                db=db, group_ids=resolved_group_ids, modes=resolved_modes,
                as_of_trade_date=due_before,
            )
            due_count_before_slice = initial_coverage["due_count"]
            as_of_trade_date = due_before

    for index, (group_id, mode) in enumerate(scopes, start=1):
        if work_slice is not None and work_slice.exhausted():
            break
        if (work_slice is not None and not initial_coverage["initialization_pending_count"]
                and (group_id, mode) not in attempted):
            # This scope has neither a due horizon nor an initialization.
            # Recount the entire ledger below to include any concurrent work.
            completed_scope_count += 1
            continue
        if progress_callback is not None:
            progress_callback(
                index - 1,
                max(len(scopes), 1),
                f"Reconciling Radar v2 outcomes for group {group_id} ({mode}).",
            )
        result = radar_shadow_v2_service.evaluate_pending_radar_v2_outcomes(
            db=db,
            group_id=group_id,
            mode=mode,
            limit=limit,
            initialize_limit=initialize_limit,
            rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
            as_of_trade_date=as_of_trade_date,
            **({"work_slice": work_slice} if work_slice is not None else {}),
            **({"checkpoint": checkpoint} if checkpoint is not None else {}),
        )
        result_row = {
            "group_id": group_id,
            "mode": mode,
            **result,
        }
        results.append(result_row)
        latest_available_trade_date = (
            result.get("latest_available_trade_date")
            or latest_available_trade_date
        )
        result_oldest_due = result.get("oldest_due_trade_date")
        if result_oldest_due is not None and (
            oldest_due_trade_date is None
            or result_oldest_due < oldest_due_trade_date
        ):
            oldest_due_trade_date = result_oldest_due
        for key in aggregate_keys:
            totals[key] += int(result.get(key) or 0)
        errors.extend(
            {
                "group_id": group_id,
                "mode": mode,
                **error,
            }
            for error in result.get("errors") or []
        )
        if result.get("yielded"):
            break
        completed_scope_count += 1

    yielded = bool(work_slice is not None and work_slice.yield_reason)
    initialization_pending_count = 0
    if work_slice is not None:
        # Include scopes not visited in this slice, without claiming their work ran.
        with measure_outcome_phase(timing, "coverage_query"):
            coverage = get_watchlist_radar_v2_outcome_due_coverage(
                db=db, group_ids=resolved_group_ids, modes=resolved_modes,
                as_of_trade_date=as_of_trade_date,
            )
        totals["remaining_due_count"] = coverage["due_count"]
        totals["due_count_before"] = due_count_before_slice
        initialization_pending_count = coverage["initialization_pending_count"]
        oldest_due_trade_date = coverage["oldest_due_trade_date"]
        latest_available_trade_date = coverage["latest_available_trade_date"]

    if progress_callback is not None:
        progress_callback(
            completed_scope_count,
            max(len(scopes), 1),
            "Radar v2 outcome reconciliation yielded; durable work remains."
            if yielded else "Radar v2 outcome reconciliation completed.",
        )
    if errors and totals["evaluated_count"]:
        status = "partial_success"
    elif errors:
        status = "error"
    elif yielded or initialization_pending_count or totals["remaining_due_count"]:
        status = "partial_success"
    elif totals["evaluated_count"]:
        status = "success"
    else:
        status = "skipped"
    diagnostics = work_slice.evidence() if work_slice is not None else None
    if diagnostics is not None:
        logger.info("RADAR_OUTCOME_SLICE evidence=%s", diagnostics)
    return {
        "status": status,
        "message": (
            "Radar v2 outcome reconciliation yielded; durable work remains."
            if yielded or initialization_pending_count else
            "Radar v2 outcome reconciliation still has mature pending paths."
            if totals["remaining_due_count"]
            else "Radar v2 outcome reconciliation completed."
        ),
        "group_ids": resolved_group_ids,
        "modes": resolved_modes,
        "latest_available_trade_date": latest_available_trade_date,
        "due_before": latest_available_trade_date,
        "oldest_due_trade_date": oldest_due_trade_date,
        **({"yielded": yielded, "slice": diagnostics,
            "initialization_pending_count": initialization_pending_count,
            "completed_scope_count": completed_scope_count} if work_slice is not None else {}),
        **totals,
        "error_count": len(errors),
        "results": results,
        "errors": errors,
    }


def get_watchlist_radar_daily_coverage(
    *,
    db: Session,
    snapshot_date: date,
    group_ids: str | Sequence[int | str] | None = None,
    modes: str | Sequence[str] | None = "action",
    include_children: bool = True,
    enabled_only: bool = True,
    evaluate_lookback_days: int = 10,
    radar_rule_version: str = RADAR_V2_ACTIVE_RULE_VERSION,
) -> dict[str, Any]:
    resolved_group_ids = _resolve_group_ids(db=db, group_ids=group_ids)
    resolved_modes = _normalize_modes(modes)
    expected_scopes = [
        (group_id, mode)
        for group_id in resolved_group_ids
        for mode in resolved_modes
    ]

    covered_scopes: set[tuple[int, str]] = set()
    if expected_scopes:
        rows = (
            db.query(
                WatchlistRadarSnapshotRun.group_id,
                WatchlistRadarSnapshotRun.mode,
            )
            .filter(WatchlistRadarSnapshotRun.group_id.in_(resolved_group_ids))
            .filter(WatchlistRadarSnapshotRun.mode.in_(resolved_modes))
            .filter(WatchlistRadarSnapshotRun.snapshot_date == snapshot_date)
            .filter(WatchlistRadarSnapshotRun.include_children.is_(include_children))
            .filter(WatchlistRadarSnapshotRun.enabled_only.is_(enabled_only))
            .filter(WatchlistRadarSnapshotRun.radar_rule_version == radar_rule_version)
            .all()
        )
        covered_scopes = {(int(group_id), str(mode)) for group_id, mode in rows}

    missing_scopes = [
        {"group_id": group_id, "mode": mode}
        for group_id, mode in expected_scopes
        if (group_id, mode) not in covered_scopes
    ]
    expected_count = len(expected_scopes)
    covered_count = expected_count - len(missing_scopes)
    pending_evaluations: list[dict[str, Any]] = []
    if radar_rule_version == RADAR_V2_ACTIVE_RULE_VERSION:
        earliest_date = snapshot_date - timedelta(
            days=max(1, min(evaluate_lookback_days, 365))
        )
        pending_rows = (
            db.query(
                RadarUniverseObservation.group_id,
                RadarUniverseObservation.mode,
                RadarOutcomePath.evaluation_id,
                RadarOutcomePath.horizon_trading_days,
                RadarOutcomePath.horizon_end_trade_date,
            )
            .join(
                RadarOutcomePath,
                RadarOutcomePath.evaluation_id
                == RadarUniverseObservation.evaluation_id,
            )
            .filter(
                RadarUniverseObservation.group_id.in_(
                    resolved_group_ids
                )
            )
            .filter(
                RadarUniverseObservation.mode.in_(resolved_modes)
            )
            .filter(
                RadarUniverseObservation.rule_version
                == RADAR_V2_ACTIVE_RULE_VERSION
            )
            .filter(
                RadarUniverseObservation.rule_config_hash
                == RADAR_V2_ACTIVE_RULE_CONFIG_HASH
            )
            .filter(
                RadarUniverseObservation.snapshot_date
                >= earliest_date
            )
            .filter(RadarOutcomePath.status == "pending")
            .filter(RadarOutcomePath.outcome_contract_version == RADAR_V2_ACTIVE_CONTRACT["outcome_contract_version"],
                    RadarOutcomePath.outcome_config_hash == RADAR_V2_ACTIVE_CONTRACT["outcome_config_hash"])
            .filter(
                RadarOutcomePath.horizon_end_trade_date
                <= snapshot_date
            )
            .distinct()
            .all()
            if expected_scopes
            else []
        )
        pending_evaluations = [
            {
                "group_id": int(group_id),
                "mode": str(mode),
                "evaluation_id": int(evaluation_id),
                "horizon_trading_days": int(horizon),
                "horizon_end_trade_date": (
                    horizon_end.isoformat() if horizon_end else None
                ),
            }
            for (
                group_id,
                mode,
                evaluation_id,
                horizon,
                horizon_end,
            ) in pending_rows
        ]
    else:
        for group_id, mode in expected_scopes:
            runs = _recent_runs_to_evaluate(
                db=db,
                group_id=group_id,
                mode=mode,
                before_date=snapshot_date,
                lookback_days=evaluate_lookback_days,
                radar_rule_version=radar_rule_version,
            )
            pending_evaluations.extend(
                {
                    "group_id": group_id,
                    "mode": mode,
                    "snapshot_run_id": run.id,
                    "snapshot_date": run.snapshot_date.isoformat(),
                }
                for run in runs
                if _run_needs_evaluation(db, run.id)
            )

    if expected_count == 0:
        status = "no_groups"
    elif missing_scopes:
        status = "partial" if covered_count else "missing"
    else:
        status = "complete"

    return {
        "status": status,
        "complete": not missing_scopes,
        "reconciliation_complete": not missing_scopes and not pending_evaluations,
        "snapshot_date": snapshot_date.isoformat(),
        "expected_count": expected_count,
        "covered_count": covered_count,
        "missing_count": len(missing_scopes),
        "missing_scopes": missing_scopes,
        "pending_evaluation_count": len(pending_evaluations),
        "pending_evaluations": pending_evaluations,
        "group_ids": resolved_group_ids,
        "modes": resolved_modes,
    }


def _recent_runs_to_evaluate(
    *,
    db: Session,
    group_id: int,
    mode: str,
    before_date: date,
    lookback_days: int,
    radar_rule_version: str,
) -> list[WatchlistRadarSnapshotRun]:
    earliest_date = before_date - timedelta(days=max(1, min(lookback_days, 365)))
    return (
        db.query(WatchlistRadarSnapshotRun)
        .filter(WatchlistRadarSnapshotRun.group_id == group_id)
        .filter(WatchlistRadarSnapshotRun.mode == mode)
        .filter(WatchlistRadarSnapshotRun.radar_rule_version == radar_rule_version)
        .filter(WatchlistRadarSnapshotRun.snapshot_date < before_date)
        .filter(WatchlistRadarSnapshotRun.snapshot_date >= earliest_date)
        .order_by(
            WatchlistRadarSnapshotRun.snapshot_date.desc(),
            WatchlistRadarSnapshotRun.id.desc(),
        )
        .all()
    )


def _run_needs_evaluation(db: Session, snapshot_run_id: int) -> bool:
    item_count = (
        db.query(WatchlistRadarSnapshotItem)
        .filter(WatchlistRadarSnapshotItem.snapshot_run_id == snapshot_run_id)
        .count()
    )
    if item_count == 0:
        return False

    outcome_count = (
        db.query(WatchlistRadarOutcome)
        .filter(WatchlistRadarOutcome.snapshot_run_id == snapshot_run_id)
        .count()
    )
    if outcome_count < item_count:
        return True

    pending_count = (
        db.query(WatchlistRadarOutcome)
        .filter(WatchlistRadarOutcome.snapshot_run_id == snapshot_run_id)
        .filter(WatchlistRadarOutcome.status == "pending")
        .count()
    )
    return pending_count > 0


def _evaluate_recent_runs(
    *,
    db: Session,
    group_id: int,
    mode: str,
    before_date: date,
    lookback_days: int,
    radar_rule_version: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    summaries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    runs = _recent_runs_to_evaluate(
        db=db,
        group_id=group_id,
        mode=mode,
        before_date=before_date,
        lookback_days=lookback_days,
        radar_rule_version=radar_rule_version,
    )

    for run in runs:
        if not _run_needs_evaluation(db, run.id):
            continue

        try:
            summary = radar_outcome_service.evaluate_watchlist_radar_outcome(
                db=db,
                group_id=group_id,
                mode=mode,
                snapshot_run_id=run.id,
                radar_rule_version=radar_rule_version,
            )
        except Exception as exc:
            db.rollback()
            errors.append(
                {
                    "group_id": group_id,
                    "mode": mode,
                    "snapshot_run_id": run.id,
                    "snapshot_date": run.snapshot_date.isoformat(),
                    "status": "error",
                    "error_message": str(exc),
                }
            )
            continue

        snapshot = summary.get("snapshot") or {}
        summaries.append(
            {
                "snapshot_run_id": snapshot.get("id") or run.id,
                "snapshot_date": str(snapshot.get("snapshot_date") or run.snapshot_date),
                "status": summary.get("status"),
                "total_count": summary.get("total_count", 0),
                "hit_count": summary.get("hit_count", 0),
                "miss_count": summary.get("miss_count", 0),
                "pending_count": summary.get("pending_count", 0),
            }
        )

    return summaries, errors


def run_watchlist_radar_automation(
    *,
    db: Session,
    group_ids: str | Sequence[int | str] | None = None,
    modes: str | Sequence[str] | None = "action",
    include_children: bool = True,
    enabled_only: bool = True,
    max_results: int = 30,
    calculation_limit: int = 100,
    ma_windows: str | None = None,
    volume_ma_windows: str | None = None,
    volume_ratio_threshold: float | None = None,
    use_intraday: bool = False,
    intraday_limit: int = 30,
    evaluate_before_date: date | None = None,
    evaluate_lookback_days: int = 10,
    save_snapshots: bool = True,
    scheduled: bool = False,
    radar_rule_version: str = radar_outcome_service.RADAR_RULE_VERSION,
    progress_callback: ProgressCallback | None = None,
    checkpoint=None, resume_state: dict | None = None,
) -> dict[str, Any]:
    resolved_group_ids = _resolve_group_ids(db=db, group_ids=group_ids)
    resolved_modes = _normalize_modes(modes)
    before_date = evaluate_before_date or date.today()
    total_scopes = len(resolved_group_ids) * len(resolved_modes)
    total_steps = total_scopes

    if total_scopes == 0:
        if resume_state is not None:
            raise BackfillContextChanged("JOB_PERIOD_CONTEXT_CHANGED")
        return {
            "status": "skipped",
            "message": "No active watchlist groups found for radar automation.",
            "requested_count": 0,
            "success_count": 0,
            "saved_count": 0,
            "existing_count": 0,
            "evaluated_count": 0,
            "active_persisted_count": 0,
            "active_outcome_evaluated_count": 0,
            "shadow_persisted_count": 0,
            "shadow_outcome_evaluated_count": 0,
            "skipped_count": 0,
            "invalid_count": 0,
            "error_count": 0,
            "group_ids": [],
            "modes": resolved_modes,
            "evaluate_before_date": before_date.isoformat(),
            "coverage": {
                "status": "no_groups",
                "complete": True,
                "reconciliation_complete": True,
                "snapshot_date": before_date.isoformat(),
                "expected_count": 0,
                "covered_count": 0,
                "missing_count": 0,
                "missing_scopes": [],
                "pending_evaluation_count": 0,
                "pending_evaluations": [],
                "group_ids": [],
                "modes": resolved_modes,
            },
            "legacy_v1_coverage": {
                "status": RADAR_V1_LIFECYCLE_STATUS,
                "complete": True,
                "reconciliation_complete": True,
                "rule_version": RADAR_V1_RULE_VERSION,
                "frozen_at": RADAR_V1_FROZEN_AT,
                "write_enabled": RADAR_V1_WRITE_ENABLED,
            },
            "results": [],
            "errors": [],
        }

    state = BackfillProgress(
        owner="radar_snapshot_scope",
        identity=[before_date.isoformat(), RADAR_V2_ACTIVE_RULE_VERSION, RADAR_V2_ACTIVE_RULE_CONFIG_HASH],
        items=[f"{group_id}|{mode}" for group_id in resolved_group_ids for mode in resolved_modes],
        counters=('radar_saved_count', 'radar_existing_count', 'radar_evaluated_count', 'radar_skipped_count', 'radar_invalid_count', 'radar_active_persisted_count', 'radar_active_outcome_evaluated_count', 'radar_shadow_persisted_count', 'radar_shadow_outcome_evaluated_count'),
        checkpoint=checkpoint, resume_state=resume_state,
    )
    results = state.results
    errors = []
    for row in results:
        if row.get("status") == "error":
            errors.append(row)
        else:
            errors.extend({"group_id": row["group_id"], "mode": row["mode"],
                           "status": "error", "phase": "radar_v2_active_outcome", **error}
                          for error in row.get("radar_v2_active", {}).get("outcomes", {}).get("errors", []))
    processed = 0

    def scope_finished():
        if checkpoint is not None:
            # persist_radar_v2 and evaluate_radar_outcome_v2 committed their
            # own writes; only their trailing coverage/result reads remain.
            if db.new or db.dirty or db.deleted:
                raise RuntimeError("JOB_CHECKPOINT_UNEXPECTED_WRITES")
            db.rollback()
        state.advance()

    intraday_overlay_cache: dict[str, dict | None] | None = (
        {} if use_intraday else None
    )

    for group_id in resolved_group_ids:
        for mode in resolved_modes:
            processed += 1
            if processed <= state.completed:
                continue
            if progress_callback is not None:
                progress_callback(
                    processed - 1,
                    total_steps,
                    f"Saving watchlist radar group {group_id} mode {mode}.",
                )

            row: dict[str, Any] = {
                "group_id": group_id,
                "mode": mode,
                "status": "success",
                "evaluated_snapshots": [],
            }

            if not save_snapshots:
                row["snapshot_status"] = "skipped"
                row["message"] = "Snapshot save skipped by scheduler calendar gate."
                state.totals["radar_skipped_count"] += 1
                results.append(row)
                scope_finished()
                continue

            try:
                if scheduled:
                    # A recovery job can revisit an already committed scope.
                    # Preserve its actual decision and membership as observed.
                    saved = db.query(WatchlistRadarSnapshotRun.id).filter_by(
                        group_id=group_id, mode=mode, include_children=include_children,
                        enabled_only=enabled_only, snapshot_date=before_date,
                        radar_rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                    ).scalar()
                    if saved is not None:
                        state.totals["radar_existing_count"] += 1
                        results.append({**row, "snapshot_id": saved, "snapshot_status": "existing",
                                        "snapshot_date": before_date.isoformat()})
                        scope_finished()
                        continue
                    if taiwan_presentation_session()["trade_date"] != before_date:
                        raise ValueError("RADAR_OBSERVATION_WINDOW_CLOSED")
                radar, v2_universe = (
                    radar_service.get_watchlist_group_radar_bundle(
                        db=db,
                        group_id=group_id,
                        include_children=include_children,
                        enabled_only=enabled_only,
                        mode=mode,
                        max_results=max_results,
                        ma_windows=ma_windows,
                        volume_ma_windows=volume_ma_windows,
                        calculation_limit=calculation_limit,
                        volume_ratio_threshold=volume_ratio_threshold,
                        use_intraday=use_intraday,
                        intraday_limit=intraday_limit,
                        intraday_overlay_cache=intraday_overlay_cache,
                    )
                )
                observed_snapshot_date = (
                    radar_outcome_service.watchlist_radar_snapshot_date(radar)
                )
                if observed_snapshot_date != before_date:
                    error_message = (
                        "Radar snapshot date does not match the expected trading date: "
                        f"expected={before_date.isoformat()} "
                        f"observed={observed_snapshot_date.isoformat()}."
                    )
                    error = {
                        "group_id": group_id,
                        "mode": mode,
                        "status": "error",
                        "snapshot_status": "stale",
                        "expected_snapshot_date": before_date.isoformat(),
                        "observed_snapshot_date": observed_snapshot_date.isoformat(),
                        "error_message": error_message,
                    }
                    errors.append(error)
                    results.append({**row, **error})
                    state.totals["radar_invalid_count"] += 1
                    scope_finished()
                    continue

                active_radar = radar_active_v2_service.build_radar_v2_active_projection_from_db(
                    db=db, radar=radar, universe_items=v2_universe,
                    materialize_cross_market_snapshots=True,
                )
                active_radar["enabled_only"] = enabled_only
                def persist_active_scope():
                    if scheduled and taiwan_presentation_session()["trade_date"] != before_date:
                        raise ValueError("RADAR_OBSERVATION_WINDOW_CLOSED")
                    return radar_active_v2_service.persist_radar_v2_active(
                        db=db, radar=active_radar, group_id=group_id, mode=mode,
                    )

                active_result = run_with_sqlite_write_retry(
                    db, persist_active_scope, reset_session_before_attempt=True, reserve_writer=True)
                active_outcomes = radar_shadow_v2_service.evaluate_pending_radar_v2_outcomes(
                    db=db, evaluation_ids=active_result["evaluation_ids"], initialize_only=True,
                    initialize_limit=len(active_result["evaluation_ids"]),
                    group_id=group_id, mode=mode, rule_version=str(active_result["rule_version"]),
                    propagate_contention=True,
                )
                state.totals["radar_active_persisted_count"] += int(
                    active_result["evaluation_created_count"]
                )
                state.totals["radar_active_outcome_evaluated_count"] += int(
                    active_outcomes["evaluated_count"]
                )
                row["radar_v2_active"] = {
                    **active_result,
                    "outcomes": active_outcomes,
                }
                if active_outcomes["error_count"]:
                    errors.extend(
                        {
                            "group_id": group_id,
                            "mode": mode,
                            "status": "error",
                            "phase": "radar_v2_active_outcome",
                            **error,
                        }
                        for error in active_outcomes["errors"]
                    )
            except Exception as exc:
                db.rollback()
                if isinstance(exc, SqliteWriteBusyError) or (
                    isinstance(exc, OperationalError) and is_sqlite_locked_error(exc)
                ):
                    logger.warning("Radar contention date=%s group=%s mode=%s cursor=%s",
                                   before_date, group_id, mode, state.completed, exc_info=True)
                    state.checkpoint(retry_current_scope=True)
                    raise
                error = {
                    "group_id": group_id,
                    "mode": mode,
                    "status": "error",
                    "error_message": str(exc),
                }
                errors.append(error)
                results.append({**row, **error})
                scope_finished()
                continue
            state.totals["radar_saved_count"] += 1
            state.totals["radar_evaluated_count"] += int(active_outcomes["evaluated_count"])
            row.update(
                {
                    "snapshot_status": "persisted",
                    "snapshot_id": active_result.get("snapshot_run_id"),
                    "snapshot_date": str(active_result.get("snapshot_date")),
                    "radar_count": active_radar.get("radar_count", 0),
                    "stale_stock_count": active_radar.get("stale_stock_count", 0),
                    "is_current": active_radar.get("is_current", True),
                }
            )
            row["radar_v1"] = {
                "status": RADAR_V1_LIFECYCLE_STATUS,
                "rule_version": RADAR_V1_RULE_VERSION,
                "frozen_at": RADAR_V1_FROZEN_AT,
                "write_enabled": RADAR_V1_WRITE_ENABLED,
            }
            row["radar_v2_shadow"] = {
                "status": "retired_from_scheduler",
                "active_version": RADAR_V2_ACTIVE_RULE_VERSION,
            }
            results.append(row)
            scope_finished()

    if progress_callback is not None:
        progress_callback(total_steps, total_steps, "Watchlist radar automation completed.")

    coverage = get_watchlist_radar_daily_coverage(
        db=db,
        snapshot_date=before_date,
        group_ids=resolved_group_ids,
        modes=resolved_modes,
        include_children=include_children,
        enabled_only=enabled_only,
        evaluate_lookback_days=evaluate_lookback_days,
        radar_rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
    )
    legacy_coverage = {
        "status": RADAR_V1_LIFECYCLE_STATUS,
        "complete": True,
        "reconciliation_complete": True,
        "rule_version": RADAR_V1_RULE_VERSION,
        "frozen_at": RADAR_V1_FROZEN_AT,
        "write_enabled": RADAR_V1_WRITE_ENABLED,
    }
    error_count = len(errors)
    status = "success"
    if error_count and (state.totals["radar_saved_count"] or state.totals["radar_existing_count"] or state.totals["radar_evaluated_count"]):
        status = "partial_success"
    elif error_count:
        status = "error"
    elif save_snapshots and not coverage["complete"]:
        status = "error"
    elif save_snapshots and not coverage["reconciliation_complete"]:
        status = "partial_success"
    elif not save_snapshots and state.totals["radar_evaluated_count"] == 0:
        status = "skipped"

    return {
        "status": status,
        "requested_count": total_scopes,
        "success_count": sum(1 for row in results if row.get("status") == "success"),
        "saved_count": state.totals["radar_saved_count"],
        "existing_count": state.totals["radar_existing_count"],
        "evaluated_count": state.totals["radar_evaluated_count"],
        "active_persisted_count": state.totals["radar_active_persisted_count"],
        "active_outcome_evaluated_count": state.totals["radar_active_outcome_evaluated_count"],
        "shadow_persisted_count": state.totals["radar_shadow_persisted_count"],
        "shadow_outcome_evaluated_count": state.totals["radar_shadow_outcome_evaluated_count"],
        "skipped_count": state.totals["radar_skipped_count"],
        "invalid_count": state.totals["radar_invalid_count"],
        "error_count": error_count,
        "group_ids": resolved_group_ids,
        "modes": resolved_modes,
        "evaluate_before_date": before_date.isoformat(),
        "coverage": coverage,
        "legacy_v1_coverage": legacy_coverage,
        "results": results,
        "errors": errors,
    }
