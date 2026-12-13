"""EOD orchestration over the injected canonical market owners and checkpoint writer."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from time import monotonic, sleep
from typing import Any, Callable, Protocol

from sqlalchemy.orm import Session

from app.db.eod_checkpoint import (
    _decode_detail, _encode_detail, _result_coverage_counts, _update_repair_state,
    persist_eod_coverage, serialize_eod_checkpoint,
)
from app.db.models import MarketDatasetCoverageCheckpoint, utc_now
from app.market.taiwan_rules import expected_daily_price_date
from app.market.tw_full_market_eod import (
    TaiwanDailyQualifier, compute_taiwan_eod_coverage, taiwan_bulk_eod_refresh_window,
)
from app.market_data.eod_coverage import (
    CHECKPOINT_VERSION, TW_SCOPE_KEY, US_SCOPE_KEY, CoverageComputation, _lifecycle_result,
    eod_lifecycle_contract, eod_reconcile_bounds, normalize_coverage_market,
)
from app.observability.provider_http import provider_http_failure
from app.pipelines.fetch_pipeline import refresh_source
from app.sources.defaults import (
    TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
)
from app.sources.service import get_source_by_name
from app.utils.backfill_checkpoint import BackfillContextChanged
from app.utils.owner_checkpoint import OwnerWork, OwnerOutcomeUnknown

ProgressCallback = Callable[[int | None, int | None, str | None], None]
TaiwanVenueRefresher = Callable[..., dict[str, Any]]


class USFullMarketEodPort(Protocol):
    """US-owned lifecycle port injected at the job/composition boundary."""

    def expected_trade_date(self, *, now: datetime | None = None) -> date: ...

    def compute_coverage(
        self,
        db: Session,
        *,
        expected_trade_date: date,
    ) -> "CoverageComputation": ...

    def refresh_symbol(
        self,
        db: Session,
        *,
        symbol: str,
        expected_trade_date: date,
        max_external_calls: int = 2,
    ) -> dict[str, Any]: ...


def expected_eod_trade_date(
    market: str,
    *,
    now: datetime | None = None,
    us_port: USFullMarketEodPort | None = None,
    include_early_regular: bool = False,
) -> date:
    normalized = normalize_coverage_market(market)
    eod_lifecycle_contract(normalized)
    if normalized == "TW":
        if include_early_regular:
            return expected_daily_price_date(now=now, allow_early_regular=True)
        return expected_daily_price_date(now=now)
    if us_port is None:
        raise ValueError("US EOD expected state requires an injected market-owned port")
    return us_port.expected_trade_date(now=now)


def compute_eod_coverage(
    db: Session,
    *,
    market: str,
    expected_trade_date: date | None = None,
    us_port: USFullMarketEodPort | None = None,
    taiwan_daily_qualifier: TaiwanDailyQualifier | None = None,
    include_published: bool = False,
) -> CoverageComputation:
    normalized = normalize_coverage_market(market)
    expected = expected_trade_date or expected_eod_trade_date(
        normalized,
        us_port=us_port,
    )
    if normalized == "US":
        if us_port is None:
            raise ValueError("US EOD coverage requires an injected market-owned port")
        return us_port.compute_coverage(db, expected_trade_date=expected)
    if taiwan_daily_qualifier is None:
        raise ValueError("TW EOD coverage requires an injected canonical Daily qualification port")
    return compute_taiwan_eod_coverage(db, expected=expected, taiwan_daily_qualifier=taiwan_daily_qualifier,
                                       include_published=include_published)


def _as_aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _release_guard_retry_is_now_eligible(
    row: MarketDatasetCoverageCheckpoint,
    *,
    market: str,
    expected_trade_date: date,
    now: datetime,
) -> bool:
    if market != "TW" or row.repair_status != "deferred":
        return False
    repair = _decode_detail(row.detail_json).get("repair")
    if not isinstance(repair, dict) or repair.get("phase") != "release_guard":
        return False
    eligible, _retry_at, _reason = taiwan_bulk_eod_refresh_window(
        expected_trade_date=expected_trade_date,
        now=now,
    )
    return eligible


def should_enqueue_eod_reconcile(
    db: Session,
    *,
    market: str,
    expected_trade_date: date | None = None,
    now: datetime | None = None,
    us_port: USFullMarketEodPort | None = None,
    taiwan_daily_qualifier: TaiwanDailyQualifier | None = None,
    retry_at_callback: Callable[[datetime], None] | None = None,
    publication_due: Callable[[Session, datetime], bool] | None = None,
) -> bool:
    normalized = normalize_coverage_market(market)
    decision_now = now or utc_now()
    expected = expected_trade_date or expected_eod_trade_date(
        normalized,
        now=decision_now,
        us_port=us_port,
    )
    computation = compute_eod_coverage(
        db,
        market=normalized,
        expected_trade_date=expected,
        us_port=us_port,
        taiwan_daily_qualifier=taiwan_daily_qualifier,
        include_published=True,
    )
    dataset_id = eod_lifecycle_contract(normalized).dataset_id
    scope_key = TW_SCOPE_KEY if normalized == "TW" else US_SCOPE_KEY
    row = (
        db.query(MarketDatasetCoverageCheckpoint)
        .filter(MarketDatasetCoverageCheckpoint.dataset_id == dataset_id)
        .filter(MarketDatasetCoverageCheckpoint.scope_key == scope_key)
        .filter(MarketDatasetCoverageCheckpoint.expected_trade_date == expected)
        .filter(
            MarketDatasetCoverageCheckpoint.universe_hash
            == computation.universe_hash
        )
        .order_by(MarketDatasetCoverageCheckpoint.checked_at.desc())
        .first()
    )
    if row is None:
        return True
    next_retry_at = _as_aware_utc(row.next_retry_at)
    decision_now_utc = _as_aware_utc(decision_now) or utc_now()
    if (
        next_retry_at is not None
        and next_retry_at > decision_now_utc
        and not _release_guard_retry_is_now_eligible(
            row,
            market=normalized,
            expected_trade_date=expected,
            now=decision_now,
        )
    ):
        if retry_at_callback is not None:
            retry_at_callback(next_retry_at)
        return False
    if normalized == "TW" and computation.postcondition_met:
        previous = _decode_detail(row.detail_json)
        if (previous.get("collection_postcondition_met") is False
                or _encode_detail(previous.get("collection_dispositions", {}))
                != _encode_detail(computation.collection_dispositions)
                or (previous.get("etf_coverage") or {}).get("universe_hash")
                != (computation.etf_detail() or {}).get("universe_hash")):
            return True
    if normalized == "TW" and not computation.postcondition_met and computation.exhausted_official_reports and not (
            _tw_unresolved_venues(computation) or computation.missing_published_venues):
        return row.repair_status != "source_exhausted" or _decode_detail(row.detail_json).get(
            "exhausted_official_reports") != computation.exhausted_official_reports
    return (row.status != computation.status or not computation.postcondition_met
            or (publication_due is not None and publication_due(db, decision_now)))


def _tw_unresolved_venues(computation: CoverageComputation) -> set[str]:
    unresolved = set(computation.unresolved_symbols)
    if computation.etf_coverage is not None:
        unresolved.update(computation.etf_coverage.unresolved_symbols)
    status_venues = ({"TPEX"} if computation.tpex_status_due else set()) | ({"TWSE"} if computation.twse_status_due else set())
    return status_venues | set(computation.etf_turnover_pending) | set(computation.odd_lot_lanes_due) | {
        member.venue
        for member in computation.collection_members
        if member.symbol in unresolved and member.symbol not in computation.exhausted_official_reports
    }


def _tw_venue_coverage(
    computation: CoverageComputation,
    venue: str,
) -> dict[str, Any]:
    ordinary = dict(
        computation.detail().get("venue_breakdown", {}).get(
            venue,
            {
                "universe_count": 0,
                "current_count": 0,
                "partial_count": 0,
                "stale_count": 0,
                "missing_count": 0,
                "coverage_ratio": 0.0,
                "status": "unavailable",
            },
        )
    )
    if computation.etf_coverage is None:
        return ordinary
    etf = computation.etf_coverage.detail()["venue_breakdown"].get(venue, {})
    if not etf.get("universe_count"):
        return ordinary
    combined = {key: int(ordinary[key]) + int(etf.get(key, 0)) for key in (
        "universe_count", "current_count", "partial_count", "stale_count", "missing_count")}
    return {**combined, "coverage_ratio": combined["current_count"] / max(combined["universe_count"], 1),
            "scope": "daily_collection_stock_and_etf", "ordinary_stock": ordinary, "etf": etf}


def _iso_trade_dates(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    normalized = []
    for value in values:
        if isinstance(value, (date, datetime)):
            normalized.append(
                value.date().isoformat()
                if isinstance(value, datetime)
                else value.isoformat()
            )
        elif isinstance(value, str) and value.strip():
            normalized.append(value.strip()[:10])
    return list(dict.fromkeys(normalized))


def _iso_temporal(value: Any) -> str | None:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _repair_tw_eod(
    db: Session,
    *,
    row: MarketDatasetCoverageCheckpoint,
    computation: CoverageComputation,
    job_id: int | None,
    progress_callback: ProgressCallback | None,
    error_backoff_seconds: int,
    max_calls: int,
    deadline: float,
    venue_refresher: TaiwanVenueRefresher | None,
    taiwan_daily_qualifier: TaiwanDailyQualifier,
    persist_checkpoint: Callable = persist_eod_coverage,
    priority_symbols: Callable[[], tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    source_by_venue = (
        ("TWSE", TWSE_DAILY_TRADING_SOURCE_NAME),
        ("TPEX", TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME),
    )
    unresolved_venues = _tw_unresolved_venues(computation)
    priority_set = set(priority_symbols()) if priority_symbols else set()
    priority_venues = {member.venue for member in computation.collection_members if member.symbol in priority_set}
    source_by_venue = tuple(sorted(source_by_venue, key=lambda item: item[0] not in priority_venues))
    targets = [
        item for item in source_by_venue if item[0] in unresolved_venues | computation.missing_published_venues
    ]
    # Keep the existing venue cursor fair across bounded jobs. Otherwise one
    # failing venue's fallback can consume every call on every retry forever.
    cursor_index = next((index for index, item in enumerate(targets)
                         if item[0] == row.cursor_symbol), None)
    if cursor_index is not None:
        targets = targets[cursor_index + 1:] + targets[:cursor_index + 1]
    # Rotate the full unresolved order before admission. A one-call request
    # must not hide the other venue from the cursor and starve it forever.
    targets = targets[:max_calls]
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    calls_used = 0
    attempted_count = 0
    # Opaque market-owner continuation, bound by this checkpoint's date/universe.
    # Shared scheduling owns call admission/venue fairness, never route priority.
    route_states = dict(_decode_detail(row.detail_json).get("venue_route_states") or {})
    original_routes = route_states.copy()
    _update_repair_state(
        db,
        row,
        repair_status="running",
        repair_provider="twse+tpex",
        job_id=job_id,
        detail_update={"repair": {"phase": "provider_refresh", "target_count": len(targets)}},
    )
    for index, (venue, source_name) in enumerate(targets, start=1):
        if progress_callback:
            progress_callback(index - 1, max(len(targets), 1), f"Refreshing {venue} full-market EOD.")
        try:
            remaining_seconds = int(deadline - monotonic())
            remaining_calls = max_calls - calls_used
            if remaining_seconds < 1 or remaining_calls < 1:
                break
            attempted_count += 1
            before_coverage = _tw_venue_coverage(computation, venue)
            refresh_daily = venue in unresolved_venues
            refresh_published = venue in computation.missing_published_venues
            if venue_refresher is None:
                # Legacy daily-only callers cannot repair published evidence.
                # Never turn that missing qualification into a successful job.
                if not refresh_daily:
                    raise ValueError("TW published repair requires the injected venue owner")
                calls_used += 1
                source = get_source_by_name(db, source_name)
                result = refresh_source(
                    db=db,
                    source_id=source.id,
                    trade_date=computation.expected_trade_date,
                )
            else:
                # Give each remaining venue a primary/continuation opportunity
                # before this venue spends the shared budget on its fallback.
                reserved_calls = max(1, remaining_calls - (len(targets) - index))
                calls_used += reserved_calls  # Unknown/exception usage stays charged.
                result = venue_refresher(
                    db=db,
                    venue=venue,
                    trade_date=computation.expected_trade_date,
                    refresh_daily=refresh_daily,
                    refresh_published=refresh_published,
                    timeout_seconds=min(30, remaining_seconds),
                    max_external_calls=reserved_calls,
                    route_state=route_states.get(venue, {}),
                    **({"odd_lot_lanes_due": tuple(computation.odd_lot_lanes_due[venue])}
                       if venue in computation.odd_lot_lanes_due else {}),
                    **({"etf_trading_units_due": True} if venue in computation.etf_unit_venues_due else {}),
                    **({"tpex_status_due": True} if venue == "TPEX" and computation.tpex_status_due else {}),
                    **({"twse_status_due": computation.twse_status_due}
                       if venue == "TWSE" and computation.twse_status_due else {}),
                    **({"monthly_repair_symbols": computation.monthly_repair_symbols}
                       if venue == "TWSE" and computation.monthly_repair_symbols else {}),
                )
                actual_calls = result.get("external_call_count")
                if type(actual_calls) is not int or not 0 <= actual_calls <= reserved_calls:
                    raise ValueError("TW_EOD_PROVIDER_USAGE_UNKNOWN")
                calls_used -= reserved_calls - actual_calls
                if isinstance(result.get("route_continuation"), dict):
                    route_states[venue] = result["route_continuation"]
            refreshed_attempt = compute_eod_coverage(
                db,
                market="TW",
                expected_trade_date=computation.expected_trade_date,
                taiwan_daily_qualifier=taiwan_daily_qualifier,
                include_published=True,
            )
            after_coverage = _tw_venue_coverage(refreshed_attempt, venue)
            observed_trade_dates = _iso_trade_dates(
                result.get("replaced_trade_dates")
            )
            expected_trade_date = computation.expected_trade_date.isoformat()
            transport_ok = result.get("fetch_status") == "success"
            qualified = transport_ok and result.get("parse_status") == "success"
            research_ready = qualified and int(result.get("research_ready_count") or 0) > 0
            publication_pending = (venue_refresher is not None
                and result.get("publication_pending") is True and result.get("external_call_count") == 0)
            venue_advanced = (int(after_coverage["current_count"]) > int(before_coverage["current_count"])
                or (venue == "TWSE" and bool(set(computation.twse_status_due) - set(refreshed_attempt.twse_status_due)))
                or (venue == "TPEX" and computation.tpex_status_due and not refreshed_attempt.tpex_status_due)
                or (venue in computation.etf_unit_venues_due and venue not in refreshed_attempt.etf_unit_venues_due)
                or bool(result.get("activity_reports") and set(computation.odd_lot_lanes_due.get(venue, ()))
                        - set(refreshed_attempt.odd_lot_lanes_due.get(venue, ()))))
            venue_members = {m.symbol for m in refreshed_attempt.collection_members if m.venue == venue}
            unresolved = set(refreshed_attempt.unresolved_symbols)
            if refreshed_attempt.etf_coverage:
                unresolved.update(refreshed_attempt.etf_coverage.unresolved_symbols)
            venue_postcondition_met = bool(venue_members) and venue_members.isdisjoint(unresolved)
            published_postcondition_met = venue not in refreshed_attempt.missing_published_venues
            dataset_success = qualified and (
                venue_advanced or venue_postcondition_met
            ) and published_postcondition_met
            if publication_pending:
                dataset_status = "publication_pending"
            elif not transport_ok:
                dataset_status = "transport_error"
            elif not qualified:
                dataset_status = (
                    "stale_payload"
                    if "OFFICIAL_PAYLOAD_PREDATES_EXPECTED_DATE" in (result.get("limitations") or [])
                    else "payload_qualification_failed"
                )
            elif research_ready:
                dataset_status = "regular_research_only"
            elif venue_postcondition_met:
                dataset_status = "current"
            elif venue_advanced:
                dataset_status = "advanced_partial"
            elif observed_trade_dates and expected_trade_date not in observed_trade_dates:
                dataset_status = "stale_payload"
            elif result.get("is_duplicate") is True:
                dataset_status = "unchanged_duplicate"
            elif observed_trade_dates:
                dataset_status = "expected_payload_without_coverage_advance"
            else:
                dataset_status = "unchanged"
            compact = {
                "venue": venue,
                "source_name": result.get("source_name") or source_name,
                "resource_attempts": result.get("resource_attempts") or [],
                "limitations": result.get("limitations") or [],
                "fetch_status": result.get("fetch_status"),
                "parse_status": result.get("parse_status"),
                "parsed_count": result.get("parsed_count"),
                "data_quality_status": result.get("data_quality_status"),
                "raw_result_id": result.get("raw_result_id"),
                "raw_result_ids": result.get("raw_result_ids") or [],
                "monthly_results": result.get("monthly_results") or [],
                "route_continuation": result.get("route_continuation"),
                "fetched_at": _iso_temporal(result.get("fetched_at")),
                "is_duplicate": result.get("is_duplicate"),
                "observed_trade_dates": observed_trade_dates,
                "expected_trade_date_observed": (
                    expected_trade_date in observed_trade_dates
                    if observed_trade_dates
                    else None
                ),
                "dataset_status": dataset_status,
                "research_ready_count": result.get("research_ready_count", 0),
                "release_status": result.get("release_status"),
                "dataset_advanced": venue_advanced,
                "venue_postcondition_met": venue_postcondition_met,
                "published_postcondition_met": published_postcondition_met,
                "refresh_daily": refresh_daily,
                "refresh_published": refresh_published,
                "coverage_before": before_coverage,
                "coverage_after": after_coverage,
                "error_message": result.get("error_message"),
            }
            results.append(compact)
            _update_repair_state(
                db,
                row,
                repair_status="running" if qualified else "partial",
                repair_provider="twse+tpex",
                job_id=job_id,
                cursor_symbol=venue,
                attempted_delta=1,
                succeeded_delta=1 if dataset_success else 0,
                failed_delta=0 if dataset_success or research_ready or publication_pending else 1,
                consecutive_error_count=(
                    0 if dataset_success or research_ready or publication_pending else row.consecutive_error_count + 1
                ),
                mark_success=dataset_success,
                detail_update={"venue_route_states": route_states},
            )
            if not qualified and not publication_pending:
                errors.append({"venue": venue, "message": result.get("error_message") or result.get("message")})
        except Exception as exc:
            db.rollback()
            failure = provider_http_failure(exc)
            error = {"venue": venue, "message": str(exc)}
            if failure is not None:
                error.update(failure.diagnostic_fields())
            errors.append(error)
            _update_repair_state(
                db,
                row,
                repair_status="rate_limited" if failure and failure.rate_limited else "error",
                repair_provider="twse+tpex",
                job_id=job_id,
                cursor_symbol=venue,
                attempted_delta=1,
                failed_delta=1,
                consecutive_error_count=row.consecutive_error_count + 1,
                next_retry_at=utc_now() + timedelta(
                    seconds=max(
                        int(failure.retry_after_seconds or 0) if failure else 0,
                        error_backoff_seconds,
                    )
                ),
                detail_update={"last_error": error},
            )
        if progress_callback:
            progress_callback(index, max(len(targets), 1), f"Refreshed {index}/{len(targets)} Taiwan EOD sources.")

    refreshed = compute_eod_coverage(
        db,
        market="TW",
        expected_trade_date=computation.expected_trade_date,
        taiwan_daily_qualifier=taiwan_daily_qualifier,
        include_published=True,
    )
    refreshed_row = persist_checkpoint(
        db,
        refreshed,
        detail_extra={"repair": {"provider_results": results, "errors": errors[:10],
                                 "external_call_budget_used": calls_used}},
    )
    complete = refreshed.postcondition_met
    exhausted = bool(refreshed.exhausted_official_reports) and not (
        _tw_unresolved_venues(refreshed) or refreshed.missing_published_venues)
    pending_months = (not errors and not refreshed_row.next_retry_at and bool(refreshed.monthly_repair_symbols)
                      and (refreshed.current_count > computation.current_count
                           or refreshed.monthly_repair_symbols != computation.monthly_repair_symbols))
    pending_routes = not errors and not refreshed_row.next_retry_at and any(
        state.get("pending_resources") and state != original_routes.get(venue)
        for venue, state in route_states.items()
        if venue in (_tw_unresolved_venues(refreshed) | refreshed.missing_published_venues)
    )
    activity_progress = (refreshed.odd_lot_lanes_due != computation.odd_lot_lanes_due
                         or bool(set(computation.twse_status_due) - set(refreshed.twse_status_due))
                         or (computation.tpex_status_due and not refreshed.tpex_status_due)
                         or bool(set(computation.etf_unit_venues_due) - set(refreshed.etf_unit_venues_due)))
    continue_repair = bool((pending_months or pending_routes or activity_progress) and not (complete or exhausted))
    final_status = "complete" if complete else "source_exhausted" if exhausted else ("error" if errors and not results else "partial")
    _update_repair_state(
        db,
        refreshed_row,
        repair_status=final_status,
        repair_provider="twse+tpex",
        job_id=job_id,
        consecutive_error_count=0 if complete else refreshed_row.consecutive_error_count,
        next_retry_at=None if complete or exhausted or continue_repair else (
            refreshed_row.next_retry_at or utc_now() + timedelta(seconds=max(60, error_backoff_seconds))),
        mark_success=complete,
    )
    return {
        "status": "completed" if complete else "source_exhausted" if exhausted else "partial",
        "postcondition_met": complete,
        "continuation_required": continue_repair,
        "market": "TW",
        **_lifecycle_result(refreshed),
        **_result_coverage_counts(refreshed_row),
        "attempted_count": attempted_count,
        "external_call_budget_used": calls_used,
        "success_count": sum(
            1
            for item in results
            if (item.get("dataset_advanced") is True
                or item.get("venue_postcondition_met") is True)
            and item.get("published_postcondition_met") is True
        ),
        "transport_success_count": sum(
            1
            for item in results
            if item.get("fetch_status") == "success"
        ),
        "unchanged_count": sum(
            1
            for item in results
            if item.get("dataset_status")
            in {
                "stale_payload",
                "unchanged_duplicate",
                "expected_payload_without_coverage_advance",
                "unchanged",
            }
        ),
        "error_count": len(errors),
        "errors": errors[:10],
        "checkpoint": serialize_eod_checkpoint(refreshed_row),
        "message": "Taiwan full-market EOD coverage reconciled with official bulk sources.",
    }


def _rotate_after_cursor(symbols: tuple[str, ...], cursor: str | None) -> tuple[str, ...]:
    if not symbols or not cursor:
        return symbols
    after = tuple(symbol for symbol in symbols if symbol > cursor)
    before_or_equal = tuple(symbol for symbol in symbols if symbol <= cursor)
    return after + before_or_equal


def _repair_us_eod(
    db: Session, *, row: MarketDatasetCoverageCheckpoint, computation: CoverageComputation,
    job_id: int | None, max_symbols: int, max_runtime_seconds: int, sleep_seconds: float,
    max_consecutive_errors: int, error_backoff_seconds: int,
    progress_callback: ProgressCallback | None, us_port: USFullMarketEodPort,
    priority_symbols: Callable[[], tuple[str, ...]] | None = None,
    continuation=None, resume_state=None, identity=None,
) -> dict[str, Any]:
    candidates = _rotate_after_cursor(computation.unresolved_symbols, row.cursor_symbol)
    priority = tuple(priority_symbols()) if priority_symbols else ()
    dispatch_offset = int(row.attempted_count or 0)
    remaining = list(candidates)
    targets = []
    # Freeze the exact original priority/rotation, including the fifth background slot.
    for index in range(1, min(len(candidates), max_symbols) + 1):
        preferred = priority if (dispatch_offset + index) % 5 else ()
        symbol = next((value for value in preferred if value in remaining), remaining[0])
        targets.append(symbol)
        remaining.remove(symbol)
    work = OwnerWork("us_eod_symbols", identity, targets, continuation=continuation,
        resume_state=resume_state, context={"candidates": list(candidates), "priority": list(priority),
            "dispatch_offset": dispatch_offset, "initial_current": computation.current_count,
            "consecutive_errors": int(row.consecutive_error_count or 0), "next_retry_at": None})
    candidates = work.state["context"]["candidates"]
    targets = work.state["items"]
    outcomes = [entry["outcome"] for entry in work.state["results"]]
    errors = [entry["error"] for entry in outcomes if entry["error"] is not None]
    attempted = work.state["totals"]["attempted"]
    succeeded = work.state["totals"]["succeeded"]
    rate_limited = any(entry["rate_limited"] for entry in outcomes)
    consecutive_errors = work.state["context"]["consecutive_errors"]
    tick = monotonic()
    # End the owner admission read before exposing a safe point.
    work.notify("save")
    work.notify("checkpoint")
    for index, symbol in enumerate(targets[attempted:], start=attempted + 1):
        elapsed = work.state["elapsed"] + monotonic() - tick
        next_retry = work.state["context"]["next_retry_at"]
        if (elapsed >= max_runtime_seconds or rate_limited or (attempted > 0 and consecutive_errors >= max_consecutive_errors)
                or (next_retry and datetime.fromisoformat(next_retry) > utc_now())):
            break
        remaining_calls = identity["budget"]["calls"] - work.state["totals"]["calls"]
        if remaining_calls <= 0:
            break
        if progress_callback:
            progress_callback(index - 1, max(len(targets), 1), f"Refreshing US EOD {symbol}.")
        reserved = min(2, remaining_calls) if continuation else 1
        work.begin(reserved)  # Durable reservation before provider IO.
        error = None
        retry_at = None
        success = False
        used = reserved
        try:
            result = us_port.refresh_symbol(db, symbol=symbol,
                expected_trade_date=computation.expected_trade_date,
                **({"max_external_calls": reserved} if continuation else {}))
            if continuation:
                actual = result.get("external_call_count") if isinstance(result, dict) else None
                if type(actual) is not int or not 0 <= actual <= reserved:
                    raise OwnerOutcomeUnknown("US_EOD_PROVIDER_USAGE_UNKNOWN")
                used = actual
            success = True
            consecutive_errors = 0
        except Exception as exc:
            # Roll back the provider scope before recording the failed attempt.
            # The injected job transaction owner handles the boundary; Shared
            # does not acquire another transaction-ownership occurrence.
            if continuation:
                continuation("rollback", work.state)
            failure = provider_http_failure(exc)
            error = {"symbol": symbol, "message": str(exc)}
            if failure is not None:
                error.update(failure.diagnostic_fields())
            errors.append(error)
            consecutive_errors += 1
            rate_limited = bool(failure and failure.rate_limited)
            retry_after = int(failure.retry_after_seconds or 0) if failure else 0
            if rate_limited or consecutive_errors >= max_consecutive_errors:
                retry_at = utc_now() + timedelta(seconds=max(retry_after, error_backoff_seconds))
        # Persistence errors are deliberately outside the provider handler: an
        # uncertain commit must never become a second failed/finished request.
        attempted += 1
        succeeded += int(success)
        work.state["context"].update(consecutive_errors=consecutive_errors,
            next_retry_at=retry_at.isoformat() if retry_at else None)
        work.state["elapsed"] += monotonic() - tick
        tick = monotonic()
        work.finish(dict(attempted=1, succeeded=int(success), failed=int(not success), calls=used),
            dict(error=error, rate_limited=rate_limited, usage_known=success))
        try:
            work.notify("stage")
            _update_repair_state(db, row, repair_status="rate_limited" if rate_limited else "running",
                repair_provider="yahoo_chart", job_id=job_id, cursor_symbol=symbol,
                attempted_delta=1, succeeded_delta=int(success), failed_delta=int(not success),
                consecutive_error_count=consecutive_errors, next_retry_at=retry_at,
                mark_success=success, detail_update={"last_error": error} if error else None)
        except Exception as exc:
            raise OwnerOutcomeUnknown("US_EOD_COMMIT_UNKNOWN") from exc
        # Charge commit/progress latency as well; no paused wall time is added.
        work.state["elapsed"] += monotonic() - tick
        tick = monotonic()
        work.notify("save")
        work.notify("checkpoint")
        if progress_callback:
            progress_callback(index, max(len(targets), 1), f"Processed {index}/{len(targets)} US EOD symbols.")
        if index < len(targets) and sleep_seconds > 0:
            remaining_seconds = max_runtime_seconds - (work.state["elapsed"] + monotonic() - tick)
            if remaining_seconds <= 0:
                break
            sleep(min(sleep_seconds, remaining_seconds))

    refreshed = compute_eod_coverage(
        db,
        market="US",
        expected_trade_date=computation.expected_trade_date,
        us_port=us_port,
    )
    refreshed_row = persist_eod_coverage(
        db,
        refreshed,
        detail_extra={
            "repair": {
                "attempted_count": attempted,
                "succeeded_count": succeeded,
                "error_count": len(errors),
                "runtime_seconds": round(work.state["elapsed"] + monotonic() - tick, 3),
                "errors": errors[:10],
            }
        },
    )
    if refreshed.status == "healthy":
        repair_status = "complete"
    elif rate_limited:
        repair_status = "rate_limited"
    elif errors and succeeded == 0:
        repair_status = "error"
    else:
        repair_status = "partial"
    next_retry_at = refreshed_row.next_retry_at
    if repair_status == "error" and next_retry_at is None:
        next_retry_at = utc_now() + timedelta(seconds=error_backoff_seconds)
    _update_repair_state(
        db,
        refreshed_row,
        repair_status=repair_status,
        repair_provider="yahoo_chart",
        job_id=job_id,
        consecutive_error_count=0 if refreshed.status == "healthy" else consecutive_errors,
        next_retry_at=None if refreshed.status == "healthy" else next_retry_at,
        mark_success=refreshed.status == "healthy",
    )
    return {
        "status": "completed" if refreshed.status == "healthy" else "partial",
        "postcondition_met": refreshed.status == "healthy",
        "market": "US",
        **_lifecycle_result(refreshed),
        **_result_coverage_counts(refreshed_row),
        "attempted_count": attempted,
        "external_call_count": (work.state["totals"]["calls"]
            if continuation and not errors else None),
        "external_call_budget_used": work.state["totals"]["calls"] if continuation else None,
        "success_count": succeeded,
        "error_count": len(errors),
        "errors": errors[:10],
        "checkpoint": serialize_eod_checkpoint(refreshed_row),
        "message": "US full-market EOD coverage processed a bounded resumable symbol shard.",
        "continuation_required": (
            refreshed.status != "healthy" and not errors
            and attempted > 0 and attempted < len(candidates)
            and refreshed.current_count > work.state["context"]["initial_current"]
        ),
    }


def reconcile_eod_coverage(
    db: Session,
    *,
    market: str,
    repair: bool = True,
    expected_trade_date: date | None = None,
    job_id: int | None = None,
    max_symbols: int = 250,
    max_runtime_seconds: int = 600,
    sleep_seconds: float = 1.0,
    max_consecutive_errors: int = 5,
    error_backoff_seconds: int = 1800,
    progress_callback: ProgressCallback | None = None,
    taiwan_venue_refresher: TaiwanVenueRefresher | None = None,
    taiwan_daily_qualifier: TaiwanDailyQualifier | None = None,
    us_port: USFullMarketEodPort | None = None,
    persist_checkpoint: Callable = persist_eod_coverage,
    priority_symbols: Callable[[], tuple[str, ...]] | None = None,
    continuation=None,
    resume_state=None,
) -> dict[str, Any]:
    started_at = monotonic()
    normalized = normalize_coverage_market(market)
    bounds = eod_reconcile_bounds(normalized)
    bounded_max_symbols = min(
        max(int(max_symbols), 1),
        bounds.max_symbols,
        bounds.max_calls,
    )
    bounded_runtime_seconds = min(
        max(int(max_runtime_seconds), 1),
        bounds.timeout_seconds,
    )
    computation = compute_eod_coverage(
        db,
        market=normalized,
        expected_trade_date=expected_trade_date,
        us_port=us_port,
        taiwan_daily_qualifier=taiwan_daily_qualifier,
        include_published=True,
    )
    identity = None
    if normalized == "US":
        identity = dict(contract=CHECKPOINT_VERSION + "|" + repr(eod_lifecycle_contract("US")),
            date=computation.expected_trade_date.isoformat(),
            release=us_port.expected_trade_date().isoformat(),
            universe=[member.symbol + "|" + member.venue for member in computation.members],
            budget=dict(symbols=bounded_max_symbols, calls=bounded_max_symbols if continuation else bounded_max_symbols * 2,
                runtime=bounded_runtime_seconds, attempts=2),
            options=[repair, sleep_seconds, max_consecutive_errors, error_backoff_seconds])
        # Symbols are the work keys; venue/universe revision is bound separately.
        identity["options"].append(identity["universe"])
        identity["universe"] = [member.symbol for member in computation.members]
        if resume_state is not None:
            OwnerWork("us_eod_symbols", identity, [], resume_state=resume_state)
    row = persist_checkpoint(db, computation)
    if computation.postcondition_met and resume_state is None:
        _update_repair_state(
            db,
            row,
            repair_status="complete",
            repair_provider=row.repair_provider,
            job_id=job_id,
            consecutive_error_count=0,
            next_retry_at=None,
            mark_success=True,
        )
        return {
            "status": "completed",
            "postcondition_met": True,
            "market": normalized,
            **_lifecycle_result(computation),
            **_result_coverage_counts(row),
            "attempted_count": 0,
            "success_count": 0,
            "error_count": 0,
            "checkpoint": serialize_eod_checkpoint(row),
            "message": "EOD collection requirements met. See coverage counts for price availability.",
        }
    if not repair:
        return {
            "status": "partial",
            "postcondition_met": False,
            "market": normalized,
            **_lifecycle_result(computation),
            **_result_coverage_counts(row),
            "attempted_count": 0,
            "success_count": 0,
            "error_count": 0,
            "checkpoint": serialize_eod_checkpoint(row),
            "message": "Coverage checkpoint recomputed without provider repair.",
        }
    decision_now = utc_now()
    next_retry_at = _as_aware_utc(row.next_retry_at)
    if (
        resume_state is None and next_retry_at is not None
        and next_retry_at > decision_now
        and not _release_guard_retry_is_now_eligible(
            row,
            market=normalized,
            expected_trade_date=computation.expected_trade_date,
            now=decision_now,
        )
    ):
        return {
            "status": "partial",
            "postcondition_met": False,
            "market": normalized,
            **_lifecycle_result(computation),
            **_result_coverage_counts(row),
            "attempted_count": 0,
            "success_count": 0,
            "error_count": 0,
            "checkpoint": serialize_eod_checkpoint(row),
            "message": f"Repair deferred until {next_retry_at.isoformat()} after provider backoff.",
        }
    if normalized == "TW":
        eligible, release_retry_at, reason = taiwan_bulk_eod_refresh_window(
            expected_trade_date=computation.expected_trade_date,
            now=decision_now,
        )
        if not eligible:
            _update_repair_state(
                db,
                row,
                repair_status="deferred",
                repair_provider="twse+tpex",
                job_id=job_id,
                next_retry_at=release_retry_at,
                detail_update={
                    "repair": {
                        "phase": "release_guard",
                        "reason": reason,
                    }
                },
            )
            return {
                "status": "partial",
                "postcondition_met": False,
                "market": normalized,
                **_lifecycle_result(computation),
                **_result_coverage_counts(row),
                "attempted_count": 0,
                "success_count": 0,
                "error_count": 0,
                "checkpoint": serialize_eod_checkpoint(row),
                "message": "Taiwan bulk EOD repair deferred until a safe completed-session release window.",
            }
        return _repair_tw_eod(
            db,
            row=row,
            computation=computation,
            job_id=job_id,
            progress_callback=progress_callback,
            error_backoff_seconds=error_backoff_seconds,
            max_calls=bounded_max_symbols,
            deadline=started_at + bounded_runtime_seconds,
            venue_refresher=taiwan_venue_refresher,
            persist_checkpoint=persist_checkpoint,
            taiwan_daily_qualifier=taiwan_daily_qualifier,
            priority_symbols=priority_symbols,
        )
    if us_port is None:
        raise ValueError("US EOD repair requires an injected market-owned port")
    return _repair_us_eod(
        db,
        row=row,
        computation=computation,
        job_id=job_id,
        max_symbols=bounded_max_symbols,
        max_runtime_seconds=bounded_runtime_seconds,
        sleep_seconds=min(max(float(sleep_seconds), 0), 30),
        max_consecutive_errors=min(max(int(max_consecutive_errors), 1), 20),
        error_backoff_seconds=max(int(error_backoff_seconds), 60),
        progress_callback=progress_callback,
        us_port=us_port,
        priority_symbols=priority_symbols,
        continuation=continuation, resume_state=resume_state, identity=identity,
    )
