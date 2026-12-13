from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, load_only

from app.db.models import ProviderEvent, SourceHealthSnapshot, utc_now
from app.observability.status_taxonomy import build_status_dimensions


ERROR_STATUSES = {"error", "failed", "timeout", "rate_limited", "blocked", "partial_success"}
SOURCE_HEALTH_PROBLEM_STATUSES = frozenset(
    {*ERROR_STATUSES, "missing", "empty", "stale", "delayed", "disabled", "partial"}
)
DEGRADED_SOURCE_HEALTH_STATUSES = {
    "blocked",
    "empty",
    "error",
    "failed",
    "rate_limited",
    "stale",
    "timeout",
}
DEFAULT_RECENT_WINDOW_HOURS = 24
DEFAULT_SOURCE_HEALTH_SNAPSHOT_STALE_SECONDS = 24 * 60 * 60
PROVIDER_EVENT_READ_COLUMNS = (
    ProviderEvent.id,
    ProviderEvent.market,
    ProviderEvent.provider,
    ProviderEvent.resource,
    ProviderEvent.target,
    ProviderEvent.status,
    ProviderEvent.severity,
    ProviderEvent.event_type,
    ProviderEvent.event_time,
    ProviderEvent.observed_at,
    ProviderEvent.http_status_code,
    ProviderEvent.rate_limited,
    ProviderEvent.retry_after_seconds,
    ProviderEvent.duration_ms,
    ProviderEvent.source_url,
    ProviderEvent.message,
    ProviderEvent.error_message,
    ProviderEvent.detail_json,
    ProviderEvent.job_run_id,
    ProviderEvent.fetch_log_id,
    ProviderEvent.raw_result_id,
    ProviderEvent.created_at,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _normalized_key(value: Any, *, default: str = "all") -> str:
    text = str(value or "").strip()
    return text or default


def _normalized_market(value: Any) -> str:
    return _normalized_key(value, default="unknown").lower()


def _normalized_provider(value: Any) -> str:
    return _normalized_key(value, default="all").lower()


def _provider_candidates(value: Any) -> tuple[str, ...]:
    normalized = _normalized_provider(value)
    if normalized == "all":
        return ("all",)
    candidates = tuple(
        dict.fromkeys(
            part.strip()
            for part in re.split(r"[+,]", normalized)
            if part.strip()
        )
    )
    return candidates or (normalized,)


def _normalized_status(value: Any) -> str:
    return _normalized_key(value, default="unknown").lower()


def _severity_for(status: str, severity: str | None = None) -> str:
    if severity:
        return severity.strip().lower()
    if status in ERROR_STATUSES:
        return "error"
    if status in {"warning", "stale", "empty"}:
        return "warning"
    return "info"


def _json_dumps(value: dict[str, Any] | None) -> str | None:
    if not value:
        return None
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _json_dict(value: str | None) -> dict[str, Any]:
    try:
        payload = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _event_message(event: ProviderEvent | None) -> str | None:
    if event is None:
        return None
    return event.error_message or event.message


def provider_event_to_dict(event: ProviderEvent) -> dict[str, Any]:
    detail = None
    if event.detail_json:
        try:
            parsed = json.loads(event.detail_json)
            detail = parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            detail = None
    return {
        "id": event.id,
        "market": event.market,
        "provider": event.provider,
        "resource": event.resource,
        "target": event.target,
        "status": event.status,
        "severity": event.severity,
        "event_type": event.event_type,
        "event_time": (
            _utc_datetime(event.event_time).isoformat()
            if event.event_time
            else None
        ),
        "observed_at": (
            _utc_datetime(event.observed_at).isoformat()
            if event.observed_at
            else None
        ),
        "http_status_code": event.http_status_code,
        "rate_limited": event.rate_limited,
        "retry_after_seconds": event.retry_after_seconds,
        "duration_ms": event.duration_ms,
        "source_url": event.source_url,
        "message": event.message,
        "error_message": event.error_message,
        "detail": detail,
        "job_run_id": event.job_run_id,
        "fetch_log_id": event.fetch_log_id,
        "raw_result_id": event.raw_result_id,
        "created_at": (
            _utc_datetime(event.created_at).isoformat()
            if event.created_at
            else None
        ),
    }


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def source_health_provider_generation_map(
    db: Session,
    *,
    market: str | None = None,
    resource: str | None = None,
    target: str | None = None,
) -> dict[tuple[str, str, str], datetime]:
    """Return the newest provider generation for each logical health scope."""

    query = db.query(
        SourceHealthSnapshot.market,
        SourceHealthSnapshot.resource,
        SourceHealthSnapshot.target,
        func.max(SourceHealthSnapshot.checked_at),
    )
    if market:
        query = query.filter(
            SourceHealthSnapshot.market == _normalized_market(market)
        )
    if resource:
        query = query.filter(SourceHealthSnapshot.resource == resource)
    if target:
        query = query.filter(
            SourceHealthSnapshot.target == _normalized_key(target)
        )
    rows = query.group_by(
        SourceHealthSnapshot.market,
        SourceHealthSnapshot.resource,
        SourceHealthSnapshot.target,
    ).all()
    return {
        (
            str(row_market or "").lower(),
            str(row_resource or ""),
            str(row_target or "all"),
        ): _utc_datetime(checked_at)
        for row_market, row_resource, row_target, checked_at in rows
        if isinstance(checked_at, datetime)
    }


def source_health_scope_generation_map(
    db: Session,
    *,
    market: str | None = None,
    resource: str | None = None,
) -> dict[tuple[str, str], datetime]:
    """Return the newest target-scope generation for each health resource."""

    query = db.query(
        SourceHealthSnapshot.market,
        SourceHealthSnapshot.resource,
        func.max(SourceHealthSnapshot.checked_at),
    ).filter(
        or_(
            SourceHealthSnapshot.target.like("universe:%"),
            SourceHealthSnapshot.target.like("bounded_%"),
        )
    )
    if market:
        query = query.filter(
            SourceHealthSnapshot.market == _normalized_market(market)
        )
    if resource:
        query = query.filter(SourceHealthSnapshot.resource == resource)
    rows = query.group_by(
        SourceHealthSnapshot.market,
        SourceHealthSnapshot.resource,
    ).all()
    return {
        (
            str(row_market or "").lower(),
            str(row_resource or ""),
        ): _utc_datetime(checked_at)
        for row_market, row_resource, checked_at in rows
        if isinstance(checked_at, datetime)
    }


def source_health_snapshot_lifecycle(
    snapshot: SourceHealthSnapshot,
    *,
    now: datetime,
    current_provider_checked_at: datetime | None,
    current_scope_checked_at: datetime | None = None,
    historical_target_after_seconds: int = (
        DEFAULT_SOURCE_HEALTH_SNAPSHOT_STALE_SECONDS
    ),
) -> dict[str, Any]:
    checked_at = _utc_datetime(snapshot.checked_at)
    current = _utc_datetime(now)
    generation_at = (
        _utc_datetime(current_provider_checked_at)
        if isinstance(current_provider_checked_at, datetime)
        else checked_at
    )
    age_seconds = max(int((current - checked_at).total_seconds()), 0)
    target = str(snapshot.target or "all")
    current_provider_generation = checked_at >= generation_at
    scope_generation_at = (
        _utc_datetime(current_scope_checked_at)
        if isinstance(current_scope_checked_at, datetime)
        else checked_at
    )
    current_scope_generation = checked_at >= scope_generation_at
    if not current_provider_generation:
        lifecycle = "historical_provider_generation"
        lifecycle_reason = "newer_provider_generation_exists_for_logical_scope"
    elif target == "all" and not current_scope_generation:
        lifecycle = "historical_scope_generation"
        lifecycle_reason = "newer_target_scope_exists_for_resource"
    elif (
        target != "all"
        and age_seconds > max(historical_target_after_seconds, 0)
    ):
        lifecycle = "historical_expired_target"
        lifecycle_reason = "target_specific_scope_expired"
    elif target == "all":
        lifecycle = "active_canonical_scope"
        lifecycle_reason = "canonical_all_target_remains_operational"
    else:
        lifecycle = "active_target_specific"
        lifecycle_reason = "target_specific_scope_within_active_generation"
    lifecycle_scope = (
        "operational"
        if lifecycle.startswith("active_")
        else "historical"
    )
    return {
        "snapshot_lifecycle": lifecycle,
        "lifecycle_scope": lifecycle_scope,
        "lifecycle_reason": lifecycle_reason,
        "is_operational": lifecycle_scope == "operational",
        "is_historical": lifecycle_scope == "historical",
        "provider_generation": (
            "current"
            if current_provider_generation
            else "historical"
        ),
        "provider_generation_checked_at": generation_at.isoformat(),
        "scope_generation": (
            "current" if current_scope_generation else "historical"
        ),
        "scope_generation_checked_at": scope_generation_at.isoformat(),
        "canonical_scope": target == "all",
        "operational_freshness_status": (
            "current"
            if lifecycle_scope == "operational"
            and age_seconds <= 60 * 60
            else "stale"
            if lifecycle_scope == "operational"
            else "historical"
        ),
    }


def source_health_snapshot_to_dict(
    snapshot: SourceHealthSnapshot,
    *,
    now: datetime | None = None,
    stale_after_seconds: int = DEFAULT_SOURCE_HEALTH_SNAPSHOT_STALE_SECONDS,
    current_provider_checked_at: datetime | None = None,
    current_scope_checked_at: datetime | None = None,
) -> dict[str, Any]:
    current = _utc_datetime(now or _now())
    checked_at = _utc_datetime(snapshot.checked_at)
    snapshot_age_seconds = max(int((current - checked_at).total_seconds()), 0)
    lifecycle = source_health_snapshot_lifecycle(
        snapshot,
        now=current,
        current_provider_checked_at=current_provider_checked_at,
        current_scope_checked_at=current_scope_checked_at,
    )
    stored = _json_dict(snapshot.snapshot_json)
    output = {
        "id": snapshot.id,
        "market": snapshot.market,
        "resource": snapshot.resource,
        "target": snapshot.target,
        "provider": snapshot.provider,
        "status": snapshot.status,
        "ok": snapshot.ok,
        "row_count": snapshot.row_count,
        "required": snapshot.required,
        "data_quality": snapshot.data_quality,
        "latest_data_date": snapshot.latest_data_date.isoformat() if snapshot.latest_data_date else None,
        "latest_data_key": snapshot.latest_data_key,
        "latest_observed_at": snapshot.latest_observed_at.isoformat() if snapshot.latest_observed_at else None,
        "expected_data_date": snapshot.expected_data_date.isoformat() if snapshot.expected_data_date else None,
        "freshness_lag_days": snapshot.freshness_lag_days,
        "release_status": snapshot.release_status,
        "reason": snapshot.reason,
        "latest_event_id": snapshot.latest_event_id,
        "latest_event_at": snapshot.latest_event_at.isoformat() if snapshot.latest_event_at else None,
        "latest_event_status": snapshot.latest_event_status,
        "latest_event_severity": snapshot.latest_event_severity,
        "latest_event_message": snapshot.latest_event_message,
        "health_dimensions": (
            stored.get("health_dimensions")
            if isinstance(stored.get("health_dimensions"), dict)
            else {}
        ),
        "latest_event_scope": "historical_provider_event",
        "historical_latest_event_at": (
            snapshot.latest_event_at.isoformat()
            if snapshot.latest_event_at
            else None
        ),
        "historical_latest_event_status": snapshot.latest_event_status,
        "historical_latest_event_severity": snapshot.latest_event_severity,
        "historical_latest_event_message": snapshot.latest_event_message,
        "recent_event_count": snapshot.recent_event_count,
        "recent_error_count": snapshot.recent_error_count,
        "consecutive_error_count": snapshot.consecutive_error_count,
        "checked_at": snapshot.checked_at.isoformat() if snapshot.checked_at else None,
        "snapshot_age_seconds": snapshot_age_seconds,
        "snapshot_is_stale": snapshot_age_seconds > max(stale_after_seconds, 0),
        **lifecycle,
        "created_at": snapshot.created_at.isoformat() if snapshot.created_at else None,
        "updated_at": snapshot.updated_at.isoformat() if snapshot.updated_at else None,
    }
    output["status_dimensions"] = build_status_dimensions(output)
    return output


def record_provider_event(
    db: Session,
    *,
    market: str,
    provider: str,
    resource: str,
    target: str = "all",
    status: str,
    severity: str | None = None,
    event_type: str = "fetch",
    event_time: datetime | None = None,
    observed_at: datetime | None = None,
    http_status_code: int | None = None,
    rate_limited: bool = False,
    retry_after_seconds: int | None = None,
    duration_ms: int | None = None,
    source_url: str | None = None,
    message: str | None = None,
    error_message: str | None = None,
    detail: dict[str, Any] | None = None,
    job_run_id: int | None = None,
    fetch_log_id: int | None = None,
    raw_result_id: int | None = None,
    commit: bool = True,
) -> ProviderEvent:
    normalized_status = _normalized_status(status)
    event = ProviderEvent(
        market=_normalized_market(market),
        provider=_normalized_provider(provider),
        resource=_normalized_key(resource, default="unknown"),
        target=_normalized_key(target, default="all"),
        status=normalized_status,
        severity=_severity_for(normalized_status, severity),
        event_type=_normalized_key(event_type, default="fetch").lower(),
        event_time=_utc_datetime(event_time or _now()),
        observed_at=_utc_datetime(observed_at or _now()),
        http_status_code=http_status_code,
        rate_limited=rate_limited,
        retry_after_seconds=retry_after_seconds,
        duration_ms=duration_ms,
        source_url=source_url,
        message=message,
        error_message=error_message,
        detail_json=_json_dumps(detail),
        job_run_id=job_run_id,
        fetch_log_id=fetch_log_id,
        raw_result_id=raw_result_id,
    )
    db.add(event)
    if commit:
        db.commit()
        db.refresh(event)
    else:
        db.flush()
    return event


def _event_query(
    db: Session,
    *,
    market: str | None = None,
    provider: str | None = None,
    resource: str | None = None,
    target: str | None = None,
    status: str | None = None,
):
    query = db.query(ProviderEvent)
    if market:
        query = query.filter(ProviderEvent.market == _normalized_market(market))
    if provider:
        query = query.filter(ProviderEvent.provider == _normalized_provider(provider))
    if resource:
        query = query.filter(ProviderEvent.resource == resource)
    if target:
        query = query.filter(ProviderEvent.target == _normalized_key(target))
    if status:
        query = query.filter(ProviderEvent.status == _normalized_status(status))
    return query


def list_provider_events(
    db: Session,
    *,
    market: str | None = None,
    provider: str | None = None,
    resource: str | None = None,
    target: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 500))
    events = (
        _event_query(
            db,
            market=market,
            provider=provider,
            resource=resource,
            target=target,
            status=status,
        )
        .options(load_only(*PROVIDER_EVENT_READ_COLUMNS))
        .order_by(ProviderEvent.event_time.desc(), ProviderEvent.id.desc())
        .limit(limit)
        .all()
    )
    return [provider_event_to_dict(event) for event in events]


def _matching_events_query(
    db: Session,
    *,
    market: str,
    provider: str,
    resource: str,
    target: str,
):
    provider_candidates = _provider_candidates(provider)
    provider_filter = True if provider_candidates == ("all",) else or_(
        ProviderEvent.provider.in_(provider_candidates),
        ProviderEvent.provider == "all",
    )
    return (
        db.query(ProviderEvent)
        .filter(ProviderEvent.market == _normalized_market(market))
        .filter(ProviderEvent.resource == resource)
        .filter(or_(ProviderEvent.target == target, ProviderEvent.target == "all"))
        .filter(provider_filter)
    )


def provider_event_summary(
    db: Session,
    *,
    market: str,
    provider: str,
    resource: str,
    target: str,
    recent_window_hours: int = DEFAULT_RECENT_WINDOW_HOURS,
) -> dict[str, Any]:
    query = _matching_events_query(
        db,
        market=market,
        provider=provider,
        resource=resource,
        target=target,
    )
    latest_event = (
        query.options(load_only(*PROVIDER_EVENT_READ_COLUMNS))
        .order_by(ProviderEvent.event_time.desc(), ProviderEvent.id.desc())
        .first()
    )
    since = _now() - timedelta(hours=max(1, recent_window_hours))
    recent_event_count, recent_error_count = (
        query.filter(ProviderEvent.event_time >= since)
        .with_entities(
            func.count(ProviderEvent.id),
            func.coalesce(
                func.sum(
                    case(
                        (ProviderEvent.status.in_(ERROR_STATUSES), 1),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        .one()
    )
    ordered_events = (
        query.options(load_only(ProviderEvent.status))
        .order_by(ProviderEvent.event_time.desc(), ProviderEvent.id.desc())
        .limit(25)
        .all()
    )
    consecutive_error_count = 0
    for event in ordered_events:
        if event.status not in ERROR_STATUSES:
            break
        consecutive_error_count += 1

    return {
        "latest_event": provider_event_to_dict(latest_event) if latest_event else None,
        "recent_event_count": recent_event_count,
        "recent_error_count": recent_error_count,
        "consecutive_error_count": consecutive_error_count,
    }


def enrich_source_health_entries(
    db: Session,
    *,
    market: str,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for entry in entries:
        provider = _normalized_provider(entry.get("provider"))
        target = _normalized_key(entry.get("target"))
        resource = _normalized_key(entry.get("resource"), default="unknown")
        try:
            summary = provider_event_summary(
                db,
                market=market,
                provider=provider,
                resource=resource,
                target=target,
            )
            latest_event = summary.get("latest_event") if isinstance(summary.get("latest_event"), dict) else None
            latest_event_detail = (
                latest_event.get("detail")
                if latest_event and isinstance(latest_event.get("detail"), dict)
                else {}
            )
            next_eligible_refresh_at = _parse_datetime(
                latest_event_detail.get("next_eligible_refresh_at")
            )
            refresh_eligible = bool(
                next_eligible_refresh_at is None
                or _utc_datetime(next_eligible_refresh_at) <= _now()
            )
            enriched_entry = dict(entry)
            enriched_entry.update(
                {
                    "latest_event_id": latest_event.get("id") if latest_event else None,
                    "latest_event_at": latest_event.get("event_time") if latest_event else None,
                    "latest_event_status": latest_event.get("status") if latest_event else None,
                    "latest_event_severity": latest_event.get("severity") if latest_event else None,
                    "latest_event_message": (
                        latest_event.get("error_message") or latest_event.get("message")
                        if latest_event
                        else None
                    ),
                    "latest_event_scope": "historical_provider_event",
                    "historical_latest_event_at": (
                        latest_event.get("event_time") if latest_event else None
                    ),
                    "historical_latest_event_status": (
                        latest_event.get("status") if latest_event else None
                    ),
                    "historical_latest_event_severity": (
                        latest_event.get("severity") if latest_event else None
                    ),
                    "historical_latest_event_message": (
                        latest_event.get("error_message")
                        or latest_event.get("message")
                        if latest_event
                        else None
                    ),
                    "latest_event_detail": latest_event_detail or None,
                    "next_eligible_refresh_at": (
                        _utc_datetime(next_eligible_refresh_at).isoformat()
                        if next_eligible_refresh_at
                        else None
                    ),
                    "refresh_eligible": refresh_eligible,
                    "recent_event_count": int(summary["recent_event_count"] or 0),
                    "recent_error_count": int(summary["recent_error_count"] or 0),
                    "consecutive_error_count": summary["consecutive_error_count"],
                }
            )
            enriched_entry["status_dimensions"] = build_status_dimensions(
                enriched_entry
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            # A malformed historical diagnostic must not erase readable dataset
            # evidence or mark every provider failed. No read-side repair.
            enriched_entry = dict(entry)
            enriched_entry["provider_event_diagnostics"] = {
                "status": "unavailable", "reason_code": "MALFORMED_PROVIDER_HEALTH_ENTRY",
            }
            enriched_entry["status_dimensions"] = build_status_dimensions(enriched_entry)
        enriched.append(enriched_entry)
    return enriched


def _snapshot_values(
    *,
    market: str,
    entry: dict[str, Any],
    checked_at: datetime,
) -> dict[str, Any]:
    return {
        "market": _normalized_market(market),
        "resource": _normalized_key(entry.get("resource"), default="unknown"),
        "target": _normalized_key(entry.get("target")),
        "provider": _normalized_provider(entry.get("provider")),
        "status": _normalized_status(entry.get("status")),
        "ok": bool(entry.get("ok")),
        "row_count": int(entry.get("row_count") or 0),
        "required": bool(entry.get("required", True)),
        "data_quality": _normalized_key(entry.get("data_quality"), default="unknown"),
        "latest_data_date": _parse_date(entry.get("latest_data_date")),
        "latest_data_key": entry.get("latest_data_key"),
        "latest_observed_at": _parse_datetime(entry.get("latest_fetched_at"))
        or _parse_datetime(entry.get("latest_updated_at")),
        "expected_data_date": _parse_date(entry.get("expected_data_date")),
        "freshness_lag_days": entry.get("freshness_lag_days"),
        "release_status": entry.get("release_status"),
        "reason": entry.get("reason"),
        "latest_event_id": entry.get("latest_event_id"),
        "latest_event_at": _parse_datetime(entry.get("latest_event_at")),
        "latest_event_status": entry.get("latest_event_status"),
        "latest_event_severity": entry.get("latest_event_severity"),
        "latest_event_message": entry.get("latest_event_message"),
        "recent_event_count": int(entry.get("recent_event_count") or 0),
        "recent_error_count": int(entry.get("recent_error_count") or 0),
        "consecutive_error_count": int(entry.get("consecutive_error_count") or 0),
        "snapshot_json": _json_dumps(entry),
        "checked_at": checked_at,
        "updated_at": checked_at,
    }


def sync_source_health_snapshots(
    db: Session,
    *,
    market: str,
    entries: list[dict[str, Any]],
    checked_at: datetime | None = None,
    commit: bool = True,
) -> list[SourceHealthSnapshot]:
    checked_at = checked_at or utc_now()
    snapshots: list[SourceHealthSnapshot] = []
    for entry in entries:
        values = _snapshot_values(market=market, entry=entry, checked_at=checked_at)
        snapshot = (
            db.query(SourceHealthSnapshot)
            .filter(SourceHealthSnapshot.market == values["market"])
            .filter(SourceHealthSnapshot.resource == values["resource"])
            .filter(SourceHealthSnapshot.target == values["target"])
            .filter(SourceHealthSnapshot.provider == values["provider"])
            .first()
        )
        status_changed = (
            snapshot is None or snapshot.status != values["status"]
        )
        if (
            status_changed
            and values["status"] in DEGRADED_SOURCE_HEALTH_STATUSES
            and not values.get("latest_event_id")
        ):
            event = record_provider_event(
                db,
                market=values["market"],
                provider=values["provider"],
                resource=values["resource"],
                target=values["target"],
                status=values["status"],
                event_type="source_health_transition",
                event_time=checked_at,
                observed_at=checked_at,
                source_url=entry.get("source_url"),
                message=values.get("reason")
                or (
                    "Source health entered a degraded state: "
                    f"{values['status']}."
                ),
                detail={
                    "previous_status": snapshot.status if snapshot else None,
                    "current_status": values["status"],
                    "row_count": values["row_count"],
                    "latest_data_date": entry.get("latest_data_date"),
                    "expected_data_date": entry.get("expected_data_date"),
                    "freshness_lag_days": entry.get("freshness_lag_days"),
                },
                commit=False,
            )
            values.update(
                {
                    "latest_event_id": event.id,
                    "latest_event_at": checked_at,
                    "latest_event_status": event.status,
                    "latest_event_severity": event.severity,
                    "latest_event_message": event.message,
                    "recent_event_count": (
                        int(snapshot.recent_event_count or 0) + 1
                        if snapshot is not None
                        else 1
                    ),
                    "recent_error_count": (
                        int(snapshot.recent_error_count or 0)
                        if snapshot is not None
                        else 0
                    )
                    + (1 if event.status in ERROR_STATUSES else 0),
                    "consecutive_error_count": (
                        int(snapshot.consecutive_error_count or 0) + 1
                        if snapshot is not None
                        and event.status in ERROR_STATUSES
                        else 1
                        if event.status in ERROR_STATUSES
                        else 0
                    ),
                }
            )
        elif snapshot is not None and not values.get("latest_event_id"):
            for key in (
                "latest_event_id",
                "latest_event_at",
                "latest_event_status",
                "latest_event_severity",
                "latest_event_message",
                "recent_event_count",
                "recent_error_count",
                "consecutive_error_count",
            ):
                values[key] = getattr(snapshot, key)
        if snapshot is None:
            snapshot = SourceHealthSnapshot(created_at=checked_at, **values)
            db.add(snapshot)
        else:
            for key, value in values.items():
                setattr(snapshot, key, value)
        snapshots.append(snapshot)

    if commit:
        db.commit()
        for snapshot in snapshots:
            db.refresh(snapshot)
    else:
        db.flush()
    return snapshots


def list_source_health_snapshots(
    db: Session,
    *,
    market: str | None = None,
    provider: str | None = None,
    resource: str | None = None,
    target: str | None = None,
    status: str | None = None,
    include_historical: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 1000))
    query = db.query(SourceHealthSnapshot)
    if market:
        query = query.filter(SourceHealthSnapshot.market == _normalized_market(market))
    if provider:
        query = query.filter(SourceHealthSnapshot.provider == _normalized_provider(provider))
    if resource:
        query = query.filter(SourceHealthSnapshot.resource == resource)
    if target:
        query = query.filter(SourceHealthSnapshot.target == _normalized_key(target))
    if status:
        query = query.filter(SourceHealthSnapshot.status == _normalized_status(status))
    generation_map = source_health_provider_generation_map(
        db,
        market=market,
        resource=resource,
        target=target,
    )
    scope_generation_map = source_health_scope_generation_map(
        db,
        market=market,
        resource=resource,
    )
    snapshots = (
        query.order_by(SourceHealthSnapshot.checked_at.desc(), SourceHealthSnapshot.id.desc())
        .limit(limit if include_historical else min(limit * 4, 4000))
        .all()
    )
    now = _now()
    rows = [
        source_health_snapshot_to_dict(
            snapshot,
            now=now,
            current_provider_checked_at=generation_map.get(
                (
                    str(snapshot.market or "").lower(),
                    str(snapshot.resource or ""),
                    str(snapshot.target or "all"),
                )
            ),
            current_scope_checked_at=scope_generation_map.get(
                (
                    str(snapshot.market or "").lower(),
                    str(snapshot.resource or ""),
                )
            ),
        )
        for snapshot in snapshots
    ]
    if not include_historical:
        rows = [row for row in rows if row["is_operational"]]
    return rows[:limit]


__all__ = [
    "DEFAULT_SOURCE_HEALTH_SNAPSHOT_STALE_SECONDS",
    "enrich_source_health_entries",
    "list_provider_events",
    "list_source_health_snapshots",
    "provider_event_summary",
    "provider_event_to_dict",
    "record_provider_event",
    "source_health_snapshot_to_dict",
    "source_health_provider_generation_map",
    "source_health_scope_generation_map",
    "source_health_snapshot_lifecycle",
    "sync_source_health_snapshots",
]
