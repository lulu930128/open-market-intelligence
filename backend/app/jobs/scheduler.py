from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from os import getpid
from threading import Event, Thread, RLock, Lock
from time import monotonic, perf_counter, sleep
from uuid import uuid4
import json
import logging
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.exc import OperationalError

from app.config import PROJECT_ROOT, settings
from app.db.session import SessionLocal
from app.db.models import JobRun
from app.jobs import backfill_tasks, service as job_service
from app.jobs.history_archive import add_history_archive_job
from app.jobs.eod_coverage import enqueue_eod_coverage_reconcile, us_eod_publication_due
from app.jobs.job_types import (
    JP_SCHEDULED_WATCHLIST_RESOURCE_REFRESH_JOB_TYPE,
    KR_SCHEDULED_WATCHLIST_RESOURCE_REFRESH_JOB_TYPE,
    TAIWAN_BROKER_BRANCH_BEHAVIOR_SHADOW_JOB_TYPE,
    TAIWAN_BROKER_BRANCH_MARKET_REFRESH_JOB_TYPE,
    TAIWAN_DERIVATIVES_SCHEDULED_REFRESH_JOB_TYPE,
    TAIWAN_FUTURES_DAILY_REFRESH_JOB_TYPE,
    US_PRIORITY_OHLC_RECONCILE_JOB_TYPE,
    WATCHLIST_RADAR_AUTO_SNAPSHOT_JOB_TYPE,
    WATCHLIST_RADAR_OUTCOME_RECONCILE_JOB_TYPE,
)
from app.jobs.taiwan_fundamental_scheduler import (
    add_taiwan_fundamental_refresh_jobs,
)
from app.jobs.taiwan_index_contract_scheduler import (
    TAIWAN_INDEX_CONTRACT_SLOTS,
    add_taiwan_index_contract_snapshot_jobs,
)
from app.jobs.taiwan_daily_metric_repair import (
    reconcile_taiwan_daily_metric_repairs,
)
from app.jobs.taiwan_quote_contract_scheduler import (
    TAIWAN_QUOTE_CONTRACT_SLOTS,
    add_taiwan_quote_contract_snapshot_jobs,
)
from app.jobs.taiwan_intraday_bar_scheduler import (
    add_taiwan_intraday_bar_jobs,
)
from app.jobs.taiwan_session_close_scheduler import (
    add_taiwan_session_close_jobs,
)
from app.jobs.taiwan_price_map_snapshot_scheduler import add_taiwan_price_map_snapshot_jobs
from app.jobs.candidate_monitor import add_candidate_monitor_job
from app.jobs.position_management import add_position_management_job
from app.jobs.native_portfolio import add_native_portfolio_job
from app.jobs.research_retention import add_research_retention_job
from app.jobs.exit_plan_scheduler import add_exit_plan_job
from app.jobs.us_intraday_materializer_scheduler import (
    add_us_intraday_materializer_jobs,
    require_intraday_publisher_admission,
    us_intraday_materializer_jobs_requested,
)
from app.jobs.us_index_data_repair_gate import (
    enqueue_us_index_data_repair_gate,
)
from app.market.calendar_status import (
    build_jp_calendar_status,
    build_taiwan_calendar_status,
    build_us_calendar_status,
    expected_trade_date_from_calendar,
    is_release_released_from_calendar,
)
from app.market.exchange_calendar_refresh import refresh_exchange_calendars
from app.market.tw_disposition import refresh_taiwan_dispositions
from app.market.tw_corporate_events import (
    backfill_taiwan_corporate_event_history,
    refresh_taiwan_corporate_events,
)
from app.market.broker_branch_market_refresh import (
    get_taiwan_broker_branch_market_coverage,
)
from app.market.broker_branch import expected_broker_branch_trade_date
from app.market.broker_branch_behavior import (
    BROKER_BRANCH_BEHAVIOR_MAX_LOOKBACK_SESSIONS,
    BROKER_BRANCH_BEHAVIOR_METHODOLOGY_V0,
)
from app.market.market_chips import normalize_market_chip_index_ids
from app.market.taiwan_market_state import (
    persist_taiwan_market_minute_state, stage_taiwan_market_minute_state, replay_busy_minute_transaction,
    reconcile_taiwan_market_minutes,
)
from app.market.tw_bar_materialization_transaction import (
    TaiwanBarMaterializationTransaction,
)
from app.market.cross_market.requirements import (
    list_active_cross_market_us_requirement_symbols,
)
from app.market.tw_bar_materializer import materialize_index_minute_candidates
from app.market.tw_daily_reconciliation import TaiwanDailyReconciliationTransaction
from app.market.tw_index_daily_platform import (
    refresh_taiex_official_daily_bar,
    refresh_tpex_completed_derived_daily_bar,
)
from app.market.indices import (
    current_market_summary_phase,
    TAIWAN_INDEX_RECONCILIATION_END_TIME,
    TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS,
    get_market_index_summary,
    is_taiwan_index_live_refresh_window,
    market_index_summary_needs_reconciliation,
    refresh_market_index_summary,
    refresh_market_index_list,
    refresh_current_market_breadth_snapshots,
    refresh_current_market_index_snapshots,
)
from app.market.official_index_platform import (
    read_taiwan_official_index,
    refresh_taiwan_official_index,
)
from app.market.source_health import build_taiwan_source_health
from app.market_data.eod_coverage import eod_reconcile_bounds
from app.pipelines.eod_coverage import expected_eod_trade_date, should_enqueue_eod_reconcile
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE
from app.market.tw_intraday_state import (
    attach_current_market_lineage_to_stock_rows,
    persist_taiwan_intraday_stock_states,
)
from app.market.taiwan_rules import (
    TAIWAN_DATASET_BROKER_BRANCH,
    TAIWAN_DATASET_DAILY_PRICE,
    TAIWAN_DATASET_INSTITUTIONAL_TRADE,
    TAIWAN_DATASET_MARGIN_TRADING,
    TAIWAN_REFRESH_INSTITUTIONAL_TRADE,
    TAIWAN_REFRESH_MARGIN_TRADING,
    expected_daily_price_date,
)
from app.market.trading_calendar import (
    is_taiwan_trading_day,
    taiwan_presentation_session,
)
from app.market.official_index_contract import expected_taiwan_index_close_date
from app.market.tw_daily_freshness import latest_taiwan_daily_date
from app.market.tw_derivatives import (
    DERIVATIVES_RELEASE_TIME,
    DELTA_ARCHIVE_SESSIONS,
    dated_derivatives_sessions,
    DERIVATIVES_MAX_REFRESH_ATTEMPTS,
    DERIVATIVES_PROVIDER_REQUESTS_PER_ATTEMPT,
    DERIVATIVES_RETRY_TIMES,
    expected_taiwan_derivatives_date,
)
from app.market.tw_futures import (
    TAIWAN_FUTURES_DAILY_CHART_BARS,
    TAIWAN_FUTURES_DAILY_RELEASE_TIME,
    TaiwanFuturesFetchError,
    normalize_taiwan_futures_symbols,
    resolve_taiwan_futures_daily_refresh_window,
    taiwan_futures_daily_coverage,
    refresh_taiwan_futures_quotes,
    resolve_taiwan_futures_quote_provider,
)
from app.observability.provider_health import record_provider_event, sync_source_health_snapshots
from app.settings.refresh_execution import resolve_market_refresh_interval_seconds
from app.us_market.corporate_events import (
    USCorporateEventConfigurationError,
    next_earnings_refresh,
    refresh_us_corporate_events,
)
from app.watchlists import radar_automation


logger = logging.getLogger(__name__)
TAIWAN_FUTURES_REGULAR_START = time(8, 40)
TAIWAN_FUTURES_REGULAR_END = time(13, 50)
TAIWAN_FUTURES_AFTER_HOURS_START = time(15, 0)
TAIWAN_FUTURES_AFTER_HOURS_END = time(5, 10)
TAIWAN_REFRESH_CATEGORY_DATASET_KEYS = {
    TAIWAN_REFRESH_INSTITUTIONAL_TRADE: TAIWAN_DATASET_INSTITUTIONAL_TRADE,
    TAIWAN_REFRESH_MARGIN_TRADING: TAIWAN_DATASET_MARGIN_TRADING,
}
_LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT: datetime | None = None
_LAST_TAIWAN_FUTURES_FAILURE_AT: datetime | None = None


def _parse_hour_minute(value: str) -> tuple[int, int]:
    parts = value.split(":", maxsplit=1)

    if len(parts) != 2:
        raise ValueError("Expected HH:MM format.")

    hour = int(parts[0])
    minute = int(parts[1])

    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError("Expected HH:MM within a 24-hour clock.")

    return hour, minute


def _timezone() -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _resolved_taiwan_derivatives_schedule_time() -> time:
    hour, minute = _parse_hour_minute(
        settings.scheduler_taiwan_derivatives_refresh_time
    )
    configured = time(hour, minute)
    if configured < DERIVATIVES_RELEASE_TIME:
        logger.warning(
            "Taiwan derivatives scheduler time %s is before the conservative "
            "TAIFEX release guard %s; using the release guard time.",
            configured.strftime("%H:%M"),
            DERIVATIVES_RELEASE_TIME.strftime("%H:%M"),
        )
        return DERIVATIVES_RELEASE_TIME
    return configured


def _is_taiwan_derivatives_refresh_ready(now: datetime) -> bool:
    local_now = now.astimezone(_timezone()) if now.tzinfo else now.replace(tzinfo=_timezone())
    return (
        is_taiwan_trading_day(local_now.date())
        and local_now.time() >= DERIVATIVES_RELEASE_TIME
    )


def _is_taiwan_futures_live_window(now: datetime) -> bool:
    local_now = now.astimezone(_timezone()) if now.tzinfo else now.replace(tzinfo=_timezone())
    current_date = local_now.date()
    current_time = local_now.time()

    if TAIWAN_FUTURES_REGULAR_START <= current_time <= TAIWAN_FUTURES_REGULAR_END:
        return is_taiwan_trading_day(current_date)

    if current_time >= TAIWAN_FUTURES_AFTER_HOURS_START:
        return is_taiwan_trading_day(current_date)

    if current_time <= TAIWAN_FUTURES_AFTER_HOURS_END:
        previous_date = current_date - timedelta(days=1)
        return is_taiwan_trading_day(previous_date)

    return False


def _should_record_taiwan_futures_success(now: datetime) -> bool:
    global _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT

    interval_seconds = max(
        int(settings.scheduler_taiwan_futures_success_event_interval_seconds),
        0,
    )
    if interval_seconds == 0:
        _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT = now
        return True

    if _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT is None:
        _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT = now
        return True

    if (now - _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT).total_seconds() >= interval_seconds:
        _LAST_TAIWAN_FUTURES_SUCCESS_EVENT_AT = now
        return True

    return False


def _should_attempt_taiwan_futures_refresh(now: datetime) -> bool:
    if _LAST_TAIWAN_FUTURES_FAILURE_AT is None:
        return True

    backoff_seconds = max(
        int(settings.scheduler_taiwan_futures_failure_backoff_seconds),
        0,
    )
    return (now - _LAST_TAIWAN_FUTURES_FAILURE_AT).total_seconds() >= backoff_seconds


def _taiwan_futures_failure_retry_at() -> datetime | None:
    if _LAST_TAIWAN_FUTURES_FAILURE_AT is None:
        return None

    backoff_seconds = max(
        int(settings.scheduler_taiwan_futures_failure_backoff_seconds),
        0,
    )
    return _LAST_TAIWAN_FUTURES_FAILURE_AT + timedelta(seconds=backoff_seconds)


def _record_taiwan_futures_provider_event(
    db,
    *,
    provider: str,
    status: str,
    symbols: list[str],
    message: str | None = None,
    error_message: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        record_provider_event(
            db,
            market="tw",
            provider=provider,
            resource="tw_futures_quote",
            target=",".join(symbols) if symbols else "all",
            status=status,
            event_type="poll",
            message=message,
            error_message=error_message,
            detail=detail,
        )
    except Exception:
        db.rollback()
        logger.warning("Failed to record Taiwan futures provider event.", exc_info=True)


def enqueue_market_daily_refresh(*, allow_non_trading_day: bool = False) -> None:
    categories = [TAIWAN_REFRESH_INSTITUTIONAL_TRADE]
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)

    if not calendar_status.get("is_trading_day") and not allow_non_trading_day:
        logger.info(
            "Skipped scheduled market daily refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    sleep_seconds = resolve_market_refresh_interval_seconds(market="tw")
    include_today = all(
        is_release_released_from_calendar(
            calendar_status,
            market="tw",
            key=TAIWAN_REFRESH_CATEGORY_DATASET_KEYS[category],
        )
        for category in categories
    )
    expected_trade_date = expected_trade_date_from_calendar(
        calendar_status,
        market="tw",
        key=TAIWAN_DATASET_INSTITUTIONAL_TRADE,
    )
    if expected_trade_date is None:
        logger.error(
            "Skipped scheduled market daily refresh because the release calendar did not provide an expected trade date."
        )
        return

    request = {
        "schedule": "market_daily_refresh",
        "run_date": now.date().isoformat(),
        "categories": categories,
        "lookback_days": settings.scheduler_market_refresh_lookback_days,
        "include_today": include_today,
        "expected_trade_date": expected_trade_date,
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_windows": {
            dataset_key: calendar_status.get("release_windows", {}).get(dataset_key)
            for dataset_key in TAIWAN_REFRESH_CATEGORY_DATASET_KEYS.values()
        },
        "sleep_seconds": sleep_seconds,
        "skip_existing": True,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type="scheduler.market_daily_refresh",
            target=(
                expected_trade_date.isoformat()
                if expected_trade_date is not None
                else "market"
            ),
            request=request,
            progress_total=1,
            message="Queued by scheduler.",
            task=backfill_tasks.run_market_daily_metrics_job,
            task_args=(
                None,
                None,
                categories,
                settings.scheduler_market_refresh_lookback_days,
                include_today,
                sleep_seconds,
                True,
                expected_trade_date,
                None,
            ),
        )
        logger.info(
            "Scheduled market daily refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_market_margin_daily_refresh(
    *,
    allow_non_trading_day: bool = False,
) -> None:
    categories = [TAIWAN_REFRESH_MARGIN_TRADING]
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)

    if not calendar_status.get("is_trading_day") and not allow_non_trading_day:
        logger.info(
            "Skipped scheduled market margin daily refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    sleep_seconds = resolve_market_refresh_interval_seconds(market="tw")
    include_today = all(
        is_release_released_from_calendar(
            calendar_status,
            market="tw",
            key=TAIWAN_REFRESH_CATEGORY_DATASET_KEYS[category],
        )
        for category in categories
    )
    expected_trade_date = expected_trade_date_from_calendar(
        calendar_status,
        market="tw",
        key=TAIWAN_DATASET_MARGIN_TRADING,
    )
    if expected_trade_date is None:
        logger.error(
            "Skipped scheduled market margin daily refresh because the release calendar did not provide an expected trade date."
        )
        return

    request = {
        "schedule": "market_margin_daily_refresh",
        "run_date": now.date().isoformat(),
        "categories": categories,
        "lookback_days": settings.scheduler_market_refresh_lookback_days,
        "include_today": include_today,
        "expected_trade_date": expected_trade_date,
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_windows": {
            dataset_key: calendar_status.get("release_windows", {}).get(dataset_key)
            for dataset_key in TAIWAN_REFRESH_CATEGORY_DATASET_KEYS.values()
        },
        "sleep_seconds": sleep_seconds,
        "skip_existing": True,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type="scheduler.market_margin_daily_refresh",
            target=(
                expected_trade_date.isoformat()
                if expected_trade_date is not None
                else "market"
            ),
            request=request,
            progress_total=1,
            message="Queued by scheduler.",
            task=backfill_tasks.run_market_daily_metrics_job,
            task_args=(
                None,
                None,
                categories,
                settings.scheduler_market_refresh_lookback_days,
                include_today,
                sleep_seconds,
                True,
                expected_trade_date,
                None,
            ),
        )
        logger.info(
            "Scheduled market margin daily refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_market_chip_daily_refresh(
    *,
    allow_non_trading_day: bool = False,
) -> None:
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)

    if (
        not calendar_status.get("is_trading_day")
        and not allow_non_trading_day
    ):
        logger.info(
            "Skipped scheduled market chip daily refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    try:
        index_ids = normalize_market_chip_index_ids(
            _split_csv(settings.scheduler_market_chip_refresh_index_ids)
        )
    except ValueError as exc:
        logger.error("Skipped scheduled market chip daily refresh: %s", exc)
        return

    trade_date = expected_trade_date_from_calendar(
        calendar_status,
        market="tw",
        key="market_chip_daily",
    ) or now.date()
    include_today = is_release_released_from_calendar(
        calendar_status,
        market="tw",
        key="market_chip_daily",
    )

    request = {
        "schedule": "market_chip_daily_refresh",
        "run_date": now.date().isoformat(),
        "index_ids": index_ids,
        "trade_date": trade_date,
        "include_today": include_today,
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_window": calendar_status.get("release_windows", {}).get("market_chip_daily"),
        "force": settings.scheduler_market_chip_refresh_force,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type="scheduler.market_chip_daily_refresh",
            target="market-chips",
            request=request,
            progress_total=len(index_ids),
            message="Queued by scheduler.",
            task=backfill_tasks.run_market_chip_daily_refresh_job,
            task_args=(
                index_ids,
                trade_date,
                include_today,
                settings.scheduler_market_chip_refresh_force,
            ),
        )
        logger.info(
            "Scheduled market chip daily refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_market_chip_daily_startup_catchup() -> None:
    enqueue_market_chip_daily_refresh(allow_non_trading_day=True)


def enqueue_market_chip_margin_daily_refresh(
    *,
    allow_non_trading_day: bool = False,
) -> None:
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)

    if not calendar_status.get("is_trading_day") and not allow_non_trading_day:
        logger.info(
            "Skipped scheduled market chip margin daily refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    try:
        index_ids = normalize_market_chip_index_ids(
            _split_csv(settings.scheduler_market_chip_refresh_index_ids)
        )
    except ValueError as exc:
        logger.error("Skipped scheduled market chip margin daily refresh: %s", exc)
        return

    trade_date = expected_trade_date_from_calendar(
        calendar_status,
        market="tw",
        key="market_chip_margin_daily",
    ) or now.date()
    include_today = is_release_released_from_calendar(
        calendar_status,
        market="tw",
        key="market_chip_margin_daily",
    )

    request = {
        "schedule": "market_chip_margin_daily_refresh",
        "run_date": now.date().isoformat(),
        "index_ids": index_ids,
        "trade_date": trade_date,
        "include_today": include_today,
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_window": calendar_status.get("release_windows", {}).get(
            "market_chip_margin_daily"
        ),
        "force": settings.scheduler_market_chip_refresh_force,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type="scheduler.market_chip_margin_daily_refresh",
            target="market-chips",
            request=request,
            progress_total=len(index_ids),
            message="Queued by scheduler.",
            task=backfill_tasks.run_market_chip_daily_refresh_job,
            task_args=(
                index_ids,
                trade_date,
                include_today,
                settings.scheduler_market_chip_refresh_force,
            ),
        )
        logger.info(
            "Scheduled market chip margin daily refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_market_chip_margin_daily_startup_catchup() -> None:
    enqueue_market_chip_margin_daily_refresh(allow_non_trading_day=True)


def enqueue_us_market_daily_refresh() -> None:
    now = datetime.now(_timezone())
    calendar_status = build_us_calendar_status(now=now)

    if not calendar_status.get("is_trading_day"):
        logger.info(
            "Skipped scheduled US market daily refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    sleep_seconds = resolve_market_refresh_interval_seconds(market="us")
    request = {
        "schedule": "us_market_daily_refresh",
        "run_date": now.date().isoformat(),
        "market_date": calendar_status.get("date"),
        "expected_trade_date": expected_trade_date_from_calendar(
            calendar_status,
            market="us",
            key="us_daily_price",
        ),
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_window": calendar_status.get("release_windows", {}).get("us_daily_price"),
        "group_id": None,
        "include_children": True,
        "enabled_only": True,
        "outputsize": settings.scheduler_us_market_refresh_outputsize,
        "adjusted": settings.scheduler_us_market_refresh_adjusted,
        "sleep_seconds": sleep_seconds,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type="scheduler.us_market_daily_refresh",
            target="all",
            request=request,
            progress_total=1,
            message="Queued by scheduler.",
            task=backfill_tasks.run_us_watchlist_daily_refresh_job,
            task_args=(
                None,
                True,
                True,
                settings.scheduler_us_market_refresh_outputsize,
                settings.scheduler_us_market_refresh_adjusted,
                sleep_seconds,
            ),
        )
        logger.info(
            "Scheduled US market daily refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_jp_market_watchlist_resource_refresh() -> None:
    now = datetime.now(_timezone())
    calendar_status = build_jp_calendar_status(now=now)

    if not calendar_status.get("is_trading_day"):
        logger.info(
            "Skipped scheduled JP market refresh because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    sleep_seconds = resolve_market_refresh_interval_seconds(market="jp")
    request = {
        "schedule": "jp_market_watchlist_resource_refresh",
        "run_date": now.date().isoformat(),
        "market_date": calendar_status.get("date"),
        "expected_trade_date": expected_trade_date_from_calendar(
            calendar_status,
            market="jp",
            key="jp_daily_price",
        ),
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_window": calendar_status.get("release_windows", {}).get(
            "jp_daily_price"
        ),
        "group_id": None,
        "include_children": True,
        "enabled_only": True,
        "include_daily": True,
        "include_fundamentals": settings.scheduler_jp_market_refresh_include_fundamentals,
        "outputsize": settings.scheduler_jp_market_refresh_outputsize,
        "provider": settings.scheduler_jp_market_refresh_provider,
        "sleep_seconds": sleep_seconds,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type=JP_SCHEDULED_WATCHLIST_RESOURCE_REFRESH_JOB_TYPE,
            target="all",
            request=request,
            progress_total=1,
            message="Queued by scheduler.",
            task=backfill_tasks.run_jp_watchlist_resource_refresh_job,
            task_args=(
                None,
                True,
                True,
                True,
                settings.scheduler_jp_market_refresh_include_fundamentals,
                settings.scheduler_jp_market_refresh_outputsize,
                settings.scheduler_jp_market_refresh_provider,
                sleep_seconds,
            ),
        )
        logger.info(
            "Scheduled JP market watchlist resource refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def enqueue_kr_market_watchlist_resource_refresh() -> None:
    now = datetime.now(_timezone())
    sleep_seconds = resolve_market_refresh_interval_seconds(market="kr")
    request = {
        "schedule": "kr_market_watchlist_resource_refresh",
        "run_date": now.date().isoformat(),
        "group_id": None,
        "include_children": True,
        "enabled_only": True,
        "include_daily": True,
        "include_investors": settings.scheduler_kr_market_refresh_include_investors,
        "include_fundamentals": settings.scheduler_kr_market_refresh_include_fundamentals,
        "outputsize": settings.scheduler_kr_market_refresh_outputsize,
        "provider": settings.scheduler_kr_market_refresh_provider,
        "sleep_seconds": sleep_seconds,
    }
    db = SessionLocal()

    try:
        job, created = job_service.enqueue_job(
            db=db,
            job_type=KR_SCHEDULED_WATCHLIST_RESOURCE_REFRESH_JOB_TYPE,
            target="all",
            request=request,
            progress_total=1,
            message="Queued by scheduler.",
            task=backfill_tasks.run_kr_watchlist_resource_refresh_job,
            task_args=(
                None,
                True,
                True,
                True,
                settings.scheduler_kr_market_refresh_include_investors,
                settings.scheduler_kr_market_refresh_include_fundamentals,
                settings.scheduler_kr_market_refresh_outputsize,
                settings.scheduler_kr_market_refresh_provider,
                sleep_seconds,
                None,
            ),
        )
        logger.info(
            "Scheduled KR market watchlist resource refresh %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def collect_taiwan_futures_quotes() -> None:
    global _LAST_TAIWAN_FUTURES_FAILURE_AT

    now = datetime.now(_timezone())

    if not _is_taiwan_futures_live_window(now):
        logger.debug(
            "Skipped Taiwan futures quote collector outside live window now=%s.",
            now.isoformat(),
        )
        return

    if not _should_attempt_taiwan_futures_refresh(now):
        retry_at = _taiwan_futures_failure_retry_at()
        logger.debug(
            "Skipped Taiwan futures quote collector during provider failure backoff retry_at=%s.",
            retry_at.isoformat() if retry_at else None,
        )
        return

    symbols = _split_csv(settings.scheduler_taiwan_futures_symbols)
    if not symbols:
        logger.warning("Skipped Taiwan futures quote collector because no symbols are configured.")
        return

    provider = settings.taiwan_futures_quote_provider
    db = SessionLocal()

    try:
        provider = resolve_taiwan_futures_quote_provider(provider)
        rows = refresh_taiwan_futures_quotes(
            db=db,
            symbols=symbols,
            session=settings.scheduler_taiwan_futures_session,
            active_only=True,
            provider=provider,
        )
        _LAST_TAIWAN_FUTURES_FAILURE_AT = None
        if _should_record_taiwan_futures_success(now):
            _record_taiwan_futures_provider_event(
                db,
                provider=provider,
                status="success",
                symbols=symbols,
                message=f"Taiwan futures quote collector refreshed {len(rows)} active quote(s).",
                detail={
                    "symbols": symbols,
                    "session": settings.scheduler_taiwan_futures_session,
                    "provider": provider,
                    "row_count": len(rows),
                },
            )
        logger.info(
            "Taiwan futures quote collector refreshed %s active quote(s) symbols=%s.",
            len(rows),
            ",".join(symbols),
        )
    except (TaiwanFuturesFetchError, ValueError) as exc:
        db.rollback()
        _LAST_TAIWAN_FUTURES_FAILURE_AT = now
        retry_at = _taiwan_futures_failure_retry_at()
        _record_taiwan_futures_provider_event(
            db,
            provider=provider,
            status="error",
            symbols=symbols,
            error_message=str(exc),
            detail={
                "symbols": symbols,
                "session": settings.scheduler_taiwan_futures_session,
                "provider": provider,
                "retry_at": retry_at.isoformat() if retry_at else None,
            },
        )
        logger.warning(
            "Taiwan futures quote collector failed; retry_at=%s: %s",
            retry_at.isoformat() if retry_at else None,
            exc,
        )
    finally:
        db.close()


def enqueue_taiwan_futures_daily_refresh() -> int | None:
    """Catch up the existing daily chart scope independently of the quote session."""
    now = datetime.now(_timezone())
    symbols = normalize_taiwan_futures_symbols(settings.scheduler_taiwan_futures_symbols)
    target = "/".join(sorted(symbols))
    window = resolve_taiwan_futures_daily_refresh_window(lookback_days=None, now=now)
    expected = window["latest_released_trade_date"]
    with SessionLocal() as db:
        if job_service.find_active_job_by_target(db, TAIWAN_FUTURES_DAILY_REFRESH_JOB_TYPE, target):
            return None
        coverage = taiwan_futures_daily_coverage(
            db, symbols=symbols, start=window["effective_start_date"], end=expected)
        if coverage["postcondition_met"] or job_service.job_admission_closed():
            return None
        job, _ = job_service.enqueue_job(
            db=db, job_type=TAIWAN_FUTURES_DAILY_REFRESH_JOB_TYPE, target=target, dedupe_by_target=True,
            request={"schedule": "taiwan_futures_daily", "symbols": symbols, "expected_trade_date": str(expected),
                     "bars": TAIWAN_FUTURES_DAILY_CHART_BARS, "provider": "taifex"},
            progress_total=coverage["expected_count"], task=backfill_tasks.run_taiwan_futures_daily_job,
            task_args=(expected, symbols), reuse_success_within_seconds=0,
            message="Reconcile missing released TAIFEX daily contracts.")
        return job.id


def _add_taiwan_futures_collector_job(scheduler: Any) -> bool:
    if not settings.enable_taiwan_futures_scheduler:
        return False

    interval_seconds = max(int(settings.scheduler_taiwan_futures_interval_seconds), 10)
    daily = TAIWAN_FUTURES_DAILY_RELEASE_TIME
    scheduler.add_job(enqueue_taiwan_futures_daily_refresh, trigger="cron",
                      hour=daily.hour, minute=daily.minute, id="taiwan_futures_daily_release",
                      replace_existing=True, coalesce=True, max_instances=1)
    scheduler.add_job(enqueue_taiwan_futures_daily_refresh, trigger="interval",
                      minutes=_taifex_reconcile_minutes(), next_run_time=datetime.now(_timezone()),
                      id="taiwan_futures_daily_reconcile", replace_existing=True, coalesce=True, max_instances=1)
    scheduler.add_job(
        collect_taiwan_futures_quotes,
        trigger="interval",
        seconds=interval_seconds,
        id="taiwan_futures_quote_collector",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def _pending_derivatives_day(db, latest: date, *, reconcile: bool) -> date | None:
    from app.market.trading_calendar import previous_taiwan_trading_day
    days = [latest]
    if reconcile:
        for _ in range(DELTA_ARCHIVE_SESSIONS - 1):
            days.append(previous_taiwan_trading_day(days[-1], include_value=False))
    covered = dated_derivatives_sessions(db, days)
    pending = [day for day in days if day not in covered]
    if not reconcile or not pending:
        return pending[0] if pending else None
    # A delayed latest file must not starve another date about to leave
    # the archive. Prefer unattempted, then rotate by actual JobRun id.
    attempts = {}
    for job_id, raw in db.query(JobRun.id, JobRun.request_json).filter(
            JobRun.job_type == TAIWAN_DERIVATIVES_SCHEDULED_REFRESH_JOB_TYPE,
            JobRun.created_at >= datetime.combine(days[-1], time.min, tzinfo=_timezone())).order_by(JobRun.id.desc()):
        request = json.loads(raw or "{}")
        if request.get("transport") == "dated_files":
            attempts.setdefault(request.get("expected_trade_date"), job_id)
    return min(pending, key=lambda d: (attempts.get(str(d), 0), d != latest, d))


def enqueue_taiwan_derivatives_refresh(*, scheduled_attempt: int = 1, reconcile: bool = False) -> int | None:
    now = datetime.now(_timezone())
    if not reconcile and not _is_taiwan_derivatives_refresh_ready(now):
        logger.info(
            "Skipped scheduled TAIFEX derivatives refresh before the official "
            "release window or on a non-trading day now=%s release_time=%s.",
            now.isoformat(),
            DERIVATIVES_RELEASE_TIME.strftime("%H:%M"),
        )
        return

    latest = expected_taiwan_derivatives_date(now=now)
    db = SessionLocal()
    try:
        if job_service.find_active_job_by_target(db, TAIWAN_DERIVATIVES_SCHEDULED_REFRESH_JOB_TYPE, "TXF/TXO"):
            return None
        expected_trade_date = _pending_derivatives_day(db, latest, reconcile=reconcile)
        if expected_trade_date is None or job_service.job_admission_closed():
            return None
        return _enqueue_derivatives_day(db, expected_trade_date, now, scheduled_attempt)
    finally:
        db.close()


def _enqueue_derivatives_day(db, expected_trade_date, now, scheduled_attempt=1):
    bounded_attempt = min(
        max(int(scheduled_attempt), 1),
        DERIVATIVES_MAX_REFRESH_ATTEMPTS,
    )
    request = {
        "schedule": "taiwan_derivatives_refresh",
        "run_date": now.date().isoformat(),
        "expected_trade_date": expected_trade_date.isoformat(),
        "release_time": DERIVATIVES_RELEASE_TIME.strftime("%H:%M"),
        "provider": "taifex",
        "transport": "dated_files",
        "retry_policy": {
            "attempt_schedule": [
                DERIVATIVES_RELEASE_TIME.strftime("%H:%M"),
                *(value.strftime("%H:%M") for value in DERIVATIVES_RETRY_TIMES),
            ],
            "max_attempts": DERIVATIVES_MAX_REFRESH_ATTEMPTS,
            "cooldown": "schedule_controlled",
            "provider_requests_per_attempt": DERIVATIVES_PROVIDER_REQUESTS_PER_ATTEMPT,
            "provider_request_budget": (
                DERIVATIVES_MAX_REFRESH_ATTEMPTS
                * DERIVATIVES_PROVIDER_REQUESTS_PER_ATTEMPT
            ),
            "budget_scope": "scheduled_release_attempts",
            "next_action": "reconcile_dated_files",
        },
        "provider_request_limit": DERIVATIVES_PROVIDER_REQUESTS_PER_ATTEMPT,
    }
    job, created = job_service.enqueue_job(
        db=db,
        job_type=TAIWAN_DERIVATIVES_SCHEDULED_REFRESH_JOB_TYPE, dedupe_by_target=True,
        target="TXF/TXO",
        request=request,
        progress_total=5,
        message=(
            "Queued by scheduler after the TAIFEX post-close release guard "
            f"(bounded attempt {bounded_attempt}/"
            f"{DERIVATIVES_MAX_REFRESH_ATTEMPTS})."
        ),
        task=backfill_tasks.run_taiwan_derivatives_refresh_job,
        task_args=(expected_trade_date,),
        reuse_success_within_seconds=0,
    )
    logger.info(
        "Scheduled TAIFEX derivatives refresh created=%s job_id=%s "
        "expected_trade_date=%s scheduled_attempt=%s/%s.",
        created,
        job.id,
        expected_trade_date.isoformat(),
        bounded_attempt,
        DERIVATIVES_MAX_REFRESH_ATTEMPTS,
    )
    return job.id


def _taifex_reconcile_minutes() -> int:
    return (DERIVATIVES_RETRY_TIMES[0].hour * 60 + DERIVATIVES_RETRY_TIMES[0].minute
            - DERIVATIVES_RELEASE_TIME.hour * 60 - DERIVATIVES_RELEASE_TIME.minute)


def _add_taiwan_derivatives_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_taiwan_derivatives_scheduler:
        return False

    schedule_time = _resolved_taiwan_derivatives_schedule_time()
    retry_times = tuple(
        value for value in DERIVATIVES_RETRY_TIMES if value > schedule_time
    )
    schedule_times = (schedule_time, *retry_times)
    for attempt, attempt_time in enumerate(schedule_times, start=1):
        scheduler.add_job(
            enqueue_taiwan_derivatives_refresh,
            trigger="cron",
            day_of_week=settings.scheduler_taiwan_derivatives_refresh_day_of_week,
            hour=attempt_time.hour,
            minute=attempt_time.minute,
            id=(
                "taiwan_derivatives_refresh"
                if attempt == 1
                else f"taiwan_derivatives_refresh_retry_{attempt}"
            ),
            kwargs={"scheduled_attempt": attempt},
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
    # Startup plus the existing publication-check cadence. Only missing
    # dated scopes consume provider calls, including weekends after downtime.
    scheduler.add_job(
        enqueue_taiwan_derivatives_refresh, trigger="interval",
        minutes=_taifex_reconcile_minutes(),
        next_run_time=datetime.now(_timezone()), id="taiwan_derivatives_reconcile",
        kwargs={"reconcile": True}, replace_existing=True, coalesce=True, max_instances=1,
    )
    return True


def enqueue_taiwan_broker_branch_market_refresh() -> None:
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)
    release_window = calendar_status.get("release_windows", {}).get(
        TAIWAN_DATASET_BROKER_BRANCH
    )

    expected_trade_date = (
        expected_trade_date_from_calendar(
            calendar_status,
            market="tw",
            key=TAIWAN_DATASET_BROKER_BRANCH,
        )
        or now.date()
    )
    current_date_release_ready = (
        calendar_status.get("is_trading_day")
        and is_release_released_from_calendar(
            calendar_status,
            market="tw",
            key=TAIWAN_DATASET_BROKER_BRANCH,
        )
    )
    if expected_trade_date >= now.date() and not current_date_release_ready:
        logger.info(
            "Skipped Taiwan all-market broker-branch refresh before the current "
            "trade-date release date=%s phase=%s reason=%s window=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
            release_window,
        )
        return

    if expected_trade_date > now.date():
        logger.warning(
            "Skipped Taiwan all-market broker-branch refresh because calendar "
            "returned a future expected date=%s now=%s.",
            expected_trade_date,
            now.date(),
        )
        return

    if expected_trade_date < now.date():
        logger.info(
            "Running Taiwan all-market broker-branch catch-up date=%s now=%s.",
            expected_trade_date,
            now.date(),
        )

    sleep_seconds = max(
        float(settings.scheduler_tw_broker_branch_sleep_seconds),
        0.0,
    )
    max_stocks = max(int(settings.scheduler_tw_broker_branch_max_stocks), 1)
    max_runtime_seconds = max(
        int(settings.scheduler_tw_broker_branch_max_runtime_seconds),
        1,
    )
    db = SessionLocal()
    try:
        coverage = get_taiwan_broker_branch_market_coverage(
            db,
            trade_date=expected_trade_date,
            plan_acquisition=True,
        )
        if coverage["complete"] or coverage.get("acquisition_complete"):
            logger.info(
                "No broker-branch acquisition due date=%s covered=%s expected=%s "
                "acquired_without_rows=%s no_trade=%s suspended=%s.",
                expected_trade_date,
                coverage["covered_count"],
                coverage["expected_count"],
                coverage.get("acquired_without_rows_count", 0),
                coverage.get("no_trade_count", 0),
                coverage.get("suspended_count", 0),
            )
            return

        request = {
            "schedule": "tw_broker_branch_market_refresh",
            "collection_mode": (
                "current_release"
                if expected_trade_date == now.date()
                else "startup_catchup"
            ),
            "run_date": now.date().isoformat(),
            "expected_trade_date": expected_trade_date.isoformat(),
            "markets": ["TWSE", "TPEX"],
            "instrument_type": "stock",
            "provider": "nstock",
            "provider_request_limit": max_stocks + 1,
            "max_stocks": max_stocks,
            "sleep_seconds": sleep_seconds,
            "max_runtime_seconds": max_runtime_seconds,
            "calendar_phase": calendar_status.get("phase"),
            "calendar_release_window": release_window,
        }
        progress_total = max(
            min(int(coverage.get("acquisition_remaining_count", coverage["missing_count"])), max_stocks),
            1,
        )
        job, created = job_service.enqueue_job(
            db=db,
            job_type=TAIWAN_BROKER_BRANCH_MARKET_REFRESH_JOB_TYPE,
            target=expected_trade_date.isoformat(),
            request=request,
            progress_total=progress_total,
            message="Queued by scheduler for Taiwan all-market broker-branch collection.",
            task=backfill_tasks.run_taiwan_broker_branch_market_refresh_job,
            task_args=(
                expected_trade_date,
                sleep_seconds,
                max_stocks,
                max_runtime_seconds,
            ),
        )
        logger.info(
            "Taiwan all-market broker-branch refresh %s job_id=%s date=%s "
            "covered=%s expected=%s missing=%s.",
            "queued" if created else "deduped",
            job.id,
            expected_trade_date,
            coverage["covered_count"],
            coverage["expected_count"],
            coverage["missing_count"],
        )
    finally:
        db.close()


def reconcile_taiwan_broker_branch_market_refresh() -> None:
    now = datetime.now(_timezone())
    if now.weekday() >= 5:
        return
    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_broker_branch_refresh_time
    )
    end_hour, end_minute = _parse_hour_minute(
        settings.scheduler_tw_broker_branch_reconcile_until
    )
    if (now.hour, now.minute) < (hour, minute):
        return
    if (now.hour, now.minute) > (end_hour, end_minute):
        return

    enqueue_taiwan_broker_branch_market_refresh()


def _add_taiwan_broker_branch_market_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_tw_broker_branch_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_broker_branch_refresh_time
    )
    scheduler.add_job(
        enqueue_taiwan_broker_branch_market_refresh,
        trigger="cron",
        day_of_week=settings.scheduler_tw_broker_branch_refresh_day_of_week,
        hour=hour,
        minute=minute,
        id="tw_broker_branch_market_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        reconcile_taiwan_broker_branch_market_refresh,
        trigger="interval",
        minutes=max(
            int(settings.scheduler_tw_broker_branch_reconcile_interval_minutes),
            5,
        ),
        id="tw_broker_branch_market_refresh_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    scheduler.add_job(
        enqueue_taiwan_broker_branch_market_refresh,
        trigger="date",
        run_date=datetime.now(_timezone()),
        id="tw_broker_branch_market_refresh_startup_catchup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def enqueue_taiwan_broker_branch_behavior_shadow() -> None:
    now = datetime.now(_timezone())
    as_of_trade_date = expected_broker_branch_trade_date(now=now)
    lookback_sessions = max(
        2,
        min(
            int(
                settings.scheduler_tw_broker_branch_behavior_lookback_sessions
            ),
            BROKER_BRANCH_BEHAVIOR_MAX_LOOKBACK_SESSIONS,
        ),
    )
    db = SessionLocal()
    try:
        coverage = get_taiwan_broker_branch_market_coverage(
            db,
            trade_date=as_of_trade_date,
        )
        expected_count = int(coverage.get("expected_count") or 0)
        covered_count = int(coverage.get("covered_count") or 0)
        coverage_ratio = (
            covered_count / expected_count if expected_count > 0 else 0.0
        )
        if coverage_ratio < 0.95:
            logger.info(
                "Skipped broker-branch shadow behavior date=%s because raw "
                "coverage is below 95%% covered=%s expected=%s ratio=%.4f.",
                as_of_trade_date,
                covered_count,
                expected_count,
                coverage_ratio,
            )
            return

        request = {
            "schedule": "tw_broker_branch_behavior_shadow",
            "mode": "shadow",
            "advertised": False,
            "decision_usable": False,
            "as_of_trade_date": as_of_trade_date.isoformat(),
            "lookback_sessions": lookback_sessions,
            "methodology_version": BROKER_BRANCH_BEHAVIOR_METHODOLOGY_V0,
            "raw_coverage": {
                "covered_count": covered_count,
                "expected_count": expected_count,
                "coverage_ratio": coverage_ratio,
            },
            "external_fetches": 0,
        }
        target = (
            f"{as_of_trade_date.isoformat()}|"
            f"{BROKER_BRANCH_BEHAVIOR_METHODOLOGY_V0}"
        )
        job, created = job_service.enqueue_job(
            db=db,
            job_type=TAIWAN_BROKER_BRANCH_BEHAVIOR_SHADOW_JOB_TYPE,
            target=target,
            request=request,
            progress_total=1,
            message="Queued broker-branch shadow behavior materialization.",
            task=backfill_tasks.run_taiwan_broker_branch_behavior_shadow_job,
            task_args=(
                as_of_trade_date,
                lookback_sessions,
                BROKER_BRANCH_BEHAVIOR_METHODOLOGY_V0,
            ),
            reuse_success_within_seconds=86400,
        )
        logger.info(
            "Broker-branch shadow behavior %s job_id=%s date=%s "
            "coverage=%s/%s.",
            "queued" if created else "deduped",
            job.id,
            as_of_trade_date,
            covered_count,
            expected_count,
        )
    finally:
        db.close()


def _add_taiwan_broker_branch_behavior_shadow_job(scheduler: Any) -> bool:
    if not settings.enable_tw_broker_branch_behavior_shadow_scheduler:
        return False
    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_broker_branch_behavior_shadow_time
    )
    scheduler.add_job(
        enqueue_taiwan_broker_branch_behavior_shadow,
        trigger="cron",
        day_of_week=settings.scheduler_tw_broker_branch_refresh_day_of_week,
        hour=hour,
        minute=minute,
        id="tw_broker_branch_behavior_shadow",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def enqueue_taiwan_stock_detail_daily_startup_catchup() -> None:
    enqueue_market_daily_refresh(allow_non_trading_day=True)
    enqueue_market_margin_daily_refresh(allow_non_trading_day=True)


def _add_taiwan_stock_detail_daily_refresh_jobs(scheduler: Any) -> bool:
    if not settings.enable_tw_stock_detail_scheduler:
        return False

    institutional_hour, institutional_minute = _parse_hour_minute(
        settings.scheduler_tw_institutional_refresh_time
    )
    margin_hour, margin_minute = _parse_hour_minute(
        settings.scheduler_tw_margin_refresh_time
    )
    scheduler.add_job(
        enqueue_market_daily_refresh,
        trigger="cron",
        day_of_week="mon-fri",
        hour=institutional_hour,
        minute=institutional_minute,
        id="tw_stock_detail_institutional_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        enqueue_market_margin_daily_refresh,
        trigger="cron",
        day_of_week="mon-fri",
        hour=margin_hour,
        minute=margin_minute,
        id="tw_stock_detail_margin_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        enqueue_taiwan_stock_detail_daily_startup_catchup,
        trigger="date",
        run_date=datetime.now(_timezone()) + timedelta(seconds=3),
        id="tw_stock_detail_daily_startup_catchup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def reconcile_taiwan_daily_metric_repair_jobs(*, trigger: str = "interval") -> None:
    db = SessionLocal()
    try:
        result = reconcile_taiwan_daily_metric_repairs(db, trigger=trigger)
        logger.info(
            "Taiwan daily-metric repair reconciliation completed trigger=%s queued=%s decisions=%s.",
            trigger,
            result.get("queued_count"),
            len(result.get("decisions") or []),
        )
    except Exception:
        db.rollback()
        logger.exception("Taiwan daily-metric repair reconciliation failed.")
    finally:
        db.close()


def reconcile_taiwan_daily_metric_repairs_startup() -> None:
    reconcile_taiwan_daily_metric_repair_jobs(trigger="startup")


def _add_taiwan_daily_metric_repair_jobs(scheduler: Any) -> bool:
    if not settings.enable_market_daily_repair_scheduler or not (
        settings.enable_scheduler or settings.enable_tw_stock_detail_scheduler
    ):
        return False

    interval_minutes = max(
        int(settings.scheduler_market_daily_repair_interval_minutes),
        5,
    )
    current = datetime.now(_timezone())
    scheduler.add_job(
        reconcile_taiwan_daily_metric_repair_jobs,
        trigger="interval",
        minutes=interval_minutes,
        id="taiwan_daily_metric_repair_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=current + timedelta(minutes=interval_minutes),
    )
    scheduler.add_job(
        reconcile_taiwan_daily_metric_repairs_startup,
        trigger="date",
        run_date=current + timedelta(seconds=6),
        id="taiwan_daily_metric_repair_startup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def _begin_taiwan_summary_timing(db, lane, started_at, started):
    trace = {"run_id": uuid4().hex, "pid": getpid(), "lane": lane,
             "started_at": started_at.isoformat(), "status": "error",
             "phases": {}, "counts": {}, "_started": started}
    db.info["tw_summary_phase_timing"] = trace
    logger.debug("Taiwan summary invocation started run_id=%s pid=%s lane=%s started_at=%s",
                 trace["run_id"], trace["pid"], lane, trace["started_at"])
    return trace


def _minute_publication_logger():
    # The owned server configures stderr after importing this module and sets
    # Uvicorn's parent logger to WARNING. Keep fast successes in the same log.
    event_logger = logging.getLogger("uvicorn.error.omi.tw_market_minute")
    event_logger.setLevel(logging.INFO)
    return event_logger


def _log_taiwan_summary_timing(db, trace):
    trace["wall_ms"] = round((monotonic() - trace.pop("_started")) * 1000, 3)
    trace["finished_at"] = datetime.now(_timezone()).isoformat()
    trace.pop("phase", None)
    db.info.pop("tw_summary_phase_timing", None)
    # One record per invocation lets operators verify consecutive natural ticks.
    level = logging.WARNING if trace["status"] == "error" or trace["wall_ms"] >= 5000 else logging.INFO
    _minute_publication_logger().log(level, "Taiwan summary invocation timing=%s", json.dumps(trace, separators=(",", ":")))


def _schedule_intraday_turnover_history(db, *, observed_at):
    from app.market.taiwan_market_state import read_taiwan_market_volume_state

    # Historical acquisition obtains the full day for both indices. Let the
    # existing worker finish before assessing the next minute's requirements.
    session_day = observed_at.astimezone(_timezone()).date()
    active = db.query(JobRun.id).filter(
        JobRun.job_type == "market.index_summary_refresh",
        JobRun.target.like(f"tw_volume_history:{session_day}:%"),
        JobRun.status.in_(("queued", "running", "paused")),
    ).first()
    if active:
        return {"status": "in_progress", "job_id": active.id}
    state = read_taiwan_market_volume_state(db, requested_at=observed_at)
    history = state["baseline_diagnostics"].get("historical_acquisition")
    if not history:
        return {"status": "no_history_due", "comparison_minute": state.get("comparison_minute")}
    db.rollback()  # Release the read snapshot before normal JobRun admission.
    return backfill_tasks.admit_taiwan_volume_replay(
        db, replay=None, history=history, external_budget=history["required_external_calls"])


def collect_taiwan_market_index_summary() -> None:
    now = datetime.now(_timezone())
    if not is_taiwan_index_live_refresh_window(now):
        return
    started = monotonic()
    db = SessionLocal()
    timing = _begin_taiwan_summary_timing(db, "index", now, started)
    try:
        with current_market_summary_phase(db, "current_refresh"):
            payload = refresh_current_market_index_snapshots(db=db)
        observed_at = datetime.now(_timezone())
        with current_market_summary_phase(db, "minute_state_persist"):
            persistence = persist_taiwan_market_minute_state(
                db,
                payload=payload,
                finalized=False,
                now=observed_at,
            )
        timing["counts"]["minute_rows"] = persistence.get("inserted_count", 0) + persistence.get("updated_count", 0)
        trade_date = taiwan_presentation_session(now)["trade_date"]
        materialized_count = 0
        for index_id in ("TAIEX", "TPEX"):
            with current_market_summary_phase(db, f"candidate_build_{index_id}"):
                batch = materialize_index_minute_candidates(
                    db,
                    index_id=index_id,
                    trade_date=trade_date,
                    as_of=observed_at,
                )
            timing["counts"][index_id] = {
                "candidates": len(batch.candidates),
                "distinct_bar_keys": len({(c.observation.lineage.provider,
                    c.observation.instrument.symbol, c.observation.interval, c.observation.start_at)
                    for c in batch.candidates}),
            }
            if not batch.candidates:
                continue
            with current_market_summary_phase(db, f"candidate_persist_{index_id}"):
                summary = TaiwanBarMaterializationTransaction(
                    db
                ).persist_materialized_bars(batch.candidates)
            timing["counts"][index_id].update(written=summary.observations_written,
                unchanged=summary.observations_unchanged)
            materialized_count += (
                summary.observations_written + summary.observations_unchanged
            )
        from app.market.tw_index_volume_history import refresh_intraday_index_amounts
        with current_market_summary_phase(db, "completed_index_turnover"):
            turnover = refresh_intraday_index_amounts(db, as_of=datetime.now(_timezone()))
            timing["counts"]["completed_index_turnover"] = turnover
        if turnover["status"] in {"completed", "partial"}:
            with current_market_summary_phase(db, "historical_turnover_demand"):
                timing["counts"]["historical_turnover"] = _schedule_intraday_turnover_history(db, observed_at=datetime.now(_timezone()))
        timing["counts"]["indices"] = len(payload.get("indices") or [])
        timing["minute_publication"] = {key: persistence[key] for key in (
            "outcome", "unchanged_count", "write_admission_ms", "stage_ms", "commit_ms") if key in persistence}
        timing["status"] = "partial" if persistence.get("outcome") in {"no_eligible_evidence", "partial"} else "success"
        logger.debug(
            "Taiwan market index summary cache refreshed as_of=%s indices=%s "
            "minute_rows=%s base_1m_candidates=%s.",
            payload.get("as_of"),
            len(payload.get("indices") or []),
            persistence.get("inserted_count", 0) + persistence.get("updated_count", 0),
            materialized_count,
        )
    except Exception:
        db.rollback()
        logger.exception("Taiwan market index summary cache refresh failed.")
        raise
    finally:
        try:
            with current_market_summary_phase(db, "session_close"):
                db.close()
        finally:
            _log_taiwan_summary_timing(db, timing)


def collect_taiwan_market_breadth_summary(venue: str | None = None) -> None:
    now = datetime.now(_timezone())
    if not is_taiwan_index_live_refresh_window(now):
        return
    started = monotonic()
    db = SessionLocal()
    timing = _begin_taiwan_summary_timing(db, "breadth", now, started)
    try:
        with current_market_summary_phase(db, "current_refresh"):
            payload = refresh_current_market_breadth_snapshots(db=db, **({"venue": venue} if venue else {}))
        if venue is not None:
            # Only this venue's receipt belongs to this publication.
            payload = {**payload, "indices": [row for row in payload.get("indices", ())
                                              if row.get("market") == venue]}
        # Sequential venue IO can take most of a cadence. Derived freshness
        # must use completion time, never the pre-acquisition scheduler tick.
        observed_at = datetime.now(_timezone())
        stock_rows = attach_current_market_lineage_to_stock_rows(summary=payload, db=db)

        def publish_acquisition():
            with current_market_summary_phase(db, "minute_state_persist"):
                persistence = stage_taiwan_market_minute_state(
                    db,
                    payload=payload,
                    finalized=False,
                    now=observed_at,
                )
            with current_market_summary_phase(db, "stock_state_persist"):
                stock_state_persistence = persist_taiwan_intraday_stock_states(
                    db,
                    rows=stock_rows,
                    now=observed_at,
                    commit=False,
                )
            # These two derived views describe the same acquisition. A stock-state
            # failure must not publish only the market-minute half of this update.
            with current_market_summary_phase(db, "derived_state_commit"):
                db.commit()
            return persistence, stock_state_persistence

        persistence, stock_state_persistence = replay_busy_minute_transaction(db, publish_acquisition)
        timing["counts"].update(minute_rows=persistence.get("inserted_count", 0) + persistence.get("updated_count", 0),
            stock_state_rows=stock_state_persistence.get("inserted_count", 0) + stock_state_persistence.get("updated_count", 0))
        timing["minute_publication"] = {key: persistence[key] for key in (
            "outcome", "unchanged_count", "write_admission_ms", "stage_ms", "commit_ms") if key in persistence}
        timing["status"] = "partial" if persistence.get("outcome") in {"no_eligible_evidence", "partial"} else "success"
        attempts = [counts for phase, counts in timing["counts"].items()
                    if phase.startswith("breadth_acquisition_")]
        if attempts:
            complete = all(counts.get("venue_evidence") and all(
                row["complete"] and row["attempt_status"] == "complete"
                for row in counts["venue_evidence"]) for counts in attempts)
            timing["acquisition_status"] = "complete" if complete else "incomplete"
            if not complete:
                timing["status"] = "partial"
        else:
            timing["acquisition_status"] = "not_attempted"
        logger.debug(
            "Taiwan market breadth cache refreshed as_of=%s minute_rows=%s "
            "stock_state_rows=%s.",
            payload.get("as_of"),
            persistence.get("inserted_count", 0)
            + persistence.get("updated_count", 0),
            stock_state_persistence.get("inserted_count", 0)
            + stock_state_persistence.get("updated_count", 0),
        )
    except Exception:
        db.rollback()
        logger.exception("Taiwan market breadth cache refresh failed.")
        raise
    finally:
        try:
            with current_market_summary_phase(db, "session_close"):
                db.close()
        finally:
            _log_taiwan_summary_timing(db, timing)


def refresh_taiwan_market_index_directories() -> None:
    """Refresh both durable index directories outside all GET/read paths."""

    db = SessionLocal()
    results: list[tuple[str, str, int]] = []
    try:
        for market in ("TWSE", "TPEX"):
            try:
                payload = refresh_market_index_list(
                    market=market,
                    limit=200,
                    db=db,
                )
                results.append(
                    (market, str(payload.get("status")), int(payload.get("count") or 0))
                )
            except Exception:
                db.rollback()
                logger.exception(
                    "Taiwan market index directory refresh failed market=%s.",
                    market,
                )
        logger.info(
            "Taiwan market index directory refresh completed results=%s.",
            results,
        )
    finally:
        db.close()


def _reconcile_taiwan_official_index_rows(
    db: Any,
    *,
    requested_at: datetime,
) -> list[dict[str, Any]]:
    """Bounded scheduler-owned repair for the two official cash indices."""

    expected_index_date = expected_taiwan_index_close_date(now=requested_at)
    if expected_index_date is None:
        return []
    results: list[dict[str, Any]] = []
    for index_id in ("TAIEX", "TPEX"):
        current = read_taiwan_official_index(
            db,
            index_id=index_id,
            trade_date=expected_index_date,
            requested_at=requested_at,
        )
        selected = current.resolved.market_index
        if (
            selected is not None
            and selected.trade_date == expected_index_date
            # A qualified close with missing totals is factual but still needs
            # reconciliation; only a complete dataset can skip acquisition.
            and current.resolved.health.status.value in {"selected", "fallback"}
        ):
            results.append(
                {
                    "index_id": index_id,
                    "status": "already_current",
                    "trade_date": expected_index_date.isoformat(),
                }
            )
            continue
        try:
            refreshed = refresh_taiwan_official_index(
                db,
                index_id=index_id,
                trade_date=expected_index_date,
                requested_at=requested_at,
            )
        except Exception as exc:
            db.rollback()
            logger.exception(
                "Taiwan official index reconciliation failed "
                "index_id=%s trade_date=%s.",
                index_id,
                expected_index_date,
            )
            results.append(
                {
                    "index_id": index_id,
                    "status": "failed",
                    "trade_date": expected_index_date.isoformat(),
                    "error": str(exc) or exc.__class__.__name__,
                }
            )
            continue
        results.append(
            {
                "index_id": index_id,
                "status": (
                    "refreshed"
                    if refreshed.postcondition_satisfied
                    else "postcondition_unsatisfied"
                ),
                "trade_date": expected_index_date.isoformat(),
                "raw_result_ids": list(refreshed.persistence.raw_result_ids),
            }
        )
    return results


def _reconcile_taiwan_index_daily_bars(
    db: Any,
    *,
    requested_at: datetime,
) -> list[dict[str, Any]]:
    """Scheduler-owned Base-1d acquisition/materialization after release."""

    from app.market.trading_calendar import latest_completed_taiwan_session_date

    official_trade_date = expected_taiwan_index_close_date(now=requested_at)
    derived_trade_date = latest_completed_taiwan_session_date(requested_at)
    results: list[dict[str, Any]] = []
    try:
        taiex = refresh_taiex_official_daily_bar(
            db,
            trade_date=official_trade_date,
            requested_at=requested_at,
        )
        results.append(
            {
                "index_id": "TAIEX",
                "status": (
                    "refreshed" if taiex.postcondition_satisfied else "partial"
                ),
                "raw_result_ids": list(taiex.persistence.raw_result_ids),
            }
        )
    except Exception as exc:
        db.rollback()
        logger.exception("TAIEX official Base-1d reconciliation failed.")
        results.append(
            {"index_id": "TAIEX", "status": "failed", "error": str(exc)}
        )
    try:
        tpex = refresh_tpex_completed_derived_daily_bar(
            db,
            trade_date=derived_trade_date,
            requested_at=requested_at,
        )
        reconciliation = TaiwanDailyReconciliationTransaction(
            db
        ).reconcile_tpex_daily_stat(trade_date=derived_trade_date)
        results.append(
            {
                "index_id": "TPEX",
                "status": "refreshed",
                "raw_result_ids": list(tpex.raw_result_ids),
                "reconciliation": reconciliation.status.value,
            }
        )
    except Exception as exc:
        db.rollback()
        logger.exception("TPEX derived Base-1d reconciliation failed.")
        results.append(
            {"index_id": "TPEX", "status": "failed", "error": str(exc)}
        )
    return results


def reconcile_taiwan_market_index_summary(
    *,
    allow_late: bool = False,
    now: datetime | None = None,
) -> None:
    local_now = now or datetime.now(_timezone())
    db = SessionLocal()
    try:
        # A qualified daily close may coexist with missing derived minutes.
        if market_index_summary_needs_reconciliation(None, now=local_now, allow_late=allow_late):
            replay = reconcile_taiwan_market_minutes(db, trade_date=local_now.date(), as_of=local_now)
            _minute_publication_logger().info("Taiwan market minute reconciliation %s", replay)
        cached_payload = get_market_index_summary(db=db)
        if not market_index_summary_needs_reconciliation(
            cached_payload,
            now=local_now,
            allow_late=allow_late,
        ):
            return
        official_refresh_results = _reconcile_taiwan_official_index_rows(
            db,
            requested_at=local_now,
        )
        daily_bar_results = _reconcile_taiwan_index_daily_bars(
            db,
            requested_at=local_now,
        )
        payload = refresh_market_index_summary(
            db=db,
            refresh_daily_stats=True,
        )
        persistence = persist_taiwan_market_minute_state(
            db,
            payload=payload,
            finalized=True,
            now=local_now,
        )
        logger.info(
            "Taiwan market index summary post-close reconciliation completed "
            "as_of=%s indices=%s minute_rows=%s startup_catchup=%s "
            "official_daily=%s base_daily=%s.",
            payload.get("as_of"),
            len(payload.get("indices") or []),
            persistence.get("inserted_count", 0) + persistence.get("updated_count", 0),
            allow_late,
            official_refresh_results,
            daily_bar_results,
        )
    except Exception:
        db.rollback()
        logger.exception("Taiwan market index summary post-close reconciliation failed.")
        raise
    finally:
        db.close()


def reconcile_taiwan_market_index_summary_startup() -> None:
    reconcile_taiwan_market_index_summary(allow_late=True)


class _TaiwanSourceHealthRestartPause(Exception):
    """The existing scheduler closed admission during a snapshot build."""


def sync_taiwan_source_health(*, should_pause=None) -> None:
    paused = False

    def pause_observed():
        nonlocal paused
        # A restart refusal can rearm the owner, but this invocation may
        # already have lost part of its read to SQLITE_INTERRUPT.
        paused = paused or (should_pause is not None and should_pause())
        return paused

    def checkpoint():
        if pause_observed():
            raise _TaiwanSourceHealthRestartPause

    db = SessionLocal()
    try:
        checkpoint()
        raw = None
        try:
            if should_pause is not None and db.get_bind().dialect.name == "sqlite":
                raw = db.connection().connection.driver_connection
                # Interrupt a long read only on the existing restart signal.
                # The VM interval polls that signal; it is not a query budget.
                raw.set_progress_handler(pause_observed, 1_000_000)
            view = build_taiwan_source_health(db, checkpoint=checkpoint)
        finally:
            if raw is not None:
                raw.set_progress_handler(None, 0)
        checkpoint()
        sync_source_health_snapshots(
            db, market="tw", entries=view["entries"],
            checked_at=datetime.fromisoformat(view["generated_at"]), commit=False,
        )
        checkpoint()
        db.commit()
    except Exception as exc:
        db.rollback()
        if isinstance(exc, _TaiwanSourceHealthRestartPause) or (
            paused and isinstance(exc, OperationalError)
            and getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
        ):
            logger.info("Taiwan source-health snapshot yielded to the owned restart before publication.")
        else:
            logger.exception("Taiwan source-health snapshot sync failed.")
    finally:
        db.close()


def _add_taiwan_source_health_sync_job(scheduler: Any) -> bool:
    if not settings.enable_taiwan_source_health_scheduler:
        return False
    scheduler.add_job(
        sync_taiwan_source_health,
        trigger="interval",
        seconds=max(
            int(settings.scheduler_taiwan_source_health_interval_seconds),
            30,
        ),
        id="taiwan_source_health_snapshot_sync",
        kwargs=({"should_pause": scheduler.restart_pause_requested}
                if hasattr(scheduler, "restart_pause_requested") else {}),
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()) + timedelta(seconds=10),
    )
    return True


def _add_taiwan_market_index_collector_job(scheduler: Any) -> bool:
    if not (
        settings.enable_taiwan_market_index_scheduler
        or settings.enable_taiwan_market_breadth_scheduler
    ):
        return False
    interval_seconds = max(
        int(settings.scheduler_taiwan_market_index_interval_seconds),
        5,
    )
    if settings.enable_taiwan_market_index_scheduler:
        scheduler.add_job(
            collect_taiwan_market_index_summary,
            trigger="interval",
            seconds=interval_seconds,
            id="taiwan_market_index_summary_collector",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=datetime.now(_timezone()),
        )
        scheduler.add_job(
            refresh_taiwan_market_index_directories,
            trigger="interval",
            hours=1,
            id="taiwan_market_index_directory_refresh",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            next_run_time=datetime.now(_timezone()) + timedelta(seconds=15),
        )
    if settings.enable_taiwan_market_breadth_scheduler:
        interval = max(int(settings.scheduler_taiwan_market_breadth_interval_seconds), 30)
        first_scan = datetime.now(_timezone()) + timedelta(seconds=3)
        for venue, job_id in (("TWSE", "taiwan_market_breadth_summary_collector"),
                              ("TPEX", "taiwan_market_breadth_summary_collector_tpex")):
            scheduler.add_job(
                collect_taiwan_market_breadth_summary, kwargs={"venue": venue},
                trigger="interval",
                seconds=interval,
                id=job_id, replace_existing=True, coalesce=True, max_instances=1,
                # Avoid simultaneous bursts against MIS and simultaneous derived writes.
                next_run_time=first_scan + timedelta(seconds=0 if venue == "TWSE" else min(30, interval / 2)),
            )
    reconciliation_minutes = max(
        TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS // 60,
        5,
    )
    scheduler.add_job(
        reconcile_taiwan_market_index_summary,
        trigger="interval",
        minutes=reconciliation_minutes,
        id="taiwan_market_index_summary_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()) + timedelta(minutes=reconciliation_minutes),
    )
    scheduler.add_job(
        reconcile_taiwan_market_index_summary_startup,
        trigger="date",
        run_date=datetime.now(_timezone()),
        id="taiwan_market_index_summary_startup_catchup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def _add_jp_market_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_scheduler or not settings.enable_jp_market_scheduler:
        return False

    hour, minute = _parse_hour_minute(settings.scheduler_jp_market_refresh_time)
    scheduler.add_job(
        enqueue_jp_market_watchlist_resource_refresh,
        trigger="cron",
        day_of_week=settings.scheduler_jp_market_refresh_day_of_week,
        hour=hour,
        minute=minute,
        id="jp_market_watchlist_resource_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def refresh_market_calendars() -> None:
    db = SessionLocal()
    try:
        result = refresh_exchange_calendars(db=db)
        logger.info(
            "Scheduled exchange-calendar refresh completed success=%s errors=%s markets=%s.",
            result.get("success_count"),
            result.get("error_count"),
            ",".join(result.get("requested_markets") or []),
        )
    except Exception:
        db.rollback()
        logger.exception("Scheduled exchange-calendar refresh failed.")
    finally:
        db.close()


def _add_market_calendar_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_market_calendar_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_market_calendar_refresh_time
    )
    scheduler.add_job(
        refresh_market_calendars,
        trigger="cron",
        hour=hour,
        minute=minute,
        id="market_calendar_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def refresh_taiwan_disposition_securities() -> None:
    db = SessionLocal()
    try:
        result = refresh_taiwan_dispositions(db=db)
        logger.info(
            "Scheduled Taiwan disposition refresh completed success=%s errors=%s active=%s upcoming=%s.",
            result.get("success_count"),
            result.get("error_count"),
            result.get("active_count"),
            result.get("upcoming_count"),
        )
    except Exception:
        db.rollback()
        logger.exception("Scheduled Taiwan disposition refresh failed.")
    finally:
        db.close()


def _add_taiwan_disposition_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_tw_disposition_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_disposition_refresh_time
    )
    scheduler.add_job(
        refresh_taiwan_disposition_securities,
        trigger="cron",
        hour=hour,
        minute=minute,
        id="taiwan_disposition_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


class _TaiwanCorporateEventRestartPause(Exception):
    """The scheduler paused before the corporate-event refresh published."""


def refresh_taiwan_corporate_event_calendar(*, should_pause=None) -> None:
    paused = False

    def checkpoint():
        nonlocal paused
        paused = paused or (should_pause is not None and should_pause())
        if paused:
            raise _TaiwanCorporateEventRestartPause

    db = SessionLocal()
    try:
        result = refresh_taiwan_corporate_events(db=db, checkpoint=checkpoint)
        logger.info(
            "Scheduled Taiwan corporate-event refresh completed success=%s errors=%s events=%s requests=%s/%s.",
            result.get("success_count"),
            result.get("error_count"),
            result.get("event_count"),
            result.get("request_count"),
            result.get("request_limit"),
        )
    except _TaiwanCorporateEventRestartPause:
        db.rollback()
        logger.info("Taiwan corporate-event refresh yielded to the owned restart before publication.")
    except Exception:
        db.rollback()
        logger.exception("Scheduled Taiwan corporate-event refresh failed.")
    finally:
        db.close()


def _add_taiwan_corporate_event_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_tw_corporate_event_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_corporate_event_refresh_time
    )
    scheduler.add_job(
        refresh_taiwan_corporate_event_calendar,
        trigger="cron",
        hour=hour,
        minute=minute,
        id="taiwan_corporate_event_refresh",
        kwargs=({"should_pause": scheduler.restart_pause_requested}
                if hasattr(scheduler, "restart_pause_requested") else {}),
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def refresh_us_corporate_event_calendar() -> None:
    if not str(settings.alphavantage_api_key or "").strip():
        logger.info(
            "Skipped scheduled US corporate-event refresh because "
            "ALPHAVANTAGE_API_KEY is not configured."
        )
        return

    db = SessionLocal()
    try:
        result = refresh_us_corporate_events(db=db)
        logger.info(
            "Scheduled US corporate-event refresh completed events=%s "
            "inserted=%s updated=%s requests=%s/%s.",
            result.get("valid_count"),
            result.get("inserted_count"),
            result.get("updated_count"),
            result.get("request_count"),
            result.get("request_limit"),
        )
    except USCorporateEventConfigurationError:
        db.rollback()
        logger.info(
            "Skipped scheduled US corporate-event refresh because the provider "
            "is not configured."
        )
    except Exception:
        db.rollback()
        logger.exception("Scheduled US corporate-event refresh failed.")
    finally:
        db.close()


def _add_us_corporate_event_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_us_corporate_event_scheduler:
        return False

    interval_hours = max(
        int(settings.scheduler_us_corporate_event_refresh_hours),
        1,
    )
    now = datetime.now(_timezone())
    first_run = now + timedelta(seconds=10)
    if str(settings.alphavantage_api_key or "").strip():
        with SessionLocal() as db:
            first_run = max(first_run, next_earnings_refresh(db, now=now, interval=timedelta(hours=interval_hours)))
    scheduler.add_job(
        refresh_us_corporate_event_calendar,
        trigger="interval",
        hours=interval_hours,
        id="us_corporate_event_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=first_run,
    )
    return True


def refresh_taiwan_corporate_event_history() -> None:
    db = SessionLocal()
    try:
        result = backfill_taiwan_corporate_event_history(
            force=False,
            db=db,
        )
        logger.info(
            "Scheduled Taiwan corporate-event history reconciliation completed success=%s errors=%s events=%s requests=%s/%s.",
            result.get("success_count"),
            result.get("error_count"),
            result.get("event_count"),
            result.get("request_count"),
            result.get("request_limit"),
        )
    except Exception:
        db.rollback()
        logger.exception("Scheduled Taiwan corporate-event history reconciliation failed.")
    finally:
        db.close()


def _add_taiwan_corporate_event_history_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_tw_corporate_event_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_tw_corporate_event_history_refresh_time
    )
    from apscheduler.triggers.combining import OrTrigger
    from apscheduler.triggers.cron import CronTrigger
    from app.market.taiwan_rules import TAIWAN_DAILY_REGULAR_RESEARCH_TIME, TAIWAN_DAILY_PRICE_RELEASE_TIME
    # Same owner/job, with bounded opportunities five minutes after each daily
    # release gate. force=False rechecks only lagged provider history windows.
    clocks = {(hour, minute)}
    for release in (TAIWAN_DAILY_REGULAR_RESEARCH_TIME, TAIWAN_DAILY_PRICE_RELEASE_TIME):
        opportunity = datetime.combine(date.min, release) + timedelta(minutes=5)
        clocks.add((opportunity.hour, opportunity.minute))
    trigger = OrTrigger([CronTrigger(day_of_week=settings.scheduler_tw_corporate_event_history_refresh_day_of_week,
        hour=h, minute=m, timezone=_timezone()) for h, m in sorted(clocks)])
    scheduler.add_job(
        refresh_taiwan_corporate_event_history,
        trigger=trigger,
        id="taiwan_corporate_event_history_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()) + timedelta(seconds=15),
    )
    return True


def _add_kr_market_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_scheduler or not settings.enable_kr_market_scheduler:
        return False

    hour, minute = _parse_hour_minute(settings.scheduler_kr_market_refresh_time)
    scheduler.add_job(
        enqueue_kr_market_watchlist_resource_refresh,
        trigger="cron",
        day_of_week=settings.scheduler_kr_market_refresh_day_of_week,
        hour=hour,
        minute=minute,
        id="kr_market_watchlist_resource_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def enqueue_watchlist_radar_auto_snapshot(*, reconcile_for: date | None = None) -> None:
    now = datetime.now(_timezone())
    calendar_status = build_taiwan_calendar_status(now=now)
    release_window = calendar_status.get("release_windows", {}).get(TAIWAN_DATASET_DAILY_PRICE)

    if reconcile_for is None and not calendar_status.get("is_trading_day"):
        logger.info(
            "Skipped scheduled watchlist radar snapshot because %s is not a trading day phase=%s reason=%s.",
            calendar_status.get("date"),
            calendar_status.get("phase"),
            calendar_status.get("reason"),
        )
        return

    daily_price_released = is_release_released_from_calendar(
        calendar_status,
        market="tw",
        key=TAIWAN_DATASET_DAILY_PRICE,
    )
    if reconcile_for is not None:
        from app.market.taiwan_rules import taiwan_daily_price_release_at
        if (taiwan_presentation_session(now)["trade_date"] != reconcile_for
                or now < taiwan_daily_price_release_at(reconcile_for)):
            return
    elif settings.scheduler_watchlist_radar_require_daily_release and not daily_price_released:
        logger.info(
            "Skipped scheduled watchlist radar snapshot because daily price release is not ready date=%s window=%s.",
            calendar_status.get("date"),
            release_window,
        )
        return

    group_ids = _split_csv(settings.scheduler_watchlist_radar_group_ids)
    evaluate_before_date = (
        expected_trade_date_from_calendar(
            calendar_status,
            market="tw",
            key=TAIWAN_DATASET_DAILY_PRICE,
        )
        or now.date()
    )
    if reconcile_for is not None and evaluate_before_date != reconcile_for:
        return
    request = {
        "schedule": "watchlist_radar_auto_snapshot",
        "reconciled_at": now.isoformat() if reconcile_for is not None else None,
        "run_date": now.date().isoformat(),
        "group_ids": group_ids or None,
        "modes": settings.scheduler_watchlist_radar_modes,
        "include_children": settings.scheduler_watchlist_radar_include_children,
        "enabled_only": settings.scheduler_watchlist_radar_enabled_only,
        "max_results": settings.scheduler_watchlist_radar_max_results,
        "calculation_limit": settings.scheduler_watchlist_radar_calculation_limit,
        "use_intraday": settings.scheduler_watchlist_radar_use_intraday,
        "intraday_limit": settings.scheduler_watchlist_radar_intraday_limit,
        "evaluate_before_date": evaluate_before_date,
        "evaluate_lookback_days": settings.scheduler_watchlist_radar_evaluate_lookback_days,
        "save_snapshots": True,
        "calendar_phase": calendar_status.get("phase"),
        "calendar_release_window": release_window,
    }
    db = SessionLocal()

    try:
        if reconcile_for is not None and latest_taiwan_daily_date(
                db, checked_at=now) != reconcile_for:
            return
        coverage = radar_automation.get_watchlist_radar_daily_coverage(
            db=db,
            snapshot_date=evaluate_before_date,
            group_ids=group_ids or None,
            modes=settings.scheduler_watchlist_radar_modes,
            include_children=settings.scheduler_watchlist_radar_include_children,
            enabled_only=settings.scheduler_watchlist_radar_enabled_only,
            evaluate_lookback_days=settings.scheduler_watchlist_radar_evaluate_lookback_days,
        )
        # Mature paths of previously saved snapshots have a separate outcome reconciliation job.
        if coverage["complete"]:
            logger.info(
                "Skipped scheduled watchlist radar snapshot because all daily scopes are saved date=%s covered=%s expected=%s pending_evaluations=%s.",
                coverage["snapshot_date"],
                coverage["covered_count"],
                coverage["expected_count"],
                coverage["pending_evaluation_count"],
            )
            return

        job, created = job_service.enqueue_job(
            db=db,
            job_type=WATCHLIST_RADAR_AUTO_SNAPSHOT_JOB_TYPE, dedupe_by_target=True,
            target=",".join(group_ids) if group_ids else "all-active",
            request=request,
            progress_total=max(int(coverage["expected_count"]), 1),
            message="Queued by scheduler.",
            task=backfill_tasks.run_watchlist_radar_auto_snapshot_job,
            task_args=(
                group_ids or None,
                settings.scheduler_watchlist_radar_modes,
                settings.scheduler_watchlist_radar_include_children,
                settings.scheduler_watchlist_radar_enabled_only,
                settings.scheduler_watchlist_radar_max_results,
                settings.scheduler_watchlist_radar_calculation_limit,
                settings.scheduler_watchlist_radar_use_intraday,
                settings.scheduler_watchlist_radar_intraday_limit,
                evaluate_before_date,
                settings.scheduler_watchlist_radar_evaluate_lookback_days,
                True,
            ),
        )
        logger.info(
            "Scheduled watchlist radar snapshot %s job_id=%s",
            "queued" if created else "deduped",
            job.id,
        )
    finally:
        db.close()


def reconcile_watchlist_radar_auto_snapshot() -> None:
    now = datetime.now(_timezone())
    # Weekend downtime can consume every cron attempt. The current ranking
    # still describes the prior trading session up to presentation rollover.
    target = taiwan_presentation_session(now)["trade_date"]
    hour, minute = _parse_hour_minute(settings.scheduler_watchlist_radar_time)
    if target == now.date() and (now.hour, now.minute) < (hour, minute):
        return
    enqueue_watchlist_radar_auto_snapshot(reconcile_for=target)


def enqueue_watchlist_radar_outcome_reconcile() -> None:
    group_ids = _split_csv(settings.scheduler_watchlist_radar_group_ids)
    db = SessionLocal()
    try:
        coverage = (
            radar_automation.get_watchlist_radar_v2_outcome_due_coverage(
                db=db,
                group_ids=group_ids or None,
                modes=settings.scheduler_watchlist_radar_modes,
            )
        )
        if not coverage["due_count"] and not coverage.get("initialization_pending_count"):
            logger.info(
                "Skipped Radar v2 outcome reconciliation because no mature pending paths remain latest_available_trade_date=%s.",
                coverage.get("latest_available_trade_date"),
            )
            return
        request = {
            "schedule": "watchlist_radar_v2_outcome_reconcile",
            "group_ids": group_ids or None,
            "modes": settings.scheduler_watchlist_radar_modes,
            "limit": 200,
            "initialize_limit": 200,
            "as_of_trade_date": coverage.get(
                "latest_available_trade_date"
            ),
            "due_count": coverage["due_count"],
            "oldest_due_trade_date": coverage.get(
                "oldest_due_trade_date"
            ),
        }
        job, created = job_service.enqueue_job(
            db=db,
            job_type=WATCHLIST_RADAR_OUTCOME_RECONCILE_JOB_TYPE, dedupe_by_target=True,
            target=(
                ",".join(group_ids) if group_ids else "all-active"
            ),
            request=request,
            progress_total=max(
                len(coverage["group_ids"]) * len(coverage["modes"]),
                1,
            ),
            message="Queued Radar v2 outcome reconciliation by scheduler.",
            task=backfill_tasks.run_watchlist_radar_outcome_reconcile_job,
            task_args=(
                group_ids or None,
                settings.scheduler_watchlist_radar_modes,
                200,
                200,
                coverage.get("latest_available_trade_date"),
            ),
        )
        logger.info(
            "Scheduled Radar v2 outcome reconciliation %s job_id=%s due_count=%s oldest_due=%s.",
            "queued" if created else "deduped",
            job.id,
            coverage["due_count"],
            coverage.get("oldest_due_trade_date"),
        )
    finally:
        db.close()


def _add_watchlist_radar_auto_snapshot_job(scheduler: Any) -> bool:
    if not settings.enable_watchlist_radar_scheduler:
        return False

    hour, minute = _parse_hour_minute(settings.scheduler_watchlist_radar_time)
    scheduler.add_job(
        enqueue_watchlist_radar_auto_snapshot,
        trigger="cron",
        day_of_week=settings.scheduler_watchlist_radar_day_of_week,
        hour=hour,
        minute=minute,
        id="watchlist_radar_auto_snapshot",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        reconcile_watchlist_radar_auto_snapshot,
        trigger="interval",
        minutes=settings.scheduler_watchlist_radar_reconcile_interval_minutes,
        id="watchlist_radar_auto_snapshot_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    scheduler.add_job(
        enqueue_watchlist_radar_outcome_reconcile,
        trigger="interval",
        minutes=settings.scheduler_watchlist_radar_reconcile_interval_minutes,
        id="watchlist_radar_v2_outcome_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def send_discord_market_report(phase: str) -> None:
    from app.dispatch.discord_market_report import run_discord_market_report
    from app.dispatch.discord_report_events import report_event, report_event_context, safe_exception_fields
    from app.jobs.market_report_history import prepare_discord_market_report_history

    with report_event_context(phase):
        report_event("triggered")
        try:
            local_now = datetime.now(_timezone())
            selection = None
            try:
                with SessionLocal() as db:
                    preparation = prepare_discord_market_report_history(db, phase, local_now)
                selection = preparation["selection"]
                report_event(
                    "history_ready" if preparation["status"] == "ready" else "history_failed",
                    status=preparation["status"],
                    **{key: len(preparation[key]) for key in ("selected", "attempted", "repaired", "unresolved")},
                )
            except Exception as error:
                from app.dispatch.discord_market_report import finalize_report
                report_event("history_failed", **safe_exception_fields(error))
                cutoff = datetime.now(_timezone())
                if cutoff.date() != local_now.date():
                    raise RuntimeError("REPORT_DATE_CHANGED_DURING_PREPARATION") from error
                with SessionLocal() as db:
                    selection = finalize_report(db, phase=phase, local_now=cutoff, preparation={
                        "status": "failed", "scheduled_for": local_now.isoformat(),
                        "evidence_cutoff": cutoff.isoformat(), "reason": type(error).__name__,
                    })
            report_event("report_start")
            cutoff = getattr(selection, "local_now", None) or datetime.now(_timezone())
            result = run_discord_market_report(phase, now=cutoff,
                                               **({"selection": selection} if selection is not None else {}))
            report_event("completed", status=result["status"], sent_chunks=result["sent_chunks"])
        except Exception as error:
            report_event("failed", **safe_exception_fields(error))
            raise


def _add_discord_market_report_jobs(scheduler: Any) -> bool:
    from app.dispatch.discord_report_events import report_event

    if not settings.enable_discord_market_report_scheduler:
        return False
    for phase in ("preopen", "intraday", "postclose"):
        hour, minute = _parse_hour_minute(
            getattr(settings, f"scheduler_discord_market_report_{phase}_time")
        )
        scheduler.add_job(
            send_discord_market_report,
            trigger="cron", day_of_week="mon-fri", hour=hour, minute=minute,
            second=0, timezone="Asia/Taipei", kwargs={"phase": phase},
            id=f"discord_market_report_{phase}", replace_existing=True,
            max_instances=1, coalesce=True, misfire_grace_time=60,
        )
        report_event("registered", phase=phase, job_id=f"discord_market_report_{phase}",
                     scheduled_time=f"{hour:02d}:{minute:02d}", timezone="Asia/Taipei")
    return True


def enqueue_due_dispatch_schedules() -> None:
    from app.dispatch import service as dispatch_service

    db = SessionLocal()

    try:
        result = dispatch_service.enqueue_due_schedules(db=db)
        if (
            result.get("queued_count")
            or result.get("waiting_count")
            or result.get("skipped_count")
            or result.get("error_count")
        ):
            logger.info(
                "Dispatch schedule tick checked=%s queued=%s waiting=%s skipped=%s errors=%s.",
                result.get("checked_count"),
                result.get("queued_count"),
                result.get("waiting_count", 0),
                result.get("skipped_count", 0),
                result.get("error_count"),
            )
    finally:
        db.close()


def _add_dispatch_schedule_tick_job(scheduler: Any) -> bool:
    if not settings.enable_dispatch_scheduler:
        return False

    interval_seconds = max(int(settings.scheduler_dispatch_tick_interval_seconds), 10)
    scheduler.add_job(
        enqueue_due_dispatch_schedules,
        trigger="interval",
        seconds=interval_seconds,
        id="dispatch_schedule_tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def reconcile_dispatch_schedule_runs() -> None:
    from app.dispatch import service as dispatch_service

    db = SessionLocal()
    try:
        result = dispatch_service.reconcile_schedule_runs(db=db)
        if any(
            result.get(key)
            for key in ("processed_count", "recovered_count", "unknown_count", "error_count")
        ):
            logger.info(
                "Dispatch reconciliation processed=%s recovered=%s unknown=%s errors=%s.",
                result.get("processed_count", 0),
                result.get("recovered_count", 0),
                result.get("unknown_count", 0),
                result.get("error_count", 0),
            )
    finally:
        db.close()


def _add_dispatch_schedule_reconcile_job(scheduler: Any) -> bool:
    if not (
        settings.enable_dispatch_scheduler
        and settings.dispatch_scheduler_v2_enabled
    ):
        return False
    scheduler.add_job(
        reconcile_dispatch_schedule_runs,
        trigger="interval",
        seconds=max(int(settings.scheduler_dispatch_reconcile_interval_seconds), 30),
        id="dispatch_schedule_run_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return True


def _add_market_chip_margin_refresh_job(scheduler: Any) -> bool:
    if not settings.enable_market_chip_margin_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_market_chip_margin_refresh_time
    )
    scheduler.add_job(
        enqueue_market_chip_margin_daily_refresh,
        trigger="cron",
        day_of_week="mon-fri",
        hour=hour,
        minute=minute,
        id="market_chip_margin_daily_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        enqueue_market_chip_margin_daily_startup_catchup,
        trigger="date",
        id="market_chip_margin_daily_startup_catchup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def _add_market_chip_daily_refresh_jobs(scheduler: Any) -> bool:
    if not settings.enable_market_chip_daily_scheduler:
        return False

    hour, minute = _parse_hour_minute(
        settings.scheduler_market_chip_refresh_time
    )
    scheduler.add_job(
        enqueue_market_chip_daily_refresh,
        trigger="cron",
        day_of_week="mon-fri",
        hour=hour,
        minute=minute,
        id="market_chip_daily_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    retry_delay_minutes = max(
        int(settings.scheduler_market_chip_refresh_retry_delay_minutes),
        1,
    )
    retry_clock = (
        datetime(2000, 1, 1, hour, minute)
        + timedelta(minutes=retry_delay_minutes)
    )
    scheduler.add_job(
        enqueue_market_chip_daily_refresh,
        trigger="cron",
        day_of_week="mon-fri",
        hour=retry_clock.hour,
        minute=retry_clock.minute,
        id="market_chip_daily_refresh_retry",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        enqueue_market_chip_daily_startup_catchup,
        trigger="date",
        id="market_chip_daily_startup_catchup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(_timezone()),
    )
    return True


def enqueue_market_eod_coverage_reconcile(
    *, markets: tuple[str, ...] | None = None, retry_scheduler: Any | None = None,
) -> None:
    from app.market.daily_ohlcv_platform import qualify_taiwan_eod_universe
    from app.us_market.daily_rollout import (
        us_daily_full_market_acquisition_enabled,
    )

    def schedule_tw_retry(retry_at: datetime) -> None:
        # Keep the original Cron and its window; adjust only this job's next
        # wakeup when backoff expires between two scheduled opportunities.
        local_retry = retry_at.astimezone(ZoneInfo("Asia/Taipei"))
        if local_retry.weekday() >= 5 or not (
            (8 <= local_retry.hour < 14 and expected_trade_date < local_retry.date())
            or (local_retry.hour == 14 and local_retry.minute >= 35)
            or (local_retry.hour == 15 and local_retry.minute >= 20)
            or 16 <= local_retry.hour <= 23
        ):
            return
        job = retry_scheduler.get_job("taiwan_eod_coverage_reconcile")
        if job is not None and job.next_run_time is not None and retry_at < job.next_run_time:
            retry_scheduler.modify_job(job.id, next_run_time=retry_at)

    configured_markets = dict.fromkeys(
        item.upper() for item in _split_csv(settings.scheduler_eod_coverage_markets)
    )
    selected_markets = {item.upper() for item in markets} if markets is not None else None
    for market in configured_markets:
        if selected_markets is not None and market not in selected_markets:
            continue
        if market not in {"TW", "US"}:
            logger.warning("Skipping unsupported EOD coverage scheduler market=%s.", market)
            continue
        if market == "US" and not us_daily_full_market_acquisition_enabled():
            logger.info(
                "Skipping US full-market EOD coverage while Daily acquisition "
                "rollout is not on."
            )
            continue
        db = SessionLocal()
        try:
            us_port = (
                US_FULL_MARKET_EOD_LIFECYCLE
                if market.strip().upper() == "US"
                else None
            )
            expected_trade_date = expected_eod_trade_date(
                market,
                us_port=us_port,
                include_early_regular=market == "TW",
            )
            if not should_enqueue_eod_reconcile(
                db,
                market=market,
                expected_trade_date=expected_trade_date,
                us_port=us_port,
                taiwan_daily_qualifier=qualify_taiwan_eod_universe,
                **({"publication_due": us_eod_publication_due} if us_port is not None else {}),
                **({"retry_at_callback": schedule_tw_retry}
                   if market == "TW" and retry_scheduler is not None else {}),
            ):
                continue
            job, created = enqueue_eod_coverage_reconcile(
                db,
                market=market,
                repair=True,
                expected_trade_date=expected_trade_date,
                max_symbols=(
                    settings.scheduler_eod_coverage_us_max_symbols_per_run
                    if market == "US"
                    else eod_reconcile_bounds("TW").max_calls
                ),
                max_runtime_seconds=(
                    settings.scheduler_eod_coverage_us_max_runtime_seconds
                    if market == "US"
                    else eod_reconcile_bounds("TW").timeout_seconds
                ),
                sleep_seconds=(
                    settings.scheduler_eod_coverage_us_sleep_seconds
                    if market == "US"
                    else 0
                ),
                max_consecutive_errors=(
                    settings.scheduler_eod_coverage_us_max_consecutive_errors
                    if market == "US"
                    else 2
                ),
                error_backoff_seconds=(
                    settings.scheduler_eod_coverage_error_backoff_seconds
                    if market == "US"
                    else settings.scheduler_eod_coverage_tw_error_backoff_seconds
                ),
                message="Queued by full-market EOD coverage scheduler.",
                **({"grouped_daily": True} if market == "US" else {}),
            )
            logger.info(
                "Full-market EOD coverage reconcile market=%s %s job_id=%s.",
                market,
                "queued" if created else "deduped",
                job.id,
            )
        except Exception:
            logger.exception(
                "Failed to inspect or enqueue full-market EOD coverage market=%s.",
                market,
            )
        finally:
            db.close()


    if retry_scheduler is not None and "TW" in configured_markets and (selected_markets is None or "TW" in selected_markets):
        from app.jobs.eod_coverage import enqueue_pending_tw_eod_continuation
        try:
            with SessionLocal() as db:
                enqueue_pending_tw_eod_continuation(db, current_date=expected_eod_trade_date("TW", include_early_regular=True))
        except Exception:
            logger.exception("Failed to resume a committed historical TW EOD checkpoint.")


def enqueue_us_watchlist_filing_refresh() -> None:
    from app.us_market.daily_market_state import expected_us_completed_daily_state

    now = datetime.now(ZoneInfo("UTC"))
    release = expected_us_completed_daily_state(now=now)
    job_type = "us_market.watchlist_resource_refresh"
    with SessionLocal() as db:
        jobs = db.query(JobRun).filter(JobRun.job_type == job_type, JobRun.target == "all")
        # A manual SEC resource JobRun and the scheduled visit use the same
        # producer. Its final per-issuer outcome remains on the original receipt.
        if jobs.with_entities(JobRun.id).filter(JobRun.status.in_(("queued", "running", "paused"))).first():
            return
        recent = (jobs.with_entities(JobRun.status, JobRun.request_json, JobRun.ended_at, JobRun.result_json)
                  .filter(JobRun.ended_at >= release.release_at.astimezone(ZoneInfo("UTC")).replace(tzinfo=None))
                  .order_by(JobRun.id.desc()))
        retry_symbols = None
        for status, encoded, ended_at, outcome in recent:
            options = json.loads(encoded or "{}")
            if not options.get("include_sec_facts", True) or options.get("group_id") is not None:
                continue
            if status == "success":
                rows = json.loads(outcome or "{}").get("results") or []
                retry_symbols = []
                for row in rows:
                    facts = row.get("resources", {}).get("sec_facts", {})
                    if facts.get("status") not in {"partial", "error"}:
                        continue
                    # A checked filing with missing SEC evidence is revisited at
                    # the next filing cycle. A legacy partial has not yet had
                    # the primary filing archive checked.
                    if facts.get("status") == "partial" and "missing_accessions" in facts:
                        continue
                    retry_symbols.append(row["symbol"])
                if not retry_symbols:
                    return
                ended = ended_at if ended_at.tzinfo else ended_at.replace(tzinfo=ZoneInfo("UTC"))
                if now < ended + timedelta(seconds=settings.scheduler_eod_coverage_error_backoff_seconds):
                    return
                break
            if status == "error":
                ended = ended_at if ended_at.tzinfo else ended_at.replace(tzinfo=ZoneInfo("UTC"))
                if now < ended + timedelta(seconds=settings.scheduler_eod_coverage_error_backoff_seconds):
                    return
                retry_symbols = options.get("symbols_filter")
                break
        options = dict(group_id=None, include_children=True, enabled_only=True, include_daily=False,
                       include_sec_facts=True, include_profile=False, include_actions=False,
                       outputsize="compact", adjusted=False, sleep_seconds=0.0)
        job_service.enqueue_job(db=db, job_type=job_type, target="all",
                                request={**options, **({"symbols_filter": retry_symbols} if retry_symbols else {}),
                                         "expected_trade_date": release.expected_trade_date.isoformat()},
                                progress_total=1, message="Queued SEC filing and company facts refresh.",
                                task=backfill_tasks.run_us_watchlist_resource_refresh_job,
                                task_args=(None, True, True, False, True, False, False, "compact", False, 0.0)
                                          + ((retry_symbols,) if retry_symbols else ()))


def enqueue_us_sec_coverage_continuations() -> None:
    from app.us_market.daily_rollout import us_daily_full_market_acquisition_enabled

    if not us_daily_full_market_acquisition_enabled() or not settings.us_sec_user_agent:
        return
    for visit in (enqueue_us_watchlist_filing_refresh, enqueue_us_sic_coverage_continuation):
        try:
            visit()
        except Exception:
            logger.exception("Failed to schedule US SEC coverage with %s.", visit.__name__)


def enqueue_us_sic_coverage_continuation() -> None:
    from app.jobs.job_types import US_SEC_SIC_SYNC_JOB_TYPE
    from app.us_market.classification_sync import USSicCoverageSyncRequest
    from app.us_market.daily_rollout import us_daily_full_market_acquisition_enabled

    if not us_daily_full_market_acquisition_enabled() or not settings.us_sec_user_agent:
        return
    target = "US:classification_coverage"
    with SessionLocal() as db:
        last = (db.query(JobRun).filter(JobRun.job_type == US_SEC_SIC_SYNC_JOB_TYPE,
                                        JobRun.target == target).order_by(JobRun.id.desc()).first())
        options = {}
        if last:
            if last.status not in {"success", "error"}:
                return
            now = datetime.now(ZoneInfo("UTC"))
            ended = last.ended_at
            if ended and ended.tzinfo is None:
                ended = ended.replace(tzinfo=ZoneInfo("UTC"))
            result = json.loads(last.result_json or "{}")
            if last.status == "error" or result.get("stop_reason") == "source_failure":
                if ended and now < ended + timedelta(seconds=settings.scheduler_eod_coverage_error_backoff_seconds):
                    return
                # The prior page commits profiles incrementally. A fresh
                # universe read skips these and safely handles catalog changes.
            elif result.get("continuation_required"):
                options = {"after_symbol": result.get("next_cursor"), "universe_hash": result.get("universe_hash")}
            elif ended and ended.astimezone(ZoneInfo("America/New_York")).date() == now.astimezone(ZoneInfo("America/New_York")).date():
                return
        request = USSicCoverageSyncRequest(**options)
        payload = request.model_dump(mode="json")
        job_service.enqueue_job(db=db, job_type=US_SEC_SIC_SYNC_JOB_TYPE, target=target,
                                request={"coverage_request": payload}, progress_total=request.max_symbols,
                                message="Queued SEC SIC classification coverage page.",
                                task=backfill_tasks.run_us_sec_sic_sync_job, task_args=(None, payload))


def _add_market_eod_coverage_reconcile_job(scheduler: Any) -> bool:
    if not settings.enable_eod_coverage_scheduler:
        return False
    markets = {item.upper() for item in _split_csv(settings.scheduler_eod_coverage_markets)}
    if "TW" in markets:
        from apscheduler.triggers.combining import OrTrigger
        from apscheduler.triggers.cron import CronTrigger

        trigger = OrTrigger([
            # Reconcile the preceding released session at workspace rollover.
            # This also recovers when the previous evening ended mid-repair.
            CronTrigger(day_of_week="mon-fri", hour=8, minute=0, timezone="Asia/Taipei"),
            # Continue unfinished prior-session work at the existing 15-minute
            # reconciliation cadence. Eligibility is still owned by the dataset.
            CronTrigger(day_of_week="mon-fri", hour="8-13", minute="5,20,35,50", timezone="Asia/Taipei"),
            CronTrigger(day_of_week="mon-fri", hour=14, minute="35,50", timezone="Asia/Taipei"),
            CronTrigger(day_of_week="mon-fri", hour=15, minute="20,35,50", timezone="Asia/Taipei"),
            CronTrigger(day_of_week="mon-fri", hour="16-23", minute="5,20,35,50", timezone="Asia/Taipei"),
        ])
        scheduler.add_job(
            enqueue_market_eod_coverage_reconcile,
            trigger=trigger,
            kwargs={"markets": ("TW",), "retry_scheduler": scheduler},
            id="taiwan_eod_coverage_reconcile",
            next_run_time=datetime.now(_timezone()),
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
    if "US" in markets:
        scheduler.add_job(enqueue_us_sec_coverage_continuations, trigger="interval", minutes=1,
                          id="us_sec_sic_coverage", replace_existing=True, coalesce=True, max_instances=1,
                          misfire_grace_time=None)
        scheduler.add_job(
            enqueue_market_eod_coverage_reconcile,
            trigger="interval",
            minutes=max(int(settings.scheduler_eod_coverage_interval_minutes), 5),
            kwargs={"markets": ("US",)},
            id="market_eod_coverage_reconcile",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            # The callback resolves the latest released session at execution.
            # A busy startup must still inspect that obligation once.
            misfire_grace_time=None,
            next_run_time=datetime.now(_timezone()),
        )
    return bool(markets & {"TW", "US"})


def enqueue_us_priority_ohlc_reconcile(*, now: datetime | None = None) -> None:
    from app.us_market.daily_market_state import expected_us_completed_daily_state

    decision_time = now or datetime.now(_timezone())
    expected_date = expected_us_completed_daily_state(now=decision_time).expected_trade_date.isoformat()
    db = SessionLocal()
    try:
        from sqlalchemy import func
        active = db.query(JobRun.id).filter(
            JobRun.job_type == US_PRIORITY_OHLC_RECONCILE_JOB_TYPE,
            JobRun.target == "priority-research", JobRun.status.in_(job_service.ACTIVE_STATUSES),
            func.json_extract(JobRun.request_json, "$.expected_trade_date") == expected_date).first()
        if active is not None:
            return  # The registered owner still owes this date, even after a pause.
        latest_completed = (
            db.query(JobRun)
            .filter(JobRun.job_type == US_PRIORITY_OHLC_RECONCILE_JOB_TYPE)
            .filter(JobRun.status.in_(("success", "error")))
            .order_by(JobRun.ended_at.desc(), JobRun.id.desc())
            .first()
        )
        cursor_symbol = None
        previous_result = {}
        remaining = None
        progress_json = latest_completed.result_json if latest_completed is not None else None
        if (latest_completed is not None and latest_completed.status == "error"
                and isinstance(latest_completed.request_json, str)):
            # Interrupted workers have no completed receipt. Retry the saved
            # shard after the normal backoff without losing its pass position.
            progress_json = latest_completed.request_json
        if isinstance(progress_json, str):
            try:
                previous_result = json.loads(progress_json)
            except (TypeError, json.JSONDecodeError):
                previous_result = None
            if isinstance(previous_result, dict):
                cursor_symbol = previous_result.get("cursor_symbol")
            else:
                previous_result = {}
        same_session = previous_result.get("expected_trade_date") == expected_date
        # A forced exit can leave several overlapping dated shards with an
        # unknown in-flight reservation. Keep those ledgers intact. Replan the
        # whole dated requirement against committed data after the normal
        # continuation interval so no sibling's uncovered prefix is skipped.
        interrupted = (same_session and latest_completed is not None and latest_completed.status == "error"
                       and latest_completed.error_message == "Job interrupted by application restart.")
        continuation = bool(
            same_session and latest_completed is not None and latest_completed.status == "success"
            and previous_result.get("continuation_required") is True
            and isinstance(previous_result.get("continuation_remaining_count"), int)
            and previous_result["continuation_remaining_count"] > 0
        )
        if latest_completed is not None and isinstance(latest_completed.ended_at, datetime):
            # SQLite returns naive UTC. Restart uses the durable JobRun receipt,
            # never an in-memory timer or a new provider/acquisition owner.
            ended = latest_completed.ended_at
            if ended.tzinfo is None:
                ended = ended.replace(tzinfo=ZoneInfo("UTC"))
            delay = (
                settings.scheduler_us_priority_ohlc_continuation_interval_seconds
                if continuation or interrupted else max(settings.scheduler_us_priority_ohlc_interval_minutes, 5) * 60
            )
            if (same_session or latest_completed.status == "error") and decision_time < ended + timedelta(seconds=delay):
                return
        if not same_session or interrupted:
            cursor_symbol = None
        if continuation or (same_session and not interrupted and latest_completed is not None
                and latest_completed.status == "error"
                and isinstance(previous_result.get("continuation_remaining_count"), int)
                and previous_result["continuation_remaining_count"] > 0):
            remaining = previous_result["continuation_remaining_count"]
        required_symbols = list(
            list_active_cross_market_us_requirement_symbols(db)
        )
        from app.us_market.ohlc_priority import list_us_priority_ohlc_symbols
        symbol_budget = settings.scheduler_us_priority_ohlc_max_symbols
        if symbol_budget is None:
            symbol_budget = max(1, len(set(list_us_priority_ohlc_symbols(db)).union(required_symbols)))
        call_budget = settings.scheduler_us_priority_ohlc_max_external_calls
        if call_budget is None:
            call_budget = symbol_budget * settings.scheduler_us_priority_ohlc_max_provider_attempts
        request = {
            "max_runtime_seconds": settings.scheduler_us_priority_ohlc_max_runtime_seconds,
            "max_symbols": symbol_budget,
            "max_external_calls": call_budget,
            "max_provider_attempts": (
                settings.scheduler_us_priority_ohlc_max_provider_attempts
            ),
            "cursor_symbol": cursor_symbol,
            "required_symbols": required_symbols,
            "continuation_remaining_count": remaining,
            "expected_trade_date": expected_date,
            "prior_pass_job_id": latest_completed.id if continuation else None,
        }
        if (same_session and not continuation and remaining is None and latest_completed is not None
                and latest_completed.status == "success" and latest_completed.target == "priority-research"
                and isinstance(previous_result.get("pass_audit"), dict)
                and previous_result["pass_audit"].get("input_revision")):
            request["reference_pass_job_id"] = latest_completed.id
        if interrupted:
            request["interrupted_job_ids"] = [job_id for job_id, in db.query(JobRun.id).filter(
                JobRun.job_type == US_PRIORITY_OHLC_RECONCILE_JOB_TYPE,
                JobRun.target == "priority-research", JobRun.status == "error",
                JobRun.error_message == latest_completed.error_message, JobRun.ended_at == latest_completed.ended_at,
                func.json_extract(JobRun.request_json, "$.expected_trade_date") == expected_date,
            ).order_by(JobRun.id)]
        job, created = job_service.enqueue_job(
            db=db,
            job_type=US_PRIORITY_OHLC_RECONCILE_JOB_TYPE,
            target="priority-research",
            request=request,
            progress_total=1,
            message="Queued by bounded priority US OHLC continuity scheduler.",
            task=backfill_tasks.run_us_priority_ohlc_reconcile_job,
            task_args=(
                request["max_runtime_seconds"],
                request["cursor_symbol"],
                request["max_symbols"],
                request["max_external_calls"],
                request["max_provider_attempts"],
                request["required_symbols"],
                request["continuation_remaining_count"],
                request["expected_trade_date"],
            ),
        )
        logger.info(
            "Priority US OHLC reconcile %s job_id=%s.",
            "queued" if created else "deduped",
            job.id,
        )
    except Exception:
        logger.exception("Failed to enqueue priority US OHLC continuity audit.")
    finally:
        db.close()


def _add_us_priority_ohlc_reconcile_job(scheduler: Any) -> bool:
    if not settings.enable_us_priority_ohlc_scheduler:
        return False
    scheduler.add_job(
        enqueue_us_priority_ohlc_reconcile,
        trigger="interval",
        seconds=min(settings.scheduler_us_priority_ohlc_continuation_interval_seconds,
                    max(int(settings.scheduler_us_priority_ohlc_interval_minutes), 5) * 60),
        id="us_priority_ohlc_reconcile",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=(
            datetime.now(_timezone())
            + timedelta(
                seconds=max(
                    int(settings.scheduler_us_priority_ohlc_startup_delay_seconds),
                    0,
                )
            )
        ),
    )
    return True


def _add_us_index_data_repair_gate(scheduler: Any) -> bool:
    if not settings.enable_us_index_data_repair_gate:
        return False
    scheduler.add_job(
        enqueue_us_index_data_repair_gate,
        trigger="interval",
        minutes=int(settings.scheduler_us_index_data_repair_interval_minutes),
        id="us_index_data_repair_gate",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=(
            datetime.now(_timezone())
            + timedelta(
                seconds=int(
                    settings.scheduler_us_index_data_repair_startup_delay_seconds
                )
            )
        ),
    )
    return True


def _fixed_swing_source_versions(basis, stock_ids, timeframes, cached_inputs):
    """Fence the evidence consumed by this fixed stock, including unpublished corrections."""
    from sqlalchemy import func, select
    from fastapi.encoders import jsonable_encoder
    from app.db.models import StockMaster, TaiwanPriceMapSnapshot as Map
    from app.market.exchange_calendar_cache import exchange_calendar_read_scope
    from app.market.next_session_plan import _target_session_state
    from app.market.price_map_snapshot_repository import (
        price_map_target_state_changed, read_input_revisions, read_price_map_dependency_fingerprint,
        read_price_map_external_revision,
    )
    from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.trading_calendar import TAIWAN_TZ, next_taiwan_trading_day, previous_taiwan_trading_day
    from app.market.tw_bar_service import taiwan_bar_read_scope
    from app.market.tw_corporate_events import _event_semantics, get_taiwan_stock_event_history
    from app.market.tw_swing_screening import SwingScreenRequest, _read_institutional
    from app.research.fixed_postclose import _fundamentals
    from app.research.trade_proposal import content_hash

    now = datetime.now(TAIWAN_TZ)
    parameters = get_technical_analysis_parameters()
    external = read_price_map_external_revision()
    versions = {}
    with SessionLocal() as db, exchange_calendar_read_scope(), taiwan_bar_read_scope():
        generations = read_input_revisions(db, stock_ids)
        venues = dict(db.execute(select(StockMaster.stock_id, StockMaster.market)
            .where(StockMaster.stock_id.in_(stock_ids))).all())
        snapshots = {(row.stock_id, row.timeframe): row for row in db.execute(select(
            Map.stock_id, Map.timeframe, Map.status, Map.error_code, Map.input_revision, Map.corporate_revision,
            Map.methodology_version, Map.parameter_revision, Map.published_at,
            func.json_extract(Map.payload_json, "$.dependency_fingerprint").label("fingerprint"),
            func.json_extract(Map.payload_json, "$.candidate.target_trade_date").label("target"),
        ).where(Map.stock_id.in_(stock_ids), Map.timeframe.in_(timeframes), Map.basis_date == basis))}
        days = [previous_taiwan_trading_day(basis)]
        while len(days) < 5:
            days.append(previous_taiwan_trading_day(days[-1], include_value=False))
        for stock in stock_ids:
            frames = {}
            for timeframe in timeframes:
                row = snapshots.get((stock, timeframe))
                target = date.fromisoformat(row.target) if row and row.target else next_taiwan_trading_day(basis)
                hint = (generations.get(stock, 0), external, parameters.revision, venues.get(stock),
                        _target_session_state(target, now))
                cache_key = (basis, stock, timeframe)
                if (row and row.fingerprint and row.input_revision == hint[0] and row.corporate_revision == external
                        and row.parameter_revision == parameters.revision and row.methodology_version == METHODOLOGY_VERSION
                        and not price_map_target_state_changed(target, row.published_at, now)):
                    actual = row.fingerprint
                elif cache_key in cached_inputs and cached_inputs[cache_key][0] == hint:
                    actual = cached_inputs[cache_key][1]
                else:
                    actual = read_price_map_dependency_fingerprint(db, stock_id=stock, timeframe=timeframe,
                        basis_date=basis, parameters=parameters, cutoff=now)
                cached_inputs[cache_key] = (hint, actual)
                frames[timeframe] = (actual, row.fingerprint, row.status, row.error_code) if row else (actual, None)
            request = SwingScreenRequest(stock_ids=(stock,), as_of_trade_date=basis, requested_at=now)
            flow = _read_institutional(db, request, stock, tuple(reversed(days)))
            history = get_taiwan_stock_event_history(stock, market=venues.get(stock), date_to=basis, max_results=10, now=now)
            events = {field: history.get(field) for field in
                      ("total_count", "uncovered_event_types", "coverage_evidence_status", "result_complete")}
            events["results"] = [{**_event_semantics(item), "provider": item.get("provider"),
                                  "summary": item.get("summary"), "timing_status": item.get("timing_status")}
                                 for item in history["results"]]
            versions[stock] = content_hash(jsonable_encoder({"basis": str(basis), "parameters": parameters.revision, "frames": frames,
                "events": events, "institutional": flow.model_dump(mode="json"),
                "fundamentals": _fundamentals(db, stock, basis, now)}))
    return versions


def _taiwan_swing_source_versions(basis, stock_ids, *, timeframes=("daily",), include_snapshot_headers=True,
                                  fixed_scope=False, cached_inputs=None):
    """The rotation reads cheap wake hints; fixed research compares its selected evidence."""
    if fixed_scope:
        return _fixed_swing_source_versions(basis, stock_ids, timeframes,
            cached_inputs if cached_inputs is not None else {})
    from hashlib import sha256
    from sqlalchemy import select
    from app.db.models import TaiwanPriceMapSnapshot
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.tw_swing_prefilter import PREFILTER_POLICY
    with SessionLocal() as db:
        generations = read_input_revisions(db, list(stock_ids))
        headers = db.execute(select(TaiwanPriceMapSnapshot.stock_id, TaiwanPriceMapSnapshot.timeframe,
            TaiwanPriceMapSnapshot.input_revision, TaiwanPriceMapSnapshot.parameter_revision,
            TaiwanPriceMapSnapshot.corporate_revision, TaiwanPriceMapSnapshot.methodology_version,
            TaiwanPriceMapSnapshot.status, TaiwanPriceMapSnapshot.published_at).where(
                TaiwanPriceMapSnapshot.stock_id.in_(stock_ids), TaiwanPriceMapSnapshot.timeframe.in_(timeframes),
                TaiwanPriceMapSnapshot.basis_date == basis).order_by(
                    TaiwanPriceMapSnapshot.stock_id, TaiwanPriceMapSnapshot.timeframe)).all() if include_snapshot_headers else []
    snapshots = {}
    for row in headers:
        snapshots.setdefault(row[0], []).append(tuple(row[1:]))
    common = (str(basis), get_technical_analysis_parameters().revision, read_price_map_external_revision(), PREFILTER_POLICY)
    from app.jobs.taiwan_historical_input_repair import MID_SWING_READINESS_POLICY
    common += (MID_SWING_READINESS_POLICY,)
    return {symbol: sha256(json.dumps((common, generations.get(symbol, 0), snapshots.get(symbol)),
        default=str).encode()).hexdigest() for symbol in stock_ids}


def _read_research_checkpoint(path, *, historical_bytes=False):
    """Let HTTP threads run between symbols instead of decoding a whole market under the GIL."""
    if historical_bytes:
        # Preserve json.loads(bytes) encoding detection for archived revisions.
        raw = path.read_bytes()
        text = raw.decode(json.detect_encoding(raw), "surrogatepass")
        del raw
    else:
        text = path.read_text(encoding="utf-8")
    if len(text) < 1024 * 1024:
        return json.loads(text)
    decoder = json.JSONDecoder()
    # Use the stdlib object grammar at the root and its immediate maps (notably
    # deferred). Each symbol's nested payload still uses the fast C decoder.
    def member(doc, start):
        if doc[start:start + 1] == "{":
            return decoder.parse_object((doc, start + 1), True, decoder.raw_decode, None, None)
        return decoder.raw_decode(doc, start)

    start = json.decoder.WHITESPACE.match(text).end()
    if text[start:start + 1] != "{":
        return decoder.decode(text)
    data, end = decoder.parse_object((text, start + 1), True, member, None, None)
    end = json.decoder.WHITESPACE.match(text, end).end()
    if end != len(text):
        raise json.JSONDecodeError("Extra data", text, end)
    return data


def _checkpoint_json(value):
    from pydantic_core import to_json

    encoded = to_json(value, inf_nan_mode="constants")
    if b"NaN" in encoded or b"Infinity" in encoded:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return encoded


def _checkpoint_row_parts(state, unchanged):
    """Stream a full snapshot in the original key order, reusing unselected JSON rows."""
    yield b"{"
    for index, (name, value) in enumerate(state.items()):
        if index:
            yield b","
        if name != "deferred":
            yield _checkpoint_json({name: value})[1:-1]
            continue
        yield b'"deferred":{'
        for pos, (symbol, row) in enumerate(value.items()):
            if pos:
                yield b","
            encoded = unchanged.get(symbol)
            if encoded is None:
                encoded = _checkpoint_json({symbol: row})[1:-1]
                if symbol in unchanged:
                    unchanged[symbol] = encoded
            yield encoded
        yield b"}"
    yield b"}"


class _CheckpointBusy(PermissionError):
    """Persistence failed independently of the stock currently under review."""


def _write_taiwan_swing_checkpoint(path, value, *, unchanged=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    # Validate every new value before opening the temporary file. This is
    # always a self-contained snapshot, including full unfinished assessments.
    if unchanged:
        parts = tuple(_checkpoint_row_parts(value, unchanged))
        # Thousands of small writes release and reacquire the GIL while the
        # same process is ingesting bars. Buffer the identical byte sequence
        # without allocating a second full copy of the largest checkpoints.
        with temporary.open("wb", buffering=8 * 1024 * 1024) as stream:
            stream.writelines(parts)
    else:
        temporary.write_bytes(_checkpoint_json(value))
    # Windows readers/scanners may briefly deny replacement. Retry only this
    # atomic persistence step, never research/provider IO or the whole tick.
    for attempt, delay in enumerate((0.02, 0.05, 0.1, 0.2, 0.4, 0.8, None)):
        try:
            temporary.replace(path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33}:
                raise  # Preserve the prior checkpoint and surface real failure.
            if delay is None:
                raise _CheckpointBusy(str(exc)) from exc
            logger.warning("Taiwan research checkpoint replacement busy attempt=%s winerror=%s",
                           attempt + 1, exc.winerror)
            sleep(delay)


def _read_taiwan_swing_released(stock_ids, basis, cutoff):
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.tw_swing_screening import _daily_receipt
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market_data.contracts import BarFinalization
    with SessionLocal() as db:
        result = TaiwanOfficialDailyBarRepository(db, available_at=cutoff).load_market_universe(
            trade_date=basis, symbols=tuple(stock_ids), include_etf=False, max_rows=max(128, len(stock_ids) * 8))
    qualified = set()
    for bar in result.bars:
        receipt = _daily_receipt(bar.lineage)[0]
        if (bar.start_at.astimezone(TAIWAN_TZ).date() == basis
                and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
                and bar.lineage.event_at is not None and bar.lineage.event_at <= cutoff
                and receipt is not None and receipt <= cutoff):
            qualified.add(bar.instrument.symbol)
    reasons = {}
    for symbol, reason in result.rejection_reasons:
        reasons.setdefault(symbol, []).append(reason)
    return qualified, reasons


def _taiwan_swing_retryable(error):
    from requests.exceptions import ConnectionError as HttpConnectionError, Timeout as HttpTimeout
    from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
    return (isinstance(error, (TimeoutError, ConnectionError, HttpConnectionError, HttpTimeout, PoolTimeout))
            or isinstance(error, OperationalError) and any(
                value in str(error.orig).lower() for value in ("database is locked", "database is busy")))


def _screening_database_failure(item, error):
    """An aborted query is unfinished work, not a negative market assessment."""
    from sqlalchemy.exc import DBAPIError
    if not isinstance(error, DBAPIError):
        return False
    # Do not repeat an uncertain transaction on loss of the connection.
    uncertain = error.connection_invalidated
    item.update(reason="RESEARCH_DB_OUTCOME_UNKNOWN" if uncertain else "RESEARCH_DATABASE_ERROR",
                research_evaluated=False, detail_outcome="technical_failure", detail_data_unknown=True,
                quality_status="partial", retryable=not uncertain, detail_pending=not uncertain,
                operation_pending=False, source_change_pending=False,
                database_error={"type": type(error).__name__, "sqlstate": getattr(error.orig, "sqlstate", None)},
                database_failures=item.get("database_failures", 0) + 1)
    return True


def _direction_projection_failures(state):
    from app.research.trade_journal import failed_direction_projection
    return [symbol for symbol in state.get("universe_stock_ids", ())
            if failed_direction_projection(state.get("deferred", {}).get(symbol, {}).get("reason"))]


def _recover_direction_projection(directory, path, state, now):
    """Migrate only failed reads in this validated basis/settings checkpoint.

    Preserve the original bytes before the usual atomic claim. Crash before
    claim can only rediscover the same evidence under the same digest.
    """
    from hashlib import sha256
    affected = _direction_projection_failures(state)
    if not affected:
        return
    original = path.read_bytes()
    digest = sha256(original).hexdigest()
    archive = directory / "recovery" / f"{path.stem}-{digest}.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        temporary = archive.with_suffix(".tmp")
        temporary.write_bytes(original)
        temporary.replace(archive)
    if sha256(archive.read_bytes()).hexdigest() != digest:
        raise RuntimeError("RESEARCH_CHECKPOINT_ARCHIVE_MISMATCH")
    completed = set(state.get("completed_symbols", ()))
    state.setdefault("direction_read_recovery", []).append({
        "original": archive.relative_to(directory).as_posix(), "sha256": digest,
        "observed_at": now.isoformat(), "symbols": affected,
        "previous_completed_count": len(completed.intersection(affected)),
        "settings_revision": state.get("observation_settings_revision")})
    targets = set(affected)
    state["completed_symbols"] = [symbol for symbol in state["completed_symbols"] if symbol not in targets]
    state["status"] = "in_progress"
    for symbol in affected:
        item = state["deferred"][symbol]
        # Keep receipt/job references, previous assessments, counters and
        # frozen policy. Only this owner may validate them against current data.
        item.update(reason="DETAIL_PENDING", retryable=False, detail_pending=True,
                    research_evaluated=False, quality_status="partial", eod_qualified=None,
                    detail_outcome="technical_failure", detail_data_unknown=True,
                    source_change_pending=True, operation_pending=False, next_check_at=None,
                    version_recheck_reason="DIRECTION_PROJECTION_REPAIRED",
                    next_action="REEVALUATE_CHANGED_SOURCE")
    logger.info("Recovered failed proposal reads checkpoint=%s count=%s sha256=%s", path.name, len(affected), digest)


def _taiwan_swing_pending(item):
    if item["reason"] == "CURRENT_OFFICIAL_DAILY_NOT_QUALIFIED":
        return True  # Readiness polling does not spend a detailed-research attempt.
    return (
        item.get("operation_pending", False) or item.get("retryable", False)
        or item.get("lifecycle_pending", False)
        or item.get("detail_pending", False)
        or item.get("source_change_pending", False)
        or item["reason"] in {"UNFINISHED_BATCH", "TICK_TIME_BUDGET"})


def _taiwan_swing_admission_interrupted(item, error):
    """Known lifecycle interruption is unfinished work, never a market verdict."""
    from app.jobs.service import JobAdmissionClosed
    if not isinstance(error, JobAdmissionClosed):
        return False
    item.update(lifecycle_pending=True, operation_pending=True, detail_pending=True,
                retryable=False, quality_status="partial")
    return True


def _taiwan_swing_due(item, now):
    return _taiwan_swing_pending(item) and (not item.get("next_check_at")
        or datetime.fromisoformat(item["next_check_at"]) <= now)


def _taiwan_accepted_detail_ready(item, now):
    """Local work that can advance without a new source poll or retry timer."""
    local_reasons = {"DETAIL_PENDING", "UNFINISHED_BATCH", "TICK_TIME_BUDGET", "RESEARCH_SAMPLE_ONLY"}
    handoff = item.get("repair_handoff") or {}
    if handoff.get("status") == "pending":
        # An unseen receipt can invalidate a previous wait. After dispatch, a
        # pending receipt remembers the obligation; the normal retry owns time.
        if handoff.get("dispatched") is False:
            return True
        if (item.get("reason") not in local_reasons or item.get("retryable")
                or item.get("lifecycle_pending") or (item.get("repair") or {}).get("pending")):
            return _taiwan_swing_due(item, now)
        return True
    if (item.get("source_change_pending") and item.get("next_action") == "REEVALUATE_CHANGED_SOURCE"
            and _taiwan_swing_due(item, now)):
        return True
    return bool(item.get("prefilter_passed") and not item.get("lifecycle_pending")
                and item.get("reason") in local_reasons
                and (item.get("detail_pending") or item.get("source_change_pending"))
                and not (item.get("repair") or {}).get("pending"))


def _probe_taiwan_swing_versions(state, basis, now, *, source_versions=None):
    """Read stable result headers together, sweeping the universe on a policy change.

    Cursor and discovered due work are saved together by the existing claim.
    A crash before that save merely repeats this bounded read; no work is lost.
    """
    ids, records = state["universe_stock_ids"], state["deferred"]
    policy = state.get("readiness_policy")
    sweep = policy is not None and state.get("version_sweep_policy") != policy
    offset = state.get("version_probe_cursor", 0) % len(ids) if ids else 0
    selected, examined = [], 0
    pagesize = len(ids) if sweep else min(len(ids), settings.taiwan_swing_research_batch_size)
    while examined < pagesize:
        symbol = ids[(offset + examined) % len(ids)]
        item = records.get(symbol, {})
        if ((item.get("research_evaluated") or item.get("reason") in {"MID_SWING_HISTORY_BLOCKED", "MID_SWING_INPUT_BLOCKED"})
                and not _taiwan_swing_pending(item) and item["reason"] in {
                    "RESEARCH_EVALUATED", "NO_SETUP", "DATA_BLOCKED", "QUALITY_BLOCKED",
                    "MID_SWING_HISTORY_BLOCKED", "MID_SWING_INPUT_BLOCKED"}):
            selected.append(symbol)
        examined += 1
    cursor = (offset + examined) % len(ids) if ids else 0
    report = {"stock_ids": selected, "examined": examined, "changed": [], "daily_limit": [], "policy_sweep": sweep,
              "comparison": "source_revision_hints"}
    state["last_version_probe"] = report
    if not selected:
        state["version_probe_cursor"] = cursor
        if sweep:
            state["version_sweep_policy"] = policy
        return
    try:
        versions = (source_versions or _taiwan_swing_source_versions)(basis, selected)
    except Exception as error:
        report.update(error=type(error).__name__ + ":" + str(error)[:300], next_action="RETRY_BOUNDED_VERSION_PROBE")
        logger.exception("Taiwan research version probe failed basis=%s", basis)
        return  # Do not advance the probe cursor or block fresh-universe work.
    for symbol in selected:
        item, revision = records[symbol], versions[symbol]
        item["probed_input_revision"] = revision
        if revision == item.get("input_revision"):
            continue
        # The hint schedules a consumer read. Preserve the last result and
        # let its ordinary detail turn compare evidence after EOD qualification.
        item.update(quality_status="unknown", eod_qualified=None)  # New version is not yet qualified.
        item.update(source_change_pending=True, version_recheck_reason="SOURCE_VERSION_CHANGED",
                    next_check_at=now.isoformat(), next_action="REEVALUATE_CHANGED_SOURCE")
        report["changed"].append(symbol)
    state["version_probe_cursor"] = cursor
    if sweep:
        state["version_sweep_policy"] = policy


def read_swing_board(db, market, limit, stage="all", offset=0):
    from app.jobs.swing_rotation import read_board
    if market == "US":
        from app.us_market.trading_calendar import expected_us_daily_price_date
        from app.db.models import utc_now
        basis = expected_us_daily_price_date(now=utc_now())
    else:
        from app.market.taiwan_rules import expected_daily_research_date
        basis = expected_daily_research_date()
    return read_board(db, market, basis, limit, stage, offset)


def read_vegas_screen(signal):
    """Read the released session's rotation, including stocks with no Journal proposal."""
    from app.market.taiwan_rules import expected_daily_research_date
    from app.research.vegas_screen import project_screen

    basis = expected_daily_research_date()
    path = PROJECT_ROOT / "data" / "tw_swing_discovery_checkpoint" / "mid_swing" / f"{basis}.json"
    state = _read_research_checkpoint(path) if path.is_file() else {}
    return project_screen(state, basis, signal)


def _checkpoint_observation_assessment(assessment):
    """Completed checkpoint projection; frozen Journal evidence is never edited."""
    if not assessment or assessment.get("checkpoint_projection"):
        return assessment
    from app.research.trade_proposal import content_hash
    quality = {}
    for period, value in assessment.get("input_quality", {}).items():
        if (period == "canonical_series" and isinstance(value, dict) and value.get("series_revision")
                and isinstance(value.get("receipts"), list) and isinstance(value.get("days"), list)):
            quality[period] = {"series_revision": value["series_revision"],
                               "receipt_count": len(value["receipts"]), "day_count": len(value["days"])}
        elif isinstance(value, dict) and isinstance(value.get("day_states"), list):
            quality[period] = {key: item for key, item in value.items() if key != "day_states"}
            quality[period].update(day_states_count=len(value["day_states"]), day_states_included=False)
        else:
            quality[period] = value
    return {**assessment, "input_quality": quality,
            "checkpoint_projection": "completed_assessment_without_day_states.v1",
            "full_assessment_hash": content_hash(assessment)}


def _project_taiwan_swing_progress(state, now):
    from collections import Counter
    ids, records = state["universe_stock_ids"], state["deferred"]
    values = [records.get(symbol, {}) for symbol in ids]
    pending = [item for item in values if item and _taiwan_swing_pending(item)]
    considered = len(set(state.get("checked_symbols", [])) & set(ids))
    evaluated = sum(item.get("research_evaluated") is True for item in values)
    qualified = sum(item.get("eod_qualified") is True for item in values)
    scan_complete = state["cursor"] >= len(ids) and considered == len(ids)
    quality = ("complete" if ids and all(item.get("quality_status") == "complete"
        and item.get("eod_qualified") is True for item in values) else "partial" if any(
        item.get("eod_qualified") is not None or item.get("research_evaluated")
        or item.get("quality_status") == "partial" for item in values) else "unknown")
    state["scan_status"] = "completed" if scan_complete else "in_progress"
    state["quality_status"] = quality
    state["progress"] = {"universe": len(ids), "claimed": state["cursor"], "considered": considered,
        "official_eod_qualified": qualified,
        "official_eod_unqualified": sum(item.get("eod_qualified") is False for item in values),
        "official_eod_unknown": sum(item.get("eod_qualified") is None for item in values),
        "detailed_research_evaluated": evaluated,
        "research_status": "not_evaluated" if not evaluated else "evaluated" if evaluated == len(ids) else "sampled",
        "pending_recheck": len(pending), "deferred_due": sum(_taiwan_swing_due(item, now) for item in pending),
        "deferred_unknown": sum(item.get("quality_status", "unknown") == "unknown" for item in pending),
        "quality_unknown": sum(item.get("quality_status", "unknown") == "unknown" for item in values),
        "quality_status": quality, "sample_only": True}
    if state.get("strategy_profile") == "mid_swing":
        # Last research outcomes survive source changes; current qualification
        # and preparation failures must not be counted as those same outcomes.
        researched = [item for item in values if item.get("research_evaluated") is True]
        valid = [item for item in researched if item.get("detail_outcome") in {"valid_completed", "valid_no_setup"}]
        current_valid = [item for item in valid if item.get("quality_status") == "complete"
                         and item.get("eod_qualified") is True and not item.get("source_change_pending")]
        repaired = [(item.get("repair", {}).get("latest_job") or {}) for item in values
                    if (item.get("repair", {}).get("latest_job") or {}).get("repair_status") == "repaired"]
        expected_scope = "screening_daily" if state.get("version") == "tw.observation.rotation.v1" else "mid_swing"
        verified_repaired = [job for job in repaired if job.get("repair_scope") == expected_scope
                             and job.get("domain_observation_status") == "observed"
                             and job.get("requirement_identity") and job.get("dependency_fingerprint")
                             and (job.get("input_receipt") or {}).get("basis") == state.get("basis_trade_date")
                             and job["input_receipt"].get("requirement_identity") == job["requirement_identity"]
                             and job["input_receipt"].get("dependency_fingerprint") == job["dependency_fingerprint"]]
        state["progress"].update(
            outcome_count_semantics="last_research_result_with_current_qualification.v2",
            detail_not_attempted=sum(item.get("research_attempts", 0) == 0 for item in values),
            detail_attempted_without_result=sum(item.get("research_attempts", 0) > 0
                                                and not item.get("research_evaluated") for item in values),
            preparation_blocked=sum(not item.get("research_evaluated") and (
                item.get("detail_outcome") == "data_blocked" or item.get("reason") in {
                    "MID_SWING_HISTORY_BLOCKED", "MID_SWING_INPUT_BLOCKED"}) for item in values),
            valid_completed_current=len(current_valid),
            valid_completed_pending_recheck=len(valid) - len(current_valid),
            valid_no_setup_current=sum(item.get("detail_outcome") == "valid_no_setup" for item in current_valid),
            repair_repaired_unverified=len(repaired) - len(verified_repaired),
            unique_detail_attempted=sum(item.get("research_attempts", 0) > 0 for item in values),
            valid_completed=len(valid),
            valid_no_setup=sum(item.get("detail_outcome") == "valid_no_setup" for item in valid),
            data_blocked=sum(item.get("detail_outcome") == "data_blocked" for item in researched),
            data_unknown=sum(item.get("detail_data_unknown", False) for item in researched),
            detail_pending=sum(item.get("detail_pending", False) for item in values),
            repair_pending=sum(item.get("reason") == "MID_SWING_HISTORY_REPAIR_PENDING" for item in values),
            repair_repaired=len(verified_repaired),
            repair_failed=sum((item.get("repair", {}).get("latest_job") or {}).get("job_status") in {"error", "failed"}
                or (item.get("repair", {}).get("latest_job") or {}).get("continuation_status") == "owner_denied" for item in values),
            repair_operation_error=sum(bool((item.get("repair", {}).get("latest_job") or {}).get("current_operation_error")) for item in values),
            repair_historical_error=sum(bool((item.get("repair", {}).get("latest_job") or {}).get("historical_operation_error")) for item in values),
            repair_unresolved=sum(bool((item.get("repair", {}).get("latest_job") or {}).get("current_unresolved_operation")) for item in values),
            repair_historical_unresolved=sum(bool((item.get("repair", {}).get("latest_job") or {}).get("unresolved_operation_count")) for item in values),
            repair_observation_missing=sum(bool((item.get("repair", {}).get("latest_job") or {}))
                and (not (item.get("repair", {}).get("latest_job") or {}).get("observed_at")
                    or (item.get("repair", {}).get("latest_job") or {}).get("domain_observation_status") == "unknown") for item in values),
            repair_continuation_counts=dict(Counter((item.get("repair", {}).get("latest_job") or {}).get(
                "continuation_status", "not_observed") for item in values if item.get("repair"))),
            proposals_created=sum(item.get("proposals_created", 0) for item in values),
            proposals_deduplicated=sum(item.get("proposals_deduplicated", 0) for item in values))
        if state.get("version") == "tw.observation.rotation.v1" or any(
            "prefilter_passed" in item for item in values
        ):
            eligible = [item for item in values if item.get("prefilter_passed") is True]
            state["progress"].update(
                prefilter_passed=len(eligible),
                prefilter_excluded=sum(item.get("prefilter_passed") is False for item in values),
                prefilter_not_evaluated=sum("prefilter_passed" not in item for item in values),
                research_scope="liquidity_qualified_only",
                research_status=("evaluated" if eligible and all(item.get("research_evaluated") for item in eligible)
                    else "not_needed" if scan_complete and not eligible else "sampled" if evaluated else "not_evaluated"),
                detail_not_attempted=sum(item.get("research_attempts", 0) == 0 for item in eligible),
                observation_qualified=sum(bool((item.get("observation_assessment") or {}).get("qualified_directions")) for item in eligible))
    eligible = [item for item in values if item.get("prefilter_passed") is True]
    remaining = [item for item in eligible if not item.get("research_evaluated")
                 or item.get("detail_outcome") not in {"valid_completed", "valid_no_setup"}
                 or item.get("quality_status") != "complete" or item.get("eod_qualified") is not True
                 or item.get("source_change_pending") or item.get("detail_pending") or item.get("retryable")]
    runnable = [item for item in remaining if item.get("detail_pending") or item.get("retryable")
                or item.get("source_change_pending")]
    complete = scan_complete and not remaining and not pending
    state["sample_only"] = not complete
    state["progress"].update(sample_only=not complete, eligible_detail_remaining=len(remaining),
        eligible_detail_total=len(eligible), research_work_complete=complete,
        research_status="evaluated" if complete else "in_progress" if runnable else "waiting_data")
    # A terminal input blocker can be explained without calling it evaluated.
    # Unknown or unavailable preparation retains an explicit unresolved count.
    state["status"] = "in_progress" if not scan_complete or runnable else "waiting_data" if pending or remaining else "completed"



_taiwan_swing_research_lock = Lock()




def run_taiwan_mid_swing_research(*, now: datetime | None = None, scheduled: bool = False) -> dict:
    """Automatic research only; sizing is hypothetical, never an order."""
    return _run_locked_taiwan_swing_research(now=now, scheduled=scheduled)


def _run_locked_taiwan_swing_research(*, now, scheduled=False):
    # APScheduler max_instances protects its job; this also protects explicit
    # callers sharing the same process/checkpoint owner. No takeover or wait.
    if not _taiwan_swing_research_lock.acquire(blocking=False):
        return {"status": "DEFER", "reason": "RESEARCH_IN_FLIGHT", "execution_ready": False}
    try:
        return _run_taiwan_swing_research(now=now, scheduled=scheduled)
    finally:
        _taiwan_swing_research_lock.release()


def _taiwan_mid_swing_trade_basis(now: datetime) -> date:
    """Keep closed-day/overnight work on the last completed session.

    Trading-day daytime work keeps today's release gate. Calendar coverage
    and the research window are validated by the caller before any work.
    """
    from app.market.trading_calendar import (
        TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day,
        latest_completed_taiwan_session_date,
    )
    local = now.astimezone(TAIWAN_TZ)
    if (settings.taiwan_mid_swing_closed_day_continuation
            and has_taiwan_calendar_year(local.year)
            and (local.time() < time(8) or not is_taiwan_trading_day(local.date()))):
        return latest_completed_taiwan_session_date(local)
    return local.date() - timedelta(days=1) if local.time() < time(8) else local.date()


def _taiwan_mid_swing_request_inputs():
    from app.market.tw_swing_screening import SwingRiskBudget
    return dict(strategy_profile="mid_swing",
        horizon_sessions=settings.taiwan_mid_swing_research_horizon_sessions,
        risk=SwingRiskBudget(risk_budget_twd=settings.taiwan_mid_swing_research_risk_budget_twd,
            lot_size=settings.taiwan_mid_swing_research_lot_size,
            atr_multiple=settings.taiwan_mid_swing_research_atr_multiple,
            max_notional_twd=settings.taiwan_mid_swing_research_max_notional_twd),
        entry_validity_sessions=settings.taiwan_mid_swing_research_entry_validity_sessions)


def _checkpoint_screening_policy(state):
    """Recover only an exact stored revision, never today's settings as a guess."""
    from app.research.screening_frozen_settings import parse_frozen_settings
    revision = state.get("observation_settings_revision")
    raw = state.get("frozen_observation_settings")
    if raw is None:
        for item in state.get("deferred", {}).values():
            assessment = item.get("observation_assessment") or {}
            if revision and assessment.get("settings_revision") == revision:
                raw = assessment.get("settings")
                if raw is not None:
                    break
    if not revision or raw is None:
        raise ValueError("CHECKPOINT_FROZEN_SETTINGS_UNAVAILABLE")
    return parse_frozen_settings(raw, expected_revision=revision)


def _detach_archived_screening_assessments(directory, basis, state, revision):
    """Keep obsolete full payloads in their verified archive, not every current save."""
    pending = {symbol: assessment for symbol, item in state["deferred"].items()
        if isinstance(assessment := item.get("observation_assessment"), dict)
        and assessment.get("settings_revision") not in (None, revision)}
    detached = 0
    if not pending:
        return detached
    for path in sorted((directory / "previous-settings").glob(f"{basis}-*.json")):
        try:
            archived = _read_research_checkpoint(path)
            entries = archived["deferred"]
            if archived["basis_trade_date"] != str(basis) or not isinstance(entries, dict):
                continue
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("Research checkpoint archive unreadable: %s (%s)", path.name, type(error).__name__)
            continue
        for symbol, assessment in list(pending.items()):
            entry = entries.get(symbol)
            if not isinstance(entry, dict) or entry.get("observation_assessment") != assessment:
                continue  # No exact preserved copy: retain the only full result.
            item = state["deferred"][symbol]
            item["prior_assessment_checkpoint"] = {
                "path": path.relative_to(directory).as_posix(), "symbol": symbol,
                "settings_revision": assessment["settings_revision"],
            }
            item.pop("observation_assessment")
            pending.pop(symbol)
            detached += 1
        if not pending:
            break
    return detached


def _reopen_incomplete_screening(state):
    from app.research.observation_screening import incomplete_families
    if state.get("family_completion_checked"):
        return
    for item in state.get("deferred", {}).values():
        if (item.get("detail_outcome") in {"valid_no_setup", "valid_completed"} and
                incomplete_families(item.get("observation_assessment") or {})):
            item.update(detail_outcome="data_blocked", detail_data_unknown=True, quality_status="partial",
                research_evaluated=False, detail_pending=True, source_change_pending=True,
                reason="DETAIL_PENDING", next_check_at=None)
            state["status"] = "partial"
    state["family_completion_checked"] = True


# Negative hints expire on file replacement or a new reader process. A new
# release may know how to interpret an older frozen algorithm.
_checkpoint_reader_generation = uuid4().hex


def _select_taiwan_research_checkpoint(directory, current_basis, now):
    """Alternate current work and one durable historical checkpoint, under the owner lock.

    The small cursor stores scheduling hints only. The selected checkpoint is
    re-read and remains the sole work/evidence authority. Inspect one historical
    file at a time, stopping at the first actionable checkpoint in cursor order.
    """
    cursor_path = directory / "basis-rotation.json"
    rotation = json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {}
    resume = rotation.pop("resume_accepted_path", None)
    if not resume and rotation.get("last_slot_at") == now.replace(second=0, microsecond=0).isoformat():
        return None  # Duplicate timer entry cannot consume a second historical slot.
    candidates = sorted([p for p in directory.glob("????-??-??.json") if p.stem < str(current_basis)]
        + list((directory / "previous-settings").glob("*.json")))
    if not candidates:
        if resume:
            if resume != f"{current_basis}.json":
                rotation.pop("accepted_path", None)
            _write_taiwan_swing_checkpoint(cursor_path, rotation)
        return None
    selected = None
    resume_path = next((p for p in candidates if p.relative_to(directory).as_posix() == resume), None)
    if resume_path or (not resume and rotation.get("next_historical") and (directory / f"{current_basis}.json").exists()):
        after = rotation.get("after_path", "")
        paths = {p.relative_to(directory).as_posix(): p for p in candidates}
        skipped = {key: reason for key, reason in (rotation.get("unavailable") or {}).items() if key in paths}
        keys = ([resume] if resume_path else
                [key for key in paths if key > after] + [key for key in paths if key <= after])
        for key in keys:
            if job_service.job_admission_closed():
                break
            path = paths[key]
            if not resume_path:
                rotation["after_path"] = key
            state = None  # Release a skipped document before opening the next one.
            stamp = None
            try:
                info = path.stat()
                stamp = [_checkpoint_reader_generation, info.st_ino, info.st_mtime_ns, info.st_size]
                if not resume_path and (skipped.get(key) or {}).get("stamp") == stamp:
                    continue
                skipped.pop(key, None)
                state = _read_research_checkpoint(path, historical_bytes=True)
                if not isinstance(state, dict):
                    raise ValueError("CHECKPOINT_FORMAT_INVALID")
                basis = date.fromisoformat(state["basis_trade_date"])
                _reopen_incomplete_screening(state)
                if (basis > current_basis or state.get("version") != "tw.observation.rotation.v1"
                        or (state.get("status") == "completed" and not _direction_projection_failures(state))):
                    continue
                policy = _checkpoint_screening_policy(state)
                contract = state["research_contract"]
                if not isinstance(contract, dict):
                    raise ValueError("CHECKPOINT_RESEARCH_CONTRACT_UNAVAILABLE")
                from app.market.tw_swing_prefilter import SwingDiscoveryRequest
                SwingDiscoveryRequest(as_of_trade_date=basis, requested_at=now,
                    **{k: v for k, v in contract.items() if k != "strategy_version"})
                selected = (path, state, policy)
                break
            except (OSError, ValueError, KeyError, TypeError) as error:
                failure = {"checkpoint": key, "reason": str(error), "observed_at": now.isoformat()}
                if str(error) in {"CHECKPOINT_FROZEN_SETTINGS_UNAVAILABLE", "FROZEN_SCREENING_ALGORITHM_UNSUPPORTED"}:
                    failure["stamp"] = stamp
                skipped[key] = failure
        if skipped:
            rotation["unavailable"] = skipped
            rotation["blocked"] = list(skipped.values())[-1]
        else:
            rotation.pop("unavailable", None)
            rotation.pop("blocked", None)
    if resume and resume != f"{current_basis}.json" and not selected:
        rotation.pop("accepted_path", None)
    if resume_path and selected:
        # This is the returned execution of an already accepted checkpoint.
        # The next historical turn still belongs to the ordinary rotation,
        # including when both callbacks occur within the same clock minute.
        rotation.update(next_historical=True, last_slot_at=None)
    else:
        rotation.update(next_historical=selected is None, last_slot_at=now.replace(second=0, microsecond=0).isoformat())
    _write_taiwan_swing_checkpoint(cursor_path, rotation)
    return selected


def _run_taiwan_swing_research(*, now, scheduled=False):
    """One released-day batch for current strategy observations, using the existing checkpoint owner."""
    from app.market.taiwan_rules import taiwan_daily_price_release_at
    from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day, latest_completed_taiwan_session_date

    now = (now or datetime.now(TAIWAN_TZ)).astimezone(TAIWAN_TZ)
    basis = _taiwan_mid_swing_trade_basis(now)
    if (not all(has_taiwan_calendar_year(year) for year in range(basis.year, now.year + 1))
            or not is_taiwan_trading_day(basis)):
        return {"status": "NO_SESSION", "basis_trade_date": str(basis), "reason": "NO_VERIFIED_TRADING_SESSION"}
    if now < taiwan_daily_price_release_at(basis):
        return {"status": "WAIT_RELEASE", "basis_trade_date": str(basis), "next_action": "WAIT_OFFICIAL_RELEASE"}
    closed_day_continuation = (settings.taiwan_mid_swing_closed_day_continuation and (not is_taiwan_trading_day(now.date())))
    if not closed_day_continuation and time(7, 30) < now.time() < time(15, 45):
        return {"status": "DEFER", "basis_trade_date": str(basis), "reason": "OUTSIDE_RESEARCH_WINDOW"}
    if latest_completed_taiwan_session_date(now) != basis:
        return {"status": "WAIT_DATA", "basis_trade_date": str(basis), "reason": "LATEST_COMPLETED_SESSION_NOT_TODAY"}
    from app.jobs.service import require_job_admission, JobAdmissionClosed
    try:
        require_job_admission()
    except JobAdmissionClosed:
        # Closed lifecycle cannot perform preparation. Preserve the exact
        # checkpoint and let its successor's normal tick resume it.
        return {"status": "DEFER", "reason": "JOB_ADMISSION_CLOSED", "basis_trade_date": str(basis)}
    current_basis = basis
    directory = PROJECT_ROOT / "data" / "tw_swing_discovery_checkpoint" / "mid_swing"
    from app.jobs.tw_fixed_research import dispatch_day
    fixed_error = None
    try:
        fixed = dispatch_day(factory=SessionLocal, basis=basis, now=now, directory=directory,
            write_checkpoint=_write_taiwan_swing_checkpoint, scheduled=scheduled)
        logger.info("Fixed post-close dispatch scheduled=%s result=%s", scheduled, fixed)
    except JobAdmissionClosed:
        return {"status": "DEFER", "reason": "JOB_ADMISSION_CLOSED", "basis_trade_date": str(basis)}
    except Exception as exc:
        fixed_error = type(exc).__name__ + ":" + str(exc)[:240]
        logger.exception("Fixed post-close slot unavailable; continuing scheduled market rotation")
    if job_service.job_admission_closed():
        return {"status": "DEFER", "reason": "JOB_ADMISSION_CLOSED", "basis_trade_date": str(basis)}
    historical = _select_taiwan_research_checkpoint(directory, current_basis, now)
    result = _run_taiwan_research_checkpoint(directory, current_basis, historical, now, scheduled, fixed_error)
    if scheduled:
        cursor_path = directory / "basis-rotation.json"
        rotation = json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {}
        selected = historical[0].relative_to(directory).as_posix() if historical else f"{current_basis}.json"
        accepted = rotation.get("accepted_path")
        if result.get("continue_accepted_work"):
            if accepted != selected:
                rotation["accepted_path"] = selected
                _write_taiwan_swing_checkpoint(cursor_path, rotation)
        elif accepted and not job_service.job_admission_closed():
            if accepted != selected:
                # The fair turn polled a different basis. Return once to the
                # participant that made progress; it rereads its own checkpoint.
                rotation["resume_accepted_path"] = accepted
                result = {**result, "continue_accepted_work": True, "resume_accepted_path": accepted}
            else:
                rotation.pop("accepted_path")
            _write_taiwan_swing_checkpoint(cursor_path, rotation)
    return result


def _taiwan_detail_turns(handoffs, repairs, first_reads, *, after, unattempted=(), rechecks=()):
    """Preserve each owner's cursor order through both selection and scoring.

    A due provider job can take the entire slice. Rotate from the last actual
    start, never from the tail of a batch that may only have been claimed.
    """
    from itertools import zip_longest

    lanes = ("handoff", "repair", "first_read", "unattempted", "recheck")
    start = (lanes.index(after) + 1) % len(lanes) if after in lanes else 0
    claimed = set()
    groups = {}
    for lane, symbols in zip(lanes, (handoffs, repairs, first_reads, unattempted, rechecks)):
        groups[lane] = [s for s in dict.fromkeys(symbols) if s not in claimed]
        claimed.update(groups[lane])
    order = lanes[start:] + lanes[:start]
    turns = {}
    for group in zip_longest(*(groups[lane] for lane in order)):
        for lane, symbol in zip(order, group):
            if symbol is not None:
                turns[symbol] = (len(turns), lane)
    return turns


def _run_taiwan_research_checkpoint(directory, current_basis, historical, now, scheduled, fixed_error):
    from bisect import bisect_right
    from time import monotonic
    from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day
    from app.market.tw_universe import list_taiwan_stock_universe
    from app.market.tw_swing_prefilter import SwingDiscoveryRequest, build_tw_swing_discovery_snapshot, observation_preparation_candidate
    from app.research import observation_screening
    from app.jobs.taiwan_historical_input_repair import (
        prepare_taiwan_mid_swing_history, read_due_mid_swing_history_repairs, read_mid_swing_repaired_handoffs)
    from app.jobs.taiwan_swing_scoring import consume_score, ordered_scores
    from app.market.price_map_snapshot_repository import read_input_revisions
    basis = current_basis
    request_inputs = _taiwan_mid_swing_request_inputs()
    with SessionLocal() as db:
        observation_policy = observation_screening.read_settings(db)
    if historical:
        historical_path, historical_state, observation_policy = historical
        basis = date.fromisoformat(historical_state["basis_trade_date"])
        if not has_taiwan_calendar_year(basis.year) or not is_taiwan_trading_day(basis):
            return {"status": "BLOCKED", "basis_trade_date": str(basis), "reason": "NO_VERIFIED_TRADING_SESSION"}
        request_inputs = {k: v for k, v in historical_state["research_contract"].items() if k != "strategy_version"}
    screening_policy = observation_policy.screening
    request_inputs["minimum_turnover_twd"] = screening_policy.minimum_turnover_twd
    timeframes = ("daily",)
    source_versions = lambda basis, ids: _taiwan_swing_source_versions(basis, ids,
        timeframes=timeframes, include_snapshot_headers=True)
    contract = None
    from app.research.mid_swing import STRATEGY_VERSION
    # Reuse the typed request's canonical serialization, never an untyped
    # second sizing contract. Changing it mid-session requires next basis.
    configured_request = SwingDiscoveryRequest(as_of_trade_date=basis, requested_at=now, **request_inputs)
    contract = {"strategy_version": STRATEGY_VERSION, **configured_request.model_dump(mode="json",
        include={"strategy_profile", "horizon_sessions", "risk", "entry_validity_sessions"})}
    version = "tw.observation.rotation.v1"
    path = historical_path if historical else directory / f"{basis}.json"
    previous = historical_state if historical else _read_research_checkpoint(path) if path.exists() else None
    if (previous and previous.get('version') == 'tw.mid_swing.rotation.v1' and (previous.get('basis_trade_date') == str(basis)) and (previous.get('strategy_profile') == 'mid_swing')):
        retired = directory / "retired"
        retired.mkdir(parents=True, exist_ok=True)
        path.replace(retired / f"{basis}-{datetime.now(TAIWAN_TZ).strftime('%H%M%S%f')}.json")
        previous = None
    if previous and (previous.get('basis_trade_date') != str(basis) or (previous.get('version') != version or previous.get('research_contract') != contract)):
        return {"status": "BLOCKED", "basis_trade_date": str(basis),
                "reason": "CHECKPOINT_CONTRACT_MISMATCH", "next_action": "REVIEW_CHECKPOINT_OR_WAIT_NEXT_BASIS"}
    if previous and previous.get("version") == version:
        state = previous
    else:
        with SessionLocal() as db:
            stocks = list_taiwan_stock_universe(db, markets=("TWSE", "TPEX"))
            universe = [stock.stock_id for stock in stocks]
        older = sorted(p for p in directory.glob("????-??-??.json") if p.stem < str(basis))
        rotation_after = None
        repair_rotation_after = ""
        carried = {}
        if older:
            old = _read_research_checkpoint(older[-1])
            if old.get('version') == version and old.get('research_contract') == contract and (old.get('basis_trade_date') == older[-1].stem):
                old_ids, old_cursor = old.get("universe_stock_ids", []), old.get("cursor", 0)
                if old_ids and old_cursor:
                    rotation_after = old_ids[min(old_cursor, len(old_ids)) - 1]
                repair_rotation_after = old.get("repair_cursor_stock", "")
                detail_offset = old.get("detail_cursor", old_cursor) % len(old_ids) if old_ids else 0
                for symbol in old_ids[detail_offset:] + old_ids[:detail_offset]:
                    item = old.get("deferred", {}).get(symbol, {})
                    if (not item.get("research_evaluated") or _taiwan_swing_pending(item)) and symbol in universe:
                        carried[symbol] = {"reason": "UNFINISHED_BATCH", "research_attempts": 0,
                            "detail_pending": True, "prior_basis": {"basis_trade_date": old["basis_trade_date"],
                                **{key: item.get(key) for key in ("reason", "research_attempts", "repair", "proposal_refs")}},
                            "repair": item.get("repair", {})}
                old.update(next_basis=str(basis), next_action="CONTINUE_ORIGINAL_BASIS_IN_ROTATION")
                _write_taiwan_swing_checkpoint(older[-1], old)
        offset = bisect_right(universe, rotation_after) if rotation_after else 0
        universe = universe[offset:] + universe[:offset]
        if carried:
            universe = [*carried, *(symbol for symbol in universe if symbol not in carried)]
        state = {"version": version, "basis_trade_date": str(basis),
            "universe_stock_ids": universe, "cursor": 0, "recheck_cursor": 0,
            "checked_symbols": [], "completed_symbols": [], "deferred": carried, "repair_attempts": {}, "errors": [],
            "rotation_after": rotation_after, "status": "in_progress", "sample_only": True}
        state.update(strategy_profile="mid_swing", research_contract=contract, research_only=True,
                     repair_cursor_stock=repair_rotation_after)
        if previous:
            state["legacy_checkpoint"] = previous
    interval = settings.taiwan_swing_research_interval_minutes
    continuing = scheduled and (state.get("last_result") or {}).get("continue_accepted_work")
    if not continuing and state.get("last_tick_at") and now < datetime.fromisoformat(state["last_tick_at"]).replace(second=0, microsecond=0) + timedelta(minutes=interval):
        return {"status": "DEFER", "reason": "NEXT_SCHEDULER_WINDOW", "basis_trade_date": str(basis)}
    from app.jobs.taiwan_historical_input_repair import MID_SWING_READINESS_POLICY
    if state.get("readiness_policy") != MID_SWING_READINESS_POLICY:
        # Revisit stable old-policy results through the bounded header probe;
        # retain the main cursor, evidence, repair ledger and attempt caps.
        state.update(readiness_policy=MID_SWING_READINESS_POLICY, version_probe_cursor=0)
    size = settings.taiwan_swing_research_batch_size
    ids, deferred = state["universe_stock_ids"], state["deferred"]
    _recover_direction_projection(directory, path, state, now)
    _reopen_incomplete_screening(state)
    observation_revision = observation_policy.revision
    if state.get("observation_settings_revision") != observation_revision:
        if state.get("observation_settings_revision") and state.get("deferred"):
            preserved = directory / "previous-settings" / f"{basis}-{state['observation_settings_revision']}.json"
            if not preserved.exists():
                # Preserve unfinished original settings before current-policy
                # reevaluation; it receives its own turn in this same owner.
                _write_taiwan_swing_checkpoint(preserved, state)
        for item in deferred.values():
            if screening_policy is not None or item.get("prefilter_passed") is True:
                item.update(research_attempts=0, research_evaluated=False, detail_pending=True,
                            source_change_pending=True, next_check_at=None, reason="DETAIL_PENDING")
        state["observation_settings_revision"] = observation_revision
    state["frozen_observation_settings"] = observation_policy.model_dump(mode="json")
    state["research_evaluation_context"] = {
        "mode": "historical_reconstruction" if historical else "current_basis",
        "basis_trade_date": str(basis), "knowledge_cutoff": now.isoformat(),
        "settings_revision": observation_revision,
        "limitation": "CURRENT_CACHE_KNOWLEDGE_NOT_ORIGINAL_RECEIPT_TIME_BACKTEST" if historical else None,
    }
    if not historical:
        state["archived_assessments_detached"] = _detach_archived_screening_assessments(
            directory, basis, state, observation_revision)
    stable = {"RESEARCH_EVALUATED", "DATA_BLOCKED", "NO_SETUP", "QUALITY_BLOCKED"}
    for symbol, item in deferred.items():
        item.setdefault("research_evaluated", symbol in state["completed_symbols"] and item["reason"] in stable)
        if item.get("research_evaluated") and item.get("observation_assessment"):
            item["observation_assessment"] = _checkpoint_observation_assessment(item["observation_assessment"])
        if item['reason'].startswith('JobAdmissionClosed:') and not item['research_evaluated']:
            # Additive migration for the known old catch, retaining reason,
            # attempts, Job ID and source revision. Other errors stay terminal.
            item.update(lifecycle_pending=True, detail_pending=True, operation_pending=True)
        if (item["reason"].startswith(("PermissionError:[WinError 5]", "PermissionError:[WinError 32]",
                                      "PermissionError:[WinError 33]"))
                and path.with_suffix(".tmp").name in item["reason"] and path.name in item["reason"]
                and " -> " in item["reason"]):
            item.update(reason="UNFINISHED_BATCH", detail_pending=True, source_change_pending=True)
        if not item.get('research_evaluated') and item['reason'] in {'RESEARCH_SAMPLE_ONLY', 'UNFINISHED_BATCH', 'TICK_TIME_BUDGET'}:
            item["detail_pending"] = True
        if (item["reason"] == "RESEARCH_SAMPLE_ONLY" and item.get("research_evaluated")
                and item.get("prefilter_passed") and not _taiwan_swing_pending(item)):
            # A previous EOD-only pass could overwrite the reason and revision
            # of a completed detail without checking its new inputs. Neither
            # the version probe nor the due queue would ever pick it again.
            item.update(detail_pending=True, source_change_pending=True,
                        version_recheck_reason="SAMPLE_ONLY_RECHECK_REQUIRED")
        if (item.get("reason", "").startswith("OperationalError:(sqlite3.OperationalError) database is locked")
                and not item.get("research_evaluated")):
            item.update(retryable=True, detail_pending=True, operation_pending=False)
        # Preserve readable R1 checkpoints without inventing EOD qualification
        # from checked_symbols or treating every textual error as transient.
        if "retryable" not in item:
            item["retryable"] = item["reason"].startswith(("TimeoutError:", "ReadTimeout:", "ConnectTimeout:", "ConnectionError:"))
        if _taiwan_swing_pending(item):
            item.setdefault("next_check_at", now.isoformat())
        else:
            item["next_check_at"] = None
    performance_started = perf_counter()
    performance = {"scope": "tick_before_final_checkpoint", "stages": {},
                   "history_pending_reused": 0, "external_steps_submitted": 0}
    stage_counts = performance["stage_counts"] = dict(selected=0, eod_qualified=0,
        prefilter_rows=0, preparation_candidates=0, shortlisted=0, history_pending=0,
        required_snapshots=0, snapshot_pending=0, research_started=0, research_completed=0)

    def measured(stage, operation, *args, **kwargs):
        started = perf_counter()
        row = performance["stages"].setdefault(stage, {"calls": 0, "elapsed_seconds": 0.0})
        row["calls"] += 1
        try:
            result = operation(*args, **kwargs)
            if stage == "history_prepare":
                performance["external_steps_submitted"] += result.get("reserved_operations", int(bool(result.get("submitted"))))
                performance["history_pending_reused"] += int(
                    result.get("status") == "active" and result.get("canonical_read_observed") is False)
            return result
        finally:
            row["elapsed_seconds"] = round(row["elapsed_seconds"] + perf_counter() - started, 6)

    deadline = monotonic() + settings.taiwan_swing_research_time_budget_seconds
    if job_service.job_admission_closed():
        return {"status": "DEFER", "reason": "JOB_ADMISSION_CLOSED", "basis_trade_date": str(basis)}
    measured("version_probe", _probe_taiwan_swing_versions, state, basis, now,
             source_versions=source_versions)
    offset = state["recheck_cursor"] % len(ids) if ids else 0
    primary = state["cursor"] < len(ids)
    handoffs = []
    if deferred:
        with SessionLocal() as db:
            handoffs = measured("job_selection", read_mid_swing_repaired_handoffs, db, records=deferred, limit=size,
                basis=basis, repair_scope="screening_daily",
                after_stock=state.get("repair_handoff_cursor_stock", ""))
    handoff_priority = []
    typed_handoffs = set()
    for handoff in handoffs:
        symbol = handoff["stock_id"]
        state["repair_handoff_cursor_stock"] = symbol
        item = deferred[symbol]
        previous_handoff = item.get("repair_handoff") or {}
        token = handoff.get("receipt_token")
        same_input = (previous_handoff.get("receipt_token") == token and
                      (token is not None or previous_handoff.get("job_id") == handoff["job_id"]))
        if not same_input:
            item["repair_handoff"] = {**handoff, "status": "pending", "observed_at": now.isoformat(),
                                      "dispatched": False}
        if _taiwan_accepted_detail_ready(item, now):
            handoff_priority.append(symbol)
            if token:
                typed_handoffs.add(symbol)
    repair_priority = []
    obligations = {}
    if deferred and settings.taiwan_swing_research_external_calls > 0 and not job_service.job_admission_closed():
        with SessionLocal() as db:
            probe = measured("job_selection", read_due_mid_swing_history_repairs, db, stock_ids=[s for s in ids if s in deferred],
                now=now, basis=basis, repair_scope="screening_daily", after_stock=state.get("repair_cursor_stock", ""),
                limit=size)
        state["last_repair_probe"] = probe
        repair_priority = probe["stock_ids"]
        obligations = probe.get("obligations", {})
        # Advance even if the first due symbol is no longer in the universe's
        # liquidity selection. Otherwise it can consume every later IO turn.
        state["repair_cursor_stock"] = repair_priority[0] if repair_priority else probe["after_stock"]
    due_capacity = size // 2 if primary else size
    if size == 1 and primary:
        # A one-stock window cannot split. Alternate when both have work.
        due_capacity = int(bool((state.get("last_batch") or {}).get("new_stock_ids")))
    # A carried symbol can finish in the due lane before the primary cursor
    # reaches it. Only unseen symbols belong to the first-pass window. The
    # normal due, source-version and repair checks still own repeat work.
    checked = set(state.get("checked_symbols", ()))
    window = set(ids[state["cursor"]:state["cursor"] + size]) - checked if primary else set()
    due = [s for s in ids[offset:] + ids[:offset] if s in deferred and (
           _taiwan_swing_due(deferred[s], now) or continuing and _taiwan_accepted_detail_ready(deferred[s], now))
           and s not in window]
    # A failed projection never completed its first decision. Return it to
    # that turn alongside repair IO, ahead of optional version rechecks.
    # A prior tick's "pending" receipt is not an active-job assertion.
    # The due time above, actual JobRun and canonical reader govern a retry.
    # Later version probes can change the immediate reason, but never erase
    # the original recovery obligation.
    recovered = {s for batch in state.get("direction_read_recovery", ()) for s in batch["symbols"]}
    failed_reads = {s for s in due if s in recovered and not deferred[s].get("research_evaluated")
                    and deferred[s].get("detail_pending") and _taiwan_swing_due(deferred[s], now)}
    # A ready assessment interrupted before append is an unfinished first
    # result too. Give it the same rotation as a failed read, ahead of optional
    # rescoring. The original retry time, liquidity and dependency checks apply.
    interrupted = {s for s in due if not deferred[s].get("research_evaluated")
                   and deferred[s].get("detail_pending") and _taiwan_swing_due(deferred[s], now)
                   and (saved := deferred[s].get("observation_assessment"))
                   and not saved.get("checkpoint_projection") and saved.get("decision_usable")
                   and saved.get("settings_revision") == observation_revision
                   and saved.get("stock_id") == s and saved.get("basis_date") == str(basis)}
    # Interleave both kinds of unfinished work in cursor order. A backlog of
    # hundreds of new reads must not strand full assessments on disk for days.
    first_rank = {}
    for group in (interrupted, failed_reads - interrupted):
        first_rank.update({s: i for i, s in enumerate(s for s in due if s in group)})
    due.sort(key=lambda s: first_rank.get(s, len(ids)))
    # After the universe pass, a wave of changed input versions can take
    # many ticks to traverse. Alternate previously qualified first attempts
    # with the original due rotation, including when a tick only starts one.
    unattempted = [s for s in due if deferred[s].get("detail_pending")
                   and deferred[s].get("prefilter_passed") and not deferred[s].get("research_evaluated")
                   and not deferred[s].get("research_attempts") and s not in first_rank
                   and deferred[s]["reason"] == "DETAIL_PENDING"] if not primary and len(due) > size else []
    priority = _taiwan_detail_turns(
        sorted(handoff_priority, key=lambda s: s not in typed_handoffs),
        repair_priority, (s for s in due if s in first_rank), after=state.get("last_detail_turn"),
        unattempted=unattempted, rechecks=due if unattempted else ())
    due = list(dict.fromkeys([*priority, *due]))[:due_capacity]
    detail_due = {s for s in due if deferred[s].get("retryable") or deferred[s].get("operation_pending")
                  or deferred[s].get("source_change_pending")
                  or deferred[s].get("detail_pending")
                  or s in handoff_priority or s in repair_priority
                  or deferred[s]["reason"] in {"UNFINISHED_BATCH", "TICK_TIME_BUDGET"}}
    if due:
        state["recheck_cursor"] = (ids.index(due[-1]) + 1) % len(ids)
    fresh = []
    while state["cursor"] < len(ids) and len(fresh) < size - len(due):
        symbol = ids[state["cursor"]]
        state["cursor"] += 1
        if symbol not in checked:
            fresh.append(symbol)
    # A priority handoff can overlap the primary window (including carryover).
    # Advance the cheap cursor by the window, execute each stock only once.
    selected = list(dict.fromkeys([*due, *fresh]))
    stage_counts["selected"] = len(selected)
    next_check = (now.replace(second=0, microsecond=0) + timedelta(minutes=interval)).isoformat()
    state["last_tick_at"] = now.isoformat()
    state["last_batch"] = {"stock_ids": selected, "due_stock_ids": due, "new_stock_ids": fresh,
                           "repaired_handoff_stock_ids": handoff_priority,
                           "phase": "mixed" if due and fresh else "primary" if fresh else "due_recheck",
                           "status": "claimed", "cutoff": now.isoformat(), "proposal_refs": []}
    # Persist the reserved cursor and unfinished symbols BEFORE IO/research. A
    # crash cannot silently reset to batch one or retry a claimed gap endlessly.
    for symbol in selected:
        deferred.setdefault(symbol, {"reason": "UNFINISHED_BATCH", "research_attempts": 0})
        deferred[symbol].setdefault("claimed_cutoff", now.isoformat())
        deferred[symbol].update(operation_pending=True, next_check_at=next_check)
        if symbol in handoff_priority:
            deferred[symbol]["repair_handoff"]["dispatched"] = True
    # Only selected records can change in the scoring loop. Never carry this
    # cache into program admission (which can change any row) or another tick.
    unchanged = dict.fromkeys(deferred.keys() - set(selected))

    def save():
        measured("checkpoint_write", _write_taiwan_swing_checkpoint, path, state, unchanged=unchanged)
    _project_taiwan_swing_progress(state, now)
    # Complete one stock's required history in the existing serialized lane.
    # The research tick only admits work; its short deadline does not truncate
    # the worker after one or two months. Zero external calls still disables IO.
    batch_steps = settings.taiwan_mid_swing_history_external_calls
    measured("checkpoint_write", _write_taiwan_swing_checkpoint, path, state)
    budget = {"remaining_calls": (batch_steps if settings.taiwan_swing_research_external_calls > 0
                                  else settings.taiwan_swing_research_external_calls),
              "batch_steps": batch_steps,
              "deadline": deadline}
    tick = {"status": "WAIT_DATA", "basis_trade_date": str(basis), "selected": selected,
            "created": 0, "deduplicated": 0, "data_blocked": 0, "sample_only": True, "execution_ready": False}
    tick.update(strategy_profile="mid_swing", research_only=True, research_contract=contract, performance=performance)
    if fixed_error:
        tick["fixed_research_error"] = fixed_error
    tick["research_evaluation_context"] = state["research_evaluation_context"]
    from app.jobs.tw_program_nomination import resume_ready_analyses
    recovery_remaining = size if observation_policy.automatic_analysis and observation_policy.screening.quality is not None else 0
    shared_start = perf_counter()
    prior_tick = (state.get("last_result") or {}).get("performance") or {}
    detail_was_starved = (prior_tick.get("deadline_reached") and
        (prior_tick.get("stage_counts") or {}).get("shortlisted") and
        not (prior_tick.get("stages") or {}).get("technical_score") and
        not (prior_tick.get("stages") or {}).get("history_prepare"))
    recovery_report = {"job_ids": [], "inspected": 0}
    # While there is more than one batch of detail work, reserve most of
    # the tick for it. The first recovery row still gets a turn, and the
    # non-competing tail can spend any time the shortlist did not need.
    recovery_slice = (settings.taiwan_swing_research_time_budget_seconds / 5
                      if state["progress"]["eligible_detail_remaining"] > size else None)

    def recover_observations(*, competing):
        nonlocal recovery_remaining
        if not recovery_remaining or job_service.job_admission_closed() or monotonic() >= deadline:
            return
        spent = performance["stages"].get("program_recovery", {}).get("elapsed_seconds", 0)
        turn_start = perf_counter()
        other_work = turn_start - shared_start - spent
        if recovery_slice is not None:
            other_work = min(other_work, recovery_slice)

        def should_yield(inspected):
            if job_service.job_admission_closed() or monotonic() >= deadline:
                return True
            return bool(competing and (spent or inspected)
                        and spent + perf_counter() - turn_start >= other_work)

        if should_yield(0):
            return
        try:
            with SessionLocal() as db:
                result = measured("program_recovery", resume_ready_analyses, db, basis=basis,
                    after_id=state.get("program_analysis_recovery_cursor", 0), limit=recovery_remaining,
                    should_yield=should_yield)
            recovery_remaining -= result["inspected"]
            if not result.get("yielded"):
                recovery_remaining = 0
            state["program_analysis_recovery_cursor"] = result["after_id"]
            recovery_report["job_ids"].extend(result["job_ids"])
            recovery_report["inspected"] += result["inspected"]
            recovery_report.update(after_id=result["after_id"], yielded=bool(result.get("yielded")))
            state["program_analysis_recovery"] = recovery_report
            state.pop("program_analysis_recovery_error", None)
        except Exception as error:
            recovery_remaining = 0
            state["program_analysis_recovery_error"] = type(error).__name__ + ":" + str(error)[:300]
            logger.exception("Program analysis recovery failed")

    scores = None
    try:
        # After a slow historical probe overran the previous tick, start with an
        # eligible current obligation. Both producers resume at durable cursors.
        if not selected or not detail_was_starved:
            recover_observations(competing=bool(selected))
        if job_service.job_admission_closed():
            tick.update(status="DEFER", reason="JOB_ADMISSION_CLOSED")
            state["next_action"] = "WAIT_JOB_ADMISSION_OPEN"
            return tick
        if not selected:
            tick.update(status="DEFER", reason="NO_DUE_RESEARCH_ITEMS")
            state["next_action"] = "WAIT_DEPENDENCY_OR_NEXT_SCHEDULER_WINDOW"
            return tick
        versions = measured("source_versions", source_versions, basis, selected) if selected else {}
        # A due existing Job owns one of the SAME tick IO reservations before
        # fresh preparation can consume them. Ready/new neighbours retain the
        # remaining slots and all local research time. No worker is chained.
        # A previous repair receipt is a scheduling hint, never permission to
        # bypass today's liquidity filter. Admission occurs in the shortlist.
        changed = [s for s in selected if s in fresh or s in due or deferred[s].get("input_revision") != versions[s]]
        if not changed:
            tick.update(status="DEFER", reason="SOURCE_UNCHANGED")
            state["next_action"] = "WAIT_CHANGED_INPUT_OR_NEXT_BASIS"
            return tick
        qualified, reasons = measured("eod_read", _read_taiwan_swing_released, changed, basis, now)
        stage_counts["eod_qualified"] = len(qualified)
        ready = []
        for symbol in changed:
            if deferred[symbol].get("research_evaluated") and symbol in qualified:
                # Returning from an EOD wait requires a real detail turn even
                # if the last completed evaluation is still on the record.
                detail_due.add(symbol)
                deferred[symbol]["source_change_pending"] = True
            if not deferred[symbol].get("source_change_pending"):
                deferred[symbol]["input_revision"] = versions[symbol]
            deferred[symbol].update(eod_qualified=symbol in qualified,
                operation_pending=False, reason="UNFINISHED_BATCH" if symbol in qualified and symbol in detail_due else
                "RESEARCH_SAMPLE_ONLY" if symbol in qualified else "CURRENT_OFFICIAL_DAILY_NOT_QUALIFIED",
                reason_codes=reasons.get(symbol, []))
            if symbol not in qualified:
                deferred[symbol].pop("lifecycle_pending", None)  # Normal EOD wait now owns the obligation.
            if symbol in qualified:
                ready.append(symbol)
        if not ready:
            state["next_action"] = "WAIT_DATA_AND_ADVANCE_NEXT_BATCH"
            return tick
        tick["qualified"] = len(ready)
        request = SwingDiscoveryRequest(as_of_trade_date=basis, requested_at=now, stock_ids=tuple(ready),
            batch_size=size, max_batches=1, top_n=size, **request_inputs)
        with SessionLocal() as db:
            cheap = measured("prefilter", build_tw_swing_discovery_snapshot, db, request=request, with_detail=False)
        state["checkpoint"] = cheap.checkpoint.model_dump(mode="json")
        # Gap candidates may lack enough bars to rank; do not starve them forever.
        gaps = [row.stock_id for row in cheap.checkpoint.rows if any(r.value == "DAILY_HISTORY_GAP" for r in row.reason_codes)]
        for row in cheap.checkpoint.rows:
            if getattr(row, "status", "eligible") != "eligible":
                deferred[row.stock_id]["quality_status"] = "partial"
        cheap_rows = {row.stock_id: row for row in cheap.checkpoint.rows}
        stage_counts["prefilter_rows"] = len(cheap_rows)
        for symbol in ready:
            row = cheap_rows.get(symbol)
            needs_detail = observation_preparation_candidate(row, request.minimum_turnover_twd)
            deferred[symbol]["prefilter_passed"] = needs_detail
            if not needs_detail:
                if symbol in handoff_priority:
                    deferred[symbol]["repair_handoff"].update(status="prefilter_excluded", evaluated_at=now.isoformat())
                deferred[symbol].update(reason="PREFILTER_EXCLUDED", operation_pending=False,
                    detail_pending=False, source_change_pending=False, retryable=False,
                    next_check_at=None, reason_codes=[reason.value for reason in row.reason_codes] if row else ["PREFILTER_ROW_MISSING"])
                deferred[symbol].pop("lifecycle_pending", None)
                continue
            deferred[symbol]["detail_pending"] = needs_detail and not deferred[symbol].get("research_evaluated", False)
            if deferred[symbol]["detail_pending"]:
                deferred[symbol]["reason"] = "DETAIL_PENDING"
        # The selected due job keeps its turn after the current liquidity check.
        detail_offset = state.get("detail_cursor", 0) % len(ids) if ids else 0
        detail_candidates = [s for s in ids[detail_offset:] + ids[:detail_offset]
            if s in cheap_rows and observation_preparation_candidate(cheap_rows[s], request.minimum_turnover_twd)
            and (not deferred[s].get("research_evaluated") or s in detail_due)]
        shortlist = sorted(detail_candidates, key=lambda s: (
            priority[s][0] if s in priority else len(priority),
            getattr(cheap_rows[s], "status", "eligible") != "eligible",
            not getattr(cheap_rows[s], "daily_usable", True),
        ))[:size]
        stage_counts.update(preparation_candidates=len(detail_candidates), shortlisted=len(shortlist))
        markets = {row.stock_id: row.market for row in cheap.checkpoint.rows}
        tick["status"] = "partial"
        scores = ordered_scores(shortlist, basis=basis, records=deferred, stats=performance,
            frozen_policy=observation_policy if historical else None, enabled=scheduled and screening_policy is not None,
            can_submit=lambda: not job_service.job_admission_closed() and monotonic() < budget["deadline"])
        for index, (symbol, score_task) in enumerate(scores):
            if index:
                recover_observations(competing=True)
            # Finish one in-flight stock at its normal transaction/checkpoint
            # boundary. Do not start a new score after the restart fence.
            if job_service.job_admission_closed():
                tick["reason"] = "JOB_ADMISSION_CLOSED"
                break
            if monotonic() >= budget["deadline"]:
                deferred[symbol]["reason"] = "TICK_TIME_BUDGET"
                break
            state["detail_cursor"] = (ids.index(symbol) + 1) % len(ids)
            if symbol in priority:
                state["last_detail_turn"] = priority[symbol][1]
            deferred[symbol].update(reason="UNFINISHED_BATCH", operation_pending=True, retryable=False)
            # The batch claim already includes this symbol. The following
            # scoring is read-only. Persist before external IO or Journal write,
            # on interruption, and after each result, not before a second read.
            try:
                if _taiwan_mid_swing_trade_basis(datetime.now(TAIWAN_TZ)) != current_basis:
                    deferred[symbol].update(reason="BASIS_ROLLED_OVER", operation_pending=False)
                    break
                screening_assessment = None
                if screening_policy is not None:
                    with SessionLocal() as db:
                        saved_assessment = deferred[symbol].get("observation_assessment")
                        if saved_assessment and not saved_assessment.get("checkpoint_projection"):
                            screening_assessment = measured("resume_inputs", observation_screening.reusable_observation_assessment, db,
                                assessment=saved_assessment, stock_id=symbol, basis=basis, cutoff=datetime.now(TAIWAN_TZ),
                                **({"frozen_policy": observation_policy} if historical else {}))
                        if screening_assessment is None and score_task is not None:
                            screening_assessment = measured("technical_score", consume_score, db, score_task,
                                stock_id=symbol, basis=basis, frozen_policy=observation_policy if historical else None,
                                stats=performance)
                        if screening_assessment is None:
                            screening_assessment = measured("technical_score", observation_screening.evaluate_observation, db,
                                stock_id=symbol, basis=basis, cutoff=datetime.now(TAIWAN_TZ),
                                **({"frozen_policy": observation_policy} if historical else {}))
                with SessionLocal() as db:
                    if (symbol not in repair_priority and screening_assessment is not None and screening_assessment["decision_usable"]
                            and not observation_screening.incomplete_families(screening_assessment)):
                        # Daily screens do not wait for unrelated weekly preparation.
                        repair = {"status": "ready", "canonical_read_observed": True, "repair_scope": "screening_daily"}
                    else:
                        input_revision = read_input_revisions(db, [symbol]).get(symbol, 0)
                        repair = measured("history_prepare", prepare_taiwan_mid_swing_history, db, stock_id=symbol, basis=basis,
                            input_revision=input_revision, now=datetime.now(TAIWAN_TZ),
                            budget={"remaining_calls": 0, "deadline": budget["deadline"]} if symbol in handoff_priority else budget,
                            persist=save, repair_scope="screening_daily",
                            due_job_id=obligations.get(symbol, {}).get("job_id"),
                            research_mode="historical_reconstruction" if historical else "current_basis",
                            frozen_policy=observation_policy.model_dump(mode="json"))
                deferred[symbol]["repair"] = repair
                if screening_assessment and observation_screening.incomplete_families(screening_assessment):
                    deferred[symbol]["observation_assessment"] = _checkpoint_observation_assessment(screening_assessment)
                deferred[symbol].pop("lifecycle_pending", None)
                if repair.get('pending'):
                    stage_counts["history_pending"] += 1
                    if symbol in handoff_priority and repair.get("canonical_read_observed"):
                        # Old-basis repaired is not today's readiness. Any new
                        # gap returns to the original repair budget owner.
                        deferred[symbol]["repair_handoff"]["status"] = "waiting_repair"
                    deferred[symbol].update(reason="MID_SWING_HISTORY_REPAIR_PENDING", operation_pending=True,
                                            quality_status="partial", repair_next_check_at=repair.get("next_retry_at"))
                    continue
                if repair.get('status') == 'not_repairable' and repair.get('blocked'):
                    if symbol in handoff_priority:
                        deferred[symbol]["repair_handoff"].update(status="evaluated_blocked", evaluated_at=now.isoformat())
                    deferred[symbol].update(reason="MID_SWING_HISTORY_BLOCKED", detail_pending=False,
                        operation_pending=False, quality_status="partial", source_change_pending=False,
                        retryable=False, input_revision=versions[symbol], version_recheck_reason="SOURCE_VERSION_REEVALUATED",
                        reason_codes=sorted(repair.get("blocked_reason_counts", {})),
                        next_action="REVIEW_CANONICAL_BLOCKERS_OR_CHANGED_SOURCE")
                    continue
                deferred[symbol].pop("repair_next_check_at", None)
                if _taiwan_mid_swing_trade_basis(datetime.now(TAIWAN_TZ)) != current_basis:
                    deferred[symbol].update(reason="BASIS_ROLLED_OVER", operation_pending=False)
                    break
                if screening_assessment is not None and screening_assessment["decision_usable"]:
                    assessment = screening_assessment
                else:
                    with SessionLocal() as db:
                        assessment = measured("technical_score", observation_screening.evaluate_observation, db,
                            stock_id=symbol, basis=basis, cutoff=datetime.now(TAIWAN_TZ),
                            **({"frozen_policy": observation_policy} if historical else {}))
                if historical:
                    assessment = {**assessment, "research_evaluation_context": state["research_evaluation_context"]}
                item = deferred[symbol]
                prior = item.get("observation_assessment") or {}
                stage_counts["technical_scored"] = stage_counts.get("technical_scored", 0) + 1
                observation_screening.observation_directions(assessment, cheap_rows[symbol].allowed_directions)
                if (symbol not in handoff_priority and item.get("source_change_pending")
                        and item.get("research_evaluated") and item.get("detail_outcome") in {"valid_completed", "valid_no_setup"}
                        and prior.get("dependency_fingerprint") and prior["dependency_fingerprint"] == assessment.get("dependency_fingerprint")
                        and assessment["decision_usable"] and not observation_screening.incomplete_families(assessment)
                        and all(prior.get(k) == assessment.get(k) for k in ("families", "qualified_directions", "signals"))):
                    # Keep the original evaluation/Journal timestamps. This turn
                    # verified the evidence, methods and eligible directions again.
                    if "vegas" in assessment:
                        item["observation_assessment"] = _checkpoint_observation_assessment(assessment)
                    item.update(quality_status="complete", detail_pending=False, operation_pending=False, retryable=False,
                        source_change_pending=False, input_revision=versions[symbol], version_recheck_reason="EQUIVALENT_RESEARCH_INPUTS",
                        reason="NO_SETUP" if item["detail_outcome"] == "valid_no_setup" else "RESEARCH_EVALUATED")
                    stage_counts["equivalent_results"] = stage_counts.get("equivalent_results", 0) + 1
                    save()
                    continue
                item["observation_assessment"] = assessment
                if not assessment["qualified_directions"]:
                    blocked_families = observation_screening.incomplete_families(assessment)
                    usable = assessment["decision_usable"] and not blocked_families
                    deferred[symbol].update(reason="NO_SETUP" if usable else "DATA_BLOCKED",
                        research_attempts=deferred[symbol]["research_attempts"] + 1,
                        research_evaluated=True, detail_outcome="valid_no_setup" if usable else "data_blocked",
                        detail_data_unknown=not usable, quality_status="complete" if usable else "partial",
                        detail_pending=False, operation_pending=False, source_change_pending=False,
                        retryable=False, next_check_at=None, evaluated_at=datetime.now(TAIWAN_TZ).isoformat(),
                        reason_codes=assessment["missing"] or sorted({r for rs in blocked_families.values() for r in rs}) or ["SCREENING_NO_MATCH"])
                    if deferred[symbol].get("repair_handoff", {}).get("status") == "pending":
                        deferred[symbol]["repair_handoff"].update(status="completed" if usable else "evaluated_blocked",
                            evaluated_at=deferred[symbol]["evaluated_at"], input_revision=versions[symbol])
                    stage_counts["research_started"] += 1
                    stage_counts["research_completed"] += int(usable)
                    tick["data_blocked"] += int(not usable)
                    deferred[symbol]["observation_assessment"] = _checkpoint_observation_assessment(assessment)
                    save()
                    continue
                producer = {"status": "not_required_for_observation"}
                # Observation evidence is independent of Price Map publication.
                cutoff = datetime.now(TAIWAN_TZ)
                if _taiwan_mid_swing_trade_basis(cutoff) != current_basis:
                    deferred[symbol].update(reason="BASIS_ROLLED_OVER", operation_pending=False)
                    break
                with SessionLocal() as db:
                    refreshed = measured("prefilter", build_tw_swing_discovery_snapshot, db, request=request.model_copy(update={
                        "stock_ids": (symbol,), "requested_at": cutoff, "top_n": 1}), with_detail=False)
                rows = {row.stock_id: row for row in refreshed.checkpoint.rows}
                row = rows.get(symbol)
                if not observation_preparation_candidate(row, request.minimum_turnover_twd):
                    deferred[symbol].update(reason="MID_SWING_INPUT_BLOCKED", detail_pending=False,
                        quality_status="partial", operation_pending=False, source_change_pending=False,
                        retryable=False, input_revision=versions[symbol], version_recheck_reason="SOURCE_VERSION_REEVALUATED",
                        reason_codes=[r.value for r in row.reason_codes] if row is not None else ["PREFILTER_ROW_MISSING"])
                    continue
                # Finish the already computed symbol; the deadline gates the
                # next symbol, not disposal of this immutable assessment.
                detail = request.model_copy(update={"stock_ids": (symbol,), "requested_at": cutoff, "top_n": 1})
                stage_counts["research_started"] += 1
                deferred[symbol]["research_attempts"] += 1
                save()
                with SessionLocal() as db:
                    result = measured("research", observation_screening.save_observation, db,
                        stock_id=symbol, basis=basis, cutoff=cutoff, assessment=assessment,
                        directions=observation_screening.observation_directions(assessment, row.allowed_directions))
                    result.setdefault("mid_swing_coverage", {"complete": True, "considered": 1, "data_unknown": 0,
                        "stock_outcomes": {symbol: "valid_completed"}, "qualified": len(result["candidates"])})
                stage_counts["research_completed"] += int(not observation_screening.incomplete_families(assessment))
                state["last_batch"].update(cutoff=cutoff.isoformat(), producer=producer)
                for key in ("created", "deduplicated", "data_blocked"):
                    tick[key] += result[key]
                refs = [{"creation_id": r["proposal"]["proposal"]["creation_id"],
                         "revision_id": r["proposal"]["proposal"]["revision_id"]}
                        for r in result["candidates"] if r.get("proposal")]
                state["last_batch"]["proposal_refs"].extend(refs)
                if refs:
                    item = deferred[symbol]
                    previous_ids = {ref["creation_id"] for ref in item.get("observation_refs", [])}
                    current_ids = {ref["creation_id"] for ref in refs}
                    # A repeated technical evaluation may return the same frozen
                    # observation. Do not spend new-analysis admission on it again.
                    pending_analysis = bool(item.get("program_analysis_pending")
                        or not item.get("program_analysis_jobs") or previous_ids != current_ids)
                    item.update(observation_refs=refs, program_analysis_pending=pending_analysis)
                codes = sorted({reason for row in result["candidates"] for reason in row.get("reason_codes", [])})
                no_setup = not refs and (not result["candidates"] or bool(codes) and set(codes) <= {"NO_SETUP", "NO_QUALIFIED_DIRECTION_SETUP"})
                quality = result.get("coverage", {}).get("quality_status")
                coverage = result.get("mid_swing_coverage", {})
                quality = ("complete" if coverage.get("complete") is True and coverage.get("considered", 0) > 0
                           else "unknown" if coverage.get("data_unknown", 0) else "partial")
                outcome = coverage.get("stock_outcomes", {}).get(symbol, "data_blocked")
                incomplete = observation_screening.incomplete_families(assessment)
                if incomplete:
                    outcome, quality = "data_blocked", "partial"
                    coverage = {**coverage, "complete": False, "data_unknown": 1, "stock_data_unknown": True,
                        "stock_outcomes": {**coverage.get("stock_outcomes", {}), symbol: outcome}}
                    codes = sorted(set(codes).union(*(set(rs) for rs in incomplete.values())))
                deferred[symbol]["mid_swing_coverage"] = coverage
                deferred[symbol].update(detail_outcome=outcome,
                    detail_data_unknown=bool(coverage.get("stock_data_unknown", coverage.get("data_unknown"))) or not coverage.get("considered"),
                    detail_pending=False, proposal_refs=refs,
                    proposals_created=deferred[symbol].get("proposals_created", 0) + result["created"],
                    proposals_deduplicated=deferred[symbol].get("proposals_deduplicated", 0) + result["deduplicated"])
                no_setup = outcome == "valid_no_setup"
                if quality not in {"complete", "partial", "unknown"}:
                    quality = "complete" if result.get("status") == "ready" else "partial" if result["data_blocked"] else "unknown"
                if deferred[symbol].get("source_change_pending"):
                    deferred[symbol]["version_recheck_reason"] = "SOURCE_VERSION_REEVALUATED"
                deferred[symbol].update(reason="NO_SETUP" if no_setup else "DATA_BLOCKED" if result["data_blocked"] else "RESEARCH_EVALUATED",
                    reason_codes=codes, research_evaluated=True, quality_status=quality,
                    evaluated_at=cutoff.isoformat(), operation_pending=False, retryable=False, next_check_at=None,
                    source_change_pending=False)
                deferred[symbol]["observation_assessment"] = _checkpoint_observation_assessment(assessment)
                if deferred[symbol].get('repair_handoff', {}).get('status') == 'pending':
                    deferred[symbol]["repair_handoff"].update(status="evaluated_blocked" if outcome == "data_blocked" else "completed", evaluated_at=cutoff.isoformat(),
                        input_revision=versions[symbol])
                if deferred[symbol]['detail_outcome'] == 'data_blocked':
                    deferred[symbol]["reason"] = "DATA_BLOCKED"
            except _CheckpointBusy:
                raise
            except Exception as error:
                if isinstance(error, ValueError) and str(error) in {'OBSERVATION_INPUT_REVISION_CHANGED', 'OBSERVATION_PRICE_MAP_STALE', 'OBSERVATION_PRICE_MAP_NOT_USABLE'}:
                    deferred[symbol].update(reason="MID_SWING_SNAPSHOT_PENDING", detail_pending=True,
                        operation_pending=True, quality_status="partial", reason_codes=[str(error)],
                        research_attempts=max(0, deferred[symbol]["research_attempts"] - 1))
                    save()
                    continue
                from app.research.trade_journal import write_contention
                if write_contention(error):
                    deferred[symbol].update(reason="RESEARCH_JOURNAL_WRITE_BUSY", retryable=True,
                        detail_pending=True, operation_pending=False, quality_status="partial",
                        write_failures=deferred[symbol].get("write_failures", 0) + 1,
                        last_write_error=str(getattr(error, "orig", error)), research_attempts=deferred[symbol]["research_attempts"])
                    state["errors"].append({"stock_id": symbol, "reason": "RESEARCH_JOURNAL_WRITE_BUSY"})
                    save()
                    continue
                if _screening_database_failure(deferred[symbol], error):
                    state["errors"].append({"stock_id": symbol, "reason": deferred[symbol]["reason"]})
                    logger.exception("Taiwan research query failed symbol=%s", symbol)
                    save()
                    continue
                deferred[symbol]["reason"] = type(error).__name__ + ":" + str(error)[:300]
                interrupted = _taiwan_swing_admission_interrupted(deferred[symbol], error)
                if not interrupted:
                    deferred[symbol].update(operation_pending=False, retryable=_taiwan_swing_retryable(error), quality_status="partial")
                    deferred[symbol].update(detail_pending=False, detail_outcome="data_blocked", detail_data_unknown=True)
                state["errors"].append({"stock_id": symbol, "reason": deferred[symbol]["reason"]})
                logger.exception("Taiwan rolling research symbol failed symbol=%s", symbol)
                if interrupted:
                    break  # Respect the closed lifecycle; unvisited claims remain pending.
            save()
        if shortlist:
            state["recheck_cursor"] = state.get("detail_cursor", state["recheck_cursor"])
        # Record the version sampled for this attempt, not a later write that
        # arrives after evaluation and must remain visible to the next probe.
        for symbol in ready:
            revision = versions[symbol]
            if deferred[symbol]["reason"] in {"RESEARCH_DATABASE_ERROR", "RESEARCH_DB_OUTCOME_UNKNOWN"}:
                continue
            if deferred[symbol]["reason"] == "TICK_TIME_BUDGET" and not deferred[symbol].get("source_change_pending"):
                deferred[symbol].pop("input_revision", None)
            elif not deferred[symbol].get("source_change_pending"):
                deferred[symbol]["input_revision"] = revision
        state["next_action"] = "NEXT_BATCH" if state["cursor"] < len(ids) else "RECHECK_CHANGED_DEFERRED_INPUT"
    except _CheckpointBusy:
        tick["status"] = "partial"
        state["next_action"] = "RETRY_CHECKPOINT"
        raise
    except Exception as error:
        tick["status"] = "partial"
        reason = type(error).__name__ + ":" + str(error)[:300]
        state["errors"].append({"stock_ids": selected, "reason": reason})
        for symbol in selected:
            if _screening_database_failure(deferred[symbol], error):
                continue
            deferred[symbol]["reason"] = reason
            if not _taiwan_swing_admission_interrupted(deferred[symbol], error):
                deferred[symbol].update(operation_pending=False, retryable=_taiwan_swing_retryable(error),
                    quality_status="partial", detail_pending=False,
                    research_attempts=deferred[symbol]["research_attempts"])
        state["next_action"] = "SKIP_FAILED_BATCH_CONTINUE_CURSOR"
        logger.exception("Taiwan rolling research batch failed basis=%s", basis)
    finally:
        unchanged.clear()
        if scores is not None:
            scores.close()
        recover_observations(competing=False)
        state["checked_symbols"] = list(dict.fromkeys([*state.get("checked_symbols", []), *selected]))
        completed = [symbol for symbol in selected if deferred[symbol].get("research_evaluated")]
        state["completed_symbols"] = [symbol for symbol in dict.fromkeys([*state["completed_symbols"], *completed])
                                      if deferred.get(symbol, {}).get("research_evaluated")]
        state["errors"] = state["errors"][-200:]
        state["last_batch"].update(status=tick["status"], created=tick["created"], deduplicated=tick["deduplicated"])
        for symbol in selected:
            item = deferred[symbol]
            if item["reason"] == "TICK_TIME_BUDGET":
                item["operation_pending"] = False
                item.pop("lifecycle_pending", None)  # Admission recovered; deadline still remains pending.
            pending = _taiwan_swing_pending(item)
            repair_check = item.get("repair_next_check_at")
            item["next_check_at"] = (max((next_check, repair_check), key=datetime.fromisoformat)
                if repair_check else next_check) if pending else None
            item["next_action"] = ("RETRY_BOUNDED_OPERATION" if item.get("retryable") else "WAIT_DATA_OR_CONTINUE_UNFINISHED") if pending else (
                "STABLE_RESULT_OR_NEXT_BASIS" if item.get("research_evaluated") else "REVIEW_UNKNOWN_OR_NEXT_BASIS")
            if pending and item.get("lifecycle_pending"):
                item["next_action"] = "WAIT_JOB_ADMISSION_OPEN"
            if item["reason"] in {"MID_SWING_HISTORY_BLOCKED", "MID_SWING_INPUT_BLOCKED"} and not pending:
                item["next_action"] = "REVIEW_CANONICAL_BLOCKERS_OR_CHANGED_SOURCE"
            if item.get("version_recheck_reason") == "SOURCE_CHANGED_DAILY_LIMIT":
                item["next_action"] = "DAILY_RESEARCH_LIMIT_WAIT_NEXT_BASIS"
        from app.jobs.tw_program_nomination import enqueue_checkpoint_analysis
        automatic_analysis = observation_policy.automatic_analysis
        pending_analyses = [item for item in deferred.values() if item.get("program_analysis_pending")]
        # Queue the qualified batch durably. JobService owns the two-slot
        # capacity; a timer-side two-item cap would waste completed capacity
        # and leave observations behind at the next session rollover.
        for item in pending_analyses[:settings.taiwan_swing_research_batch_size] if automatic_analysis else ():
            if job_service.job_admission_closed():
                break
            try:
                receipts = []
                for ref in item["observation_refs"]:
                    with SessionLocal() as db:
                        receipt = measured("program_admission", enqueue_checkpoint_analysis, db, ref["creation_id"], ref["revision_id"])
                        if receipt is not None:
                            receipts.append(receipt["id"])
                item.update(program_analysis_pending=False, program_analysis_jobs=receipts)
                item.pop("program_analysis_error", None)
            except job_service.JobAdmissionClosed:
                # The same observation remains eligible on the next turn.
                break
            except Exception as error:
                item["program_analysis_error"] = type(error).__name__ + ":" + str(error)[:300]
                logger.exception("Program analysis admission failed; observation remains saved")
        _project_taiwan_swing_progress(state, now)
        tick["sample_only"] = state["sample_only"]
        tick["progress"] = state["progress"]
        tick["workflow_status"] = state["status"]
        tick["scan_status"], tick["quality_status"] = state["scan_status"], state["quality_status"]
        if tick["status"] == "partial" and state["status"] == "completed" and state["quality_status"] == "complete":
            tick["status"] = "completed"
        state["last_batch"]["status"] = tick["status"]
        performance["elapsed_seconds"] = round(perf_counter() - performance_started, 6)
        performance["budget_seconds"] = settings.taiwan_swing_research_time_budget_seconds
        performance["deadline_reached"] = monotonic() >= budget["deadline"]
        # Only rearm accepted work when this pass advanced a cursor or performed
        # a real assessment. Provider waits and unchanged blockers use the cron.
        advanced = (fresh or state["last_version_probe"]["changed"] or
                    recovery_report["inspected"] or performance["stages"].get("technical_score")
                    or performance["stages"].get("resume_inputs") or performance["stages"].get("history_prepare"))
        tick["continue_accepted_work"] = bool(not job_service.job_admission_closed() and advanced and (state["cursor"] < len(ids)
            or any(_taiwan_accepted_detail_ready(item, now) for item in deferred.values())))
        state["last_result"] = tick
        save()
    return tick




def _add_taiwan_mid_swing_research_job(scheduler: Any) -> bool:
    if not settings.enable_taiwan_mid_swing_research_scheduler:
        return False
    from apscheduler.triggers.combining import OrTrigger
    from apscheduler.triggers.cron import CronTrigger
    interval = settings.taiwan_swing_research_interval_minutes
    triggers = [
        CronTrigger(day_of_week="mon-fri", hour=15, minute=f"45-59/{interval}", timezone="Asia/Taipei"),
        CronTrigger(day_of_week="mon-fri", hour="16-23", minute=f"{45 % interval}-59/{interval}", timezone="Asia/Taipei"),
        # Overnight work belongs to the prior verified trading session,
        # including Friday evening through Saturday 07:30.
        CronTrigger(day_of_week="tue-sat", hour="0-6", minute=f"{45 % interval}-59/{interval}", timezone="Asia/Taipei"),
        CronTrigger(day_of_week="tue-sat", hour=7, minute=f"{45 % interval}-29/{interval}", timezone="Asia/Taipei"),
        CronTrigger(day_of_week="tue-sat", hour=7, minute=30, timezone="Asia/Taipei"),
    ]
    if settings.taiwan_mid_swing_closed_day_continuation:
        # Wake on weekdays too: official closures need not fall on weekends.
        # The market-owned calendar/window gate skips trading-day daytime work.
        triggers.append(CronTrigger(minute=f"{45 % interval}-59/{interval}", timezone="Asia/Taipei"))
    trigger = OrTrigger(triggers)
    scheduler.add_job(run_taiwan_mid_swing_research, trigger=trigger,
        kwargs={"scheduled": True},
        id="taiwan_mid_swing_research", replace_existing=True, coalesce=True, max_instances=1)
    from app.jobs.scheduler_continuation import continue_completed_slices
    continue_completed_slices(scheduler, "taiwan_mid_swing_research")
    return True


def _add_us_watchlist_research_job(scheduler: Any) -> bool:
    if not settings.enable_us_watchlist_research_scheduler:
        return False
    from apscheduler.triggers.cron import CronTrigger
    from app.jobs.us_watchlist_research import run_scheduled_scan
    from app.us_market.research_schedule import CRON_MINUTES
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE
    # Calendar-owned post-close gate also covers early closes and overnight resume.
    scheduler.add_job(run_scheduled_scan,
        trigger=CronTrigger(minute=CRON_MINUTES, timezone=US_MARKET_TIMEZONE),
        id="us_watchlist_research", replace_existing=True, coalesce=True, max_instances=1)
    return True


def refresh_scheduled_resource_data() -> None:
    from app.resource_market.service import refresh_due_resource_subscriptions

    with SessionLocal() as db:
        results = refresh_due_resource_subscriptions(db)
    for result in results:
        if result["status"] != "success":
            logger.warning("Resource subscription %s errors=%s warnings=%s",
                           result["status"], result["error_count"], result["warnings"])


def start_scheduler() -> Any | None:
    require_intraday_publisher_admission()
    if (
        not settings.enable_scheduler
        and not settings.enable_exit_plan_scheduler
        and not settings.enable_tw_stock_detail_scheduler
        and not settings.enable_market_chip_daily_scheduler
        and not settings.enable_market_chip_margin_scheduler
        and not settings.enable_market_calendar_scheduler
        and not settings.enable_tw_disposition_scheduler
        and not settings.enable_tw_corporate_event_scheduler
        and not settings.enable_us_corporate_event_scheduler
        and not settings.enable_tw_broker_branch_scheduler
        and not settings.enable_tw_broker_branch_behavior_shadow_scheduler
        and not settings.enable_taiwan_market_index_scheduler
        and not settings.enable_taiwan_quote_contract_scheduler
        and not settings.enable_taiwan_intraday_bar_scheduler
        and not settings.enable_taiwan_session_close_scheduler
        and not settings.enable_taiwan_price_map_snapshot_scheduler
        and not settings.enable_taiwan_mid_swing_research_scheduler
        and not settings.enable_us_watchlist_research_scheduler
        and not settings.enable_taiwan_futures_scheduler
        and not settings.enable_taiwan_derivatives_scheduler
        and not settings.enable_dispatch_scheduler
        and not settings.enable_discord_market_report_scheduler
        and not settings.enable_watchlist_radar_scheduler
        and not settings.enable_us_priority_ohlc_scheduler
        and not settings.enable_us_index_data_repair_gate
        and not settings.enable_eod_coverage_scheduler
        and not us_intraday_materializer_jobs_requested()
    ):
        logger.info("Job scheduler disabled.")
        return None

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        logger.warning("APScheduler is not installed; job scheduler disabled.")
        return None

    class OwnedScheduler(BackgroundScheduler):
        # Serialize dispatch and pause at the actual scheduler owner. A plain
        # pause() plus a later executor snapshot has a submission race.
        def __init__(self, **kwargs):
            self._omi_admission_lock = RLock()
            self._omi_pause = None
            self._omi_cooperative_pause = Event()
            self._omi_was_running = False
            super().__init__(**kwargs)

        _coverage_pool = None

        def submit_coverage_read(self, operation, *args):
            # The audit is max_instances=1. Its in-flight callback joins all
            # submitted reads before APScheduler may attest quiescence.
            import os
            from concurrent.futures.process import BrokenProcessPool
            from app.jobs.postgres_readers import admitted_release, reader_pool

            width = min(settings.taiwan_completed_coverage_read_workers, os.cpu_count() or 1)
            release = admitted_release()
            if (not release or width < 2 or self.restart_pause_requested()
                    or getattr(self, "_omi_drain", None) is not None):
                return None
            if self._coverage_pool is None:
                self._coverage_pool = reader_pool(release, width)
            try:
                return self._coverage_pool.submit(operation, *args)
            except BrokenProcessPool:
                self._coverage_pool.shutdown(wait=True, cancel_futures=True)
                self._coverage_pool = None
                raise

        def shutdown(self, wait=True):
            try:
                super().shutdown(wait=wait)
            finally:
                if self._coverage_pool is not None:
                    self._coverage_pool.shutdown(wait=True, cancel_futures=True)
                    self._coverage_pool = None

        def _process_jobs(self):
            with self._omi_admission_lock:
                if self._omi_pause is not None:
                    return None
                return super()._process_jobs()

        def pause_for_restart(self):
            with self._omi_admission_lock:
                if self._omi_pause is not None or getattr(self, "_omi_drain", None) is not None:
                    raise RuntimeError("Scheduler quiescence unavailable")
                self._omi_was_running = self.state == 1
                self.pause()
                self._omi_cooperative_pause.set()
                self._omi_pause = object()
                return self._omi_pause

        def restart_pause_requested(self):
            return self._omi_cooperative_pause.is_set()

        def restart_quiescent(self, lease):
            with self._omi_admission_lock:
                if lease is not self._omi_pause or self.state != 2:
                    return False
                with self._executors_lock:
                    for executor in self._executors.values():
                        with executor._lock:
                            # APScheduler's defaultdict may retain zero-count keys;
                            # only live counts block quiescence. Invalid counts
                            # remain blocking; never rewrite executor state.
                            for instances in executor._instances.values():
                                if type(instances) is not int or instances != 0:
                                    return False
                return True

        def resume_after_restart_refusal(self, lease):
            with self._omi_admission_lock:
                if lease is not self._omi_pause or getattr(self, "_omi_drain", None) is not None:
                    raise RuntimeError("Invalid scheduler quiescence lease")
                self._omi_pause = None
                self._omi_cooperative_pause.clear()
                if self._omi_was_running:
                    self.resume()

    scheduler = OwnedScheduler(timezone=_timezone())

    # Subscription mode is the opt-in. The legacy market refresh switch
    # controls the TW batch, not the user's cross-market subscriptions.
    from app.settings.market_data_subscription import RESOURCE_QUOTE_INTERVALS
    scheduler.add_job(
        refresh_scheduled_resource_data, trigger="interval",
        seconds=RESOURCE_QUOTE_INTERVALS["quote_seconds"],
        id="resource_subscriptions", replace_existing=True, coalesce=True, max_instances=1,
    )

    if settings.enable_scheduler:
        hour, minute = _parse_hour_minute(settings.scheduler_market_refresh_time)
        margin_hour, margin_minute = _parse_hour_minute(
            settings.scheduler_market_margin_refresh_time
        )
        if not settings.enable_tw_stock_detail_scheduler:
            scheduler.add_job(
                enqueue_market_daily_refresh,
                trigger="cron",
                day_of_week="mon-fri",
                hour=hour,
                minute=minute,
                id="market_daily_refresh",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            scheduler.add_job(
                enqueue_market_margin_daily_refresh,
                trigger="cron",
                day_of_week="mon-fri",
                hour=margin_hour,
                minute=margin_minute,
                id="market_margin_daily_refresh",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
    market_chip_daily_refresh_enabled = _add_market_chip_daily_refresh_jobs(
        scheduler
    )
    if settings.enable_scheduler and settings.enable_us_market_scheduler:
        us_hour, us_minute = _parse_hour_minute(settings.scheduler_us_market_refresh_time)
        scheduler.add_job(
            enqueue_us_market_daily_refresh,
            trigger="cron",
            day_of_week=settings.scheduler_us_market_refresh_day_of_week,
            hour=us_hour,
            minute=us_minute,
            id="us_market_daily_refresh",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
    us_intraday_materializer_enabled = add_us_intraday_materializer_jobs(scheduler)
    jp_market_refresh_enabled = _add_jp_market_refresh_job(scheduler)
    kr_market_refresh_enabled = _add_kr_market_refresh_job(scheduler)
    market_calendar_refresh_enabled = _add_market_calendar_refresh_job(scheduler)
    taiwan_disposition_refresh_enabled = _add_taiwan_disposition_refresh_job(
        scheduler
    )
    taiwan_corporate_event_refresh_enabled = (
        _add_taiwan_corporate_event_refresh_job(scheduler)
    )
    us_corporate_event_refresh_enabled = _add_us_corporate_event_refresh_job(
        scheduler
    )
    taiwan_corporate_event_history_refresh_enabled = (
        _add_taiwan_corporate_event_history_refresh_job(scheduler)
    )
    taiwan_broker_branch_refresh_enabled = (
        _add_taiwan_broker_branch_market_refresh_job(scheduler)
    )
    taiwan_broker_branch_behavior_shadow_enabled = (
        _add_taiwan_broker_branch_behavior_shadow_job(scheduler)
    )
    watchlist_radar_snapshot_enabled = _add_watchlist_radar_auto_snapshot_job(scheduler)
    taiwan_market_index_collector_enabled = _add_taiwan_market_index_collector_job(
        scheduler
    )
    taiwan_source_health_sync_enabled = _add_taiwan_source_health_sync_job(
        scheduler
    )
    taiwan_quote_contract_snapshot_enabled = (
        add_taiwan_quote_contract_snapshot_jobs(scheduler)
    )
    taiwan_intraday_bar_scheduler_enabled = add_taiwan_intraday_bar_jobs(
        scheduler
    )
    add_taiwan_price_map_snapshot_jobs(scheduler)
    _add_taiwan_mid_swing_research_job(scheduler)
    _add_us_watchlist_research_job(scheduler)
    taiwan_session_close_scheduler_enabled = add_taiwan_session_close_jobs(
        scheduler
    )
    taiwan_index_contract_snapshot_enabled = (
        add_taiwan_index_contract_snapshot_jobs(scheduler)
    )
    taiwan_futures_collector_enabled = _add_taiwan_futures_collector_job(scheduler)
    taiwan_derivatives_refresh_enabled = _add_taiwan_derivatives_refresh_job(scheduler)
    dispatch_schedule_tick_enabled = _add_dispatch_schedule_tick_job(scheduler)
    _add_discord_market_report_jobs(scheduler)
    dispatch_schedule_reconcile_enabled = _add_dispatch_schedule_reconcile_job(scheduler)
    market_chip_margin_refresh_enabled = _add_market_chip_margin_refresh_job(
        scheduler
    )
    us_priority_ohlc_reconcile_enabled = _add_us_priority_ohlc_reconcile_job(
        scheduler
    )
    us_index_data_repair_gate_enabled = _add_us_index_data_repair_gate(scheduler)
    market_eod_coverage_reconcile_enabled = _add_market_eod_coverage_reconcile_job(
        scheduler
    )
    taiwan_stock_detail_daily_refresh_enabled = (
        _add_taiwan_stock_detail_daily_refresh_jobs(scheduler)
    )
    taiwan_daily_metric_repair_enabled = _add_taiwan_daily_metric_repair_jobs(
        scheduler
    )
    taiwan_fundamental_refresh_enabled = add_taiwan_fundamental_refresh_jobs(
        scheduler
    )
    add_candidate_monitor_job(scheduler)
    add_position_management_job(scheduler)
    add_native_portfolio_job(scheduler)
    add_research_retention_job(scheduler)
    add_history_archive_job(scheduler)
    add_exit_plan_job(scheduler)
    scheduler.start()
    job_service.attach_tpex_retry_scheduler(scheduler)
    logger.info(
        "Market chip daily scheduler enabled=%s primary=%s retry_delay=%sm.",
        market_chip_daily_refresh_enabled,
        settings.scheduler_market_chip_refresh_time,
        max(int(settings.scheduler_market_chip_refresh_retry_delay_minutes), 1),
    )
    logger.info(
        "Taiwan intraday bar scheduler enabled=%s interval=%ss max_symbols=%s; "
        "close-tail retries=13:25/13:30/13:33.",
        taiwan_intraday_bar_scheduler_enabled,
        max(int(settings.scheduler_taiwan_intraday_bar_interval_seconds), 60),
        max(int(settings.scheduler_taiwan_intraday_bar_max_symbols), 1),
    )
    logger.info(
        "Taiwan production session-close scheduler enabled=%s retries=13:30:01-13:34:01 "
        "max_symbols=%s.",
        taiwan_session_close_scheduler_enabled,
        settings.scheduler_taiwan_session_close_max_symbols,
    )
    logger.info(
        "Priority US OHLC cache-only audit scheduler enabled=%s interval=%sm.",
        us_priority_ohlc_reconcile_enabled,
        max(int(settings.scheduler_us_priority_ohlc_interval_minutes), 5),
    )
    logger.info(
        "US index missing-data repair gate enabled=%s interval=%sm cooldown=%ss "
        "max_attempts_per_window=%s manual_backoff=%ss.",
        us_index_data_repair_gate_enabled,
        settings.scheduler_us_index_data_repair_interval_minutes,
        settings.scheduler_us_index_data_repair_cooldown_seconds,
        settings.scheduler_us_index_data_repair_max_attempts,
        settings.scheduler_us_index_data_repair_manual_attention_backoff_seconds,
    )
    logger.info(
        "Full-market EOD coverage scheduler enabled=%s markets=%s US interval=%sm; "
        "TW weekdays 15:20 then every 15m through 23:50 Asia/Taipei.",
        market_eod_coverage_reconcile_enabled,
        settings.scheduler_eod_coverage_markets,
        max(int(settings.scheduler_eod_coverage_interval_minutes), 5),
    )
    logger.info(
        "Broker-branch shadow behavior scheduler enabled=%s time=%s "
        "lookback_sessions=%s advertised=false.",
        taiwan_broker_branch_behavior_shadow_enabled,
        settings.scheduler_tw_broker_branch_behavior_shadow_time,
        min(
            max(
                int(
                    settings.scheduler_tw_broker_branch_behavior_lookback_sessions
                ),
                2,
            ),
            BROKER_BRANCH_BEHAVIOR_MAX_LOOKBACK_SESSIONS,
        ),
    )
    logger.info(
        "Taiwan market index summary collector interval=%ss; post-close "
        "reconciliation=%sm until=%s; enabled=%s.",
        max(int(settings.scheduler_taiwan_market_index_interval_seconds), 5),
        max(TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS // 60, 5),
        TAIWAN_INDEX_RECONCILIATION_END_TIME.strftime("%H:%M"),
        taiwan_market_index_collector_enabled,
    )
    logger.info(
        "Taiwan source-health snapshot sync interval=%ss enabled=%s.",
        max(
            int(settings.scheduler_taiwan_source_health_interval_seconds),
            30,
        ),
        taiwan_source_health_sync_enabled,
    )
    logger.info(
        "Taiwan quote contract fixed-slot snapshots=%s symbols=%s max_symbols=%s "
        "enabled=%s.",
        ",".join(TAIWAN_QUOTE_CONTRACT_SLOTS),
        settings.scheduler_taiwan_quote_contract_symbols or "<watchlist>",
        settings.scheduler_taiwan_quote_contract_max_symbols,
        taiwan_quote_contract_snapshot_enabled,
    )
    logger.info(
        "Taiwan index contract fixed-slot snapshots=%s indices=TAIEX,TPEX "
        "enabled=%s.",
        ",".join(TAIWAN_INDEX_CONTRACT_SLOTS),
        taiwan_index_contract_snapshot_enabled,
    )
    logger.info(
        "Exchange-calendar refresh=%s %s enabled=%s.",
        settings.scheduler_market_calendar_refresh_time,
        settings.timezone,
        market_calendar_refresh_enabled,
    )
    logger.info(
        "Taiwan disposition refresh=%s %s enabled=%s.",
        settings.scheduler_tw_disposition_refresh_time,
        settings.timezone,
        taiwan_disposition_refresh_enabled,
    )
    logger.info(
        "Taiwan corporate-event refresh=%s %s enabled=%s.",
        settings.scheduler_tw_corporate_event_refresh_time,
        settings.timezone,
        taiwan_corporate_event_refresh_enabled,
    )
    logger.info(
        "US corporate-event refresh interval=%sh enabled=%s provider_configured=%s.",
        max(int(settings.scheduler_us_corporate_event_refresh_hours), 1),
        us_corporate_event_refresh_enabled,
        bool(str(settings.alphavantage_api_key or "").strip()),
    )
    logger.info(
        "Taiwan corporate-event history reconciliation=%s %s %s enabled=%s.",
        settings.scheduler_tw_corporate_event_history_refresh_time,
        settings.scheduler_tw_corporate_event_history_refresh_day_of_week,
        settings.timezone,
        taiwan_corporate_event_history_refresh_enabled,
    )
    logger.info(
        "Taiwan all-market broker-branch refresh=%s %s %s; reconcile_interval=%sm "
        "until=%s; max_stocks=%s; sleep=%ss; enabled=%s.",
        settings.scheduler_tw_broker_branch_refresh_time,
        settings.scheduler_tw_broker_branch_refresh_day_of_week,
        settings.timezone,
        max(int(settings.scheduler_tw_broker_branch_reconcile_interval_minutes), 5),
        settings.scheduler_tw_broker_branch_reconcile_until,
        max(int(settings.scheduler_tw_broker_branch_max_stocks), 1),
        max(float(settings.scheduler_tw_broker_branch_sleep_seconds), 0.0),
        taiwan_broker_branch_refresh_enabled,
    )
    logger.info(
        "Taiwan stock-detail daily refresh institutional=%s margin=%s %s; "
        "enabled=%s.",
        settings.scheduler_tw_institutional_refresh_time,
        settings.scheduler_tw_margin_refresh_time,
        settings.timezone,
        taiwan_stock_detail_daily_refresh_enabled,
    )
    logger.info(
        "Taiwan daily-metric bounded repair interval=%sm max_attempts=%s enabled=%s.",
        max(int(settings.scheduler_market_daily_repair_interval_minutes), 5),
        max(int(settings.scheduler_market_daily_repair_max_attempts), 1),
        taiwan_daily_metric_repair_enabled,
    )
    logger.info(
        "Taiwan stock-detail fundamental refresh shareholding=%s Saturday; "
        "revenue=%s day 11/16; financial=%s statutory deadlines; enabled=%s.",
        settings.scheduler_tw_shareholding_refresh_time,
        settings.scheduler_tw_revenue_refresh_time,
        settings.scheduler_tw_financial_refresh_time,
        taiwan_fundamental_refresh_enabled,
    )
    logger.info(
        "Dispatch schedule v2=%s tick_interval=%ss reconcile_interval=%ss reconcile_enabled=%s.",
        settings.dispatch_scheduler_v2_enabled,
        max(int(settings.scheduler_dispatch_tick_interval_seconds), 10),
        max(int(settings.scheduler_dispatch_reconcile_interval_seconds), 30),
        dispatch_schedule_reconcile_enabled,
    )
    logger.info(
        "US Quote/Intraday materializer enabled=%s quote_interval=%ss "
        "intraday_interval=%ss max_symbols=%s.",
        us_intraday_materializer_enabled,
        settings.scheduler_us_quote_materializer_interval_seconds,
        settings.scheduler_us_intraday_materializer_interval_seconds,
        settings.scheduler_us_intraday_materializer_max_symbols,
    )
    logger.info(
        "Job scheduler started. core_scheduler_enabled=%s; market_daily_refresh=%s %s weekdays; market_margin_daily_refresh=%s %s weekdays; market_chip_daily_refresh=%s %s weekdays; market_chip_margin_daily_refresh=%s %s weekdays enabled=%s; us_market_daily_refresh=%s %s %s enabled=%s; jp_market_watchlist_resource_refresh=%s %s %s enabled=%s; kr_market_watchlist_resource_refresh=%s %s %s enabled=%s; watchlist_radar_auto_snapshot=%s %s %s reconcile_interval=%sm enabled=%s; taiwan_futures_quote_collector interval=%ss enabled=%s; taiwan_derivatives_refresh=%s %s %s enabled=%s; dispatch_schedule_tick interval=%ss enabled=%s.",
        settings.enable_scheduler,
        settings.scheduler_market_refresh_time,
        settings.timezone,
        settings.scheduler_market_margin_refresh_time,
        settings.timezone,
        settings.scheduler_market_chip_refresh_time,
        settings.timezone,
        settings.scheduler_market_chip_margin_refresh_time,
        settings.timezone,
        market_chip_margin_refresh_enabled,
        settings.scheduler_us_market_refresh_time,
        settings.scheduler_us_market_refresh_day_of_week,
        settings.timezone,
        settings.enable_us_market_scheduler,
        settings.scheduler_jp_market_refresh_time,
        settings.scheduler_jp_market_refresh_day_of_week,
        settings.timezone,
        jp_market_refresh_enabled,
        settings.scheduler_kr_market_refresh_time,
        settings.scheduler_kr_market_refresh_day_of_week,
        settings.timezone,
        kr_market_refresh_enabled,
        settings.scheduler_watchlist_radar_time,
        settings.scheduler_watchlist_radar_day_of_week,
        settings.timezone,
        settings.scheduler_watchlist_radar_reconcile_interval_minutes,
        watchlist_radar_snapshot_enabled,
        max(int(settings.scheduler_taiwan_futures_interval_seconds), 10),
        taiwan_futures_collector_enabled,
        _resolved_taiwan_derivatives_schedule_time().strftime("%H:%M"),
        settings.scheduler_taiwan_derivatives_refresh_day_of_week,
        settings.timezone,
        taiwan_derivatives_refresh_enabled,
        max(int(settings.scheduler_dispatch_tick_interval_seconds), 10),
        dispatch_schedule_tick_enabled,
    )
    return scheduler


@dataclass(frozen=True)
class SchedulerDrain:
    completion: Future
    admission_stopped: Event


def stop_scheduler(scheduler: Any | None) -> SchedulerDrain:
    """One stop per scheduler; a deadline observer must retain this receipt.

    APScheduler owns additional executor jobs outside job_service. Joining its
    executors runs off the asyncio loop. A stuck join is not a successful stop.
    """
    if scheduler is not None:
        previous = getattr(scheduler, "_omi_drain", None)
        job_service.detach_tpex_retry_scheduler(scheduler)
        if isinstance(previous, SchedulerDrain):
            return previous
    receipt = SchedulerDrain(Future(), Event())
    if scheduler is None:
        receipt.admission_stopped.set()
        receipt.completion.set_result(None)
        return receipt
    scheduler._omi_drain = receipt

    def stop_owned_scheduler() -> None:
        try:
            scheduler.pause()
            receipt.admission_stopped.set()
            scheduler.shutdown(wait=True)
        except BaseException as exc:
            receipt.completion.set_exception(exc)
        else:
            receipt.completion.set_result(None)

    Thread(target=stop_owned_scheduler, name="omi-scheduler-drain", daemon=True).start()
    return receipt
