"""Single cache-only outward owner for Taiwan Bar series."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache, wraps
from inspect import signature
from decimal import Decimal
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock
from time import monotonic

from sqlalchemy.orm import Session


_request_bar_reads: ContextVar[dict | None] = ContextVar("tw_request_bar_reads", default=None)


def analysis_basis_for_window(basis, first: date | None):
    """Return the certified view actually applied to every bar used by the caller."""
    suffix = (basis or {}).get("qualified_suffix")
    if first is not None and suffix and first >= date.fromisoformat(suffix["required_from"]):
        return suffix
    return basis


def _basis_suffix_start(basis, first):
    # These bounds only select a candidate. The event owner must independently
    # certify it against the original anchor, cutoff and raw daily observations.
    starts = [date.fromisoformat(item["effective_date"]) for item in basis.get("unresolved", ())
              if item.get("effective_date")]
    families = basis.get("family_coverage") or {}
    gaps = [gap for family in families.values() for gap in family.get("gaps", ())]
    if not families:
        gaps.extend(basis.get("coverage_gaps", ()))
    starts.extend(date.fromisoformat(item["to_date"]) for item in basis.get("unresolved", ())
                  if not item.get("effective_date") and item.get("to_date"))
    # Rebasing uses events in (first price date, anchor]. A gap through day D
    # therefore still permits a price observed on D to start the new window.
    starts.extend(date.fromisoformat(gap["to_date"]) for gap in gaps)
    return max(starts, default=first)


@contextmanager
def taiwan_bar_read_scope():
    """Share identical canonical reads inside one sequential research request.

    No storage, TTL, acquisition or cross-request reuse. All bounds, cutoff and
    session parameters are part of the key; callers receive independent copies.
    """
    if _request_bar_reads.get() is not None:
        yield
        return
    token = _request_bar_reads.set({})
    try:
        yield
    finally:
        _request_bar_reads.reset(token)


def _deduplicate_request_read(read):
    call_signature = signature(read)

    @wraps(read)
    def wrapped(self, *args, **kwargs):
        reads = _request_bar_reads.get()
        if reads is None:
            return read(self, *args, **kwargs)
        bound = call_signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        key = (id(self._db), tuple(
            (name, value.identity.series_revision if name == "_current_session_base_snapshot" and value is not None else value)
            for name, value in bound.arguments.items() if name != "self"
        ))
        if key not in reads:
            reads[key] = read(self, *args, **kwargs)
        # TaiwanBarSeriesRead's bars, lineage, day states and coverage are frozen
        # tuple/scalar graphs. Only resolution reasons contain mutable dicts.
        # Isolate that branch on both the first return and every memo hit.
        series = reads[key]
        return series.model_copy(update={
            "session_resolution": deepcopy(series.session_resolution),
        })

    return wrapped


def reuse_taiwan_technical_calculation(calculate):
    """Use the existing request scope for matching, detached Technical results.

    No Session/ORM objects are retained. Bar revision pins the entire input,
    eligibility and price basis; response slicing and method scope are keyed.
    """
    call_signature = signature(calculate)

    @wraps(calculate)
    def wrapped(self, bars, *args, **kwargs):
        reads = _request_bar_reads.get()
        if reads is None:
            return calculate(self, bars, *args, **kwargs)
        bound = call_signature.bind(self, bars, *args, **kwargs)
        bound.apply_defaults()
        response_limit = bound.arguments.get("response_limit")
        if response_limit is not None and response_limit < 1:
            raise ValueError("response_limit must be positive")
        options = {key: (value.revision if key == "parameters" and value is not None else value)
                   for key, value in bound.arguments.items() if key not in {"self", "bars", "response_limit"}}
        key = ("technical", bars.instrument, bars.requested_interval, bars.identity.series_revision,
               (bars.analysis_basis or {}).get("revision"), tuple(sorted(options.items())))
        if key not in reads:
            reads[key] = calculate(self, bars, *args, **{**kwargs, "response_limit": None})
        # Downstream projections may mutate dictionaries inside frozen models.
        result = reads[key]
        if response_limit is not None and response_limit < len(result.points):
            points = result.points[-response_limit:]
            availability = result.availability
            scopes = dict(availability.scopes)
            scopes["display"] = scopes["display"].model_copy(update={
                "from_time": str(points[0]["time"]), "to_time": str(points[-1]["time"]), "bar_count": len(points)})
            availability = availability.model_copy(update={"scopes": scopes})
            quality = {**result.input_quality, "availability": availability.model_dump(mode="json")}
            result = result.model_copy(update={"points": points, "response_point_count": len(points),
                                               "availability": availability, "input_quality": quality})
        # These two fields are calculation-owned plain Python data. Pydantic's
        # Python serializer detaches their containers while preserving dates,
        # tuples and numerics. Keep typed nested models on the normal copy path.
        point_data = result.model_dump(mode="python", include={"points", "input_quality"})
        detached = result.model_copy(update={"points": (), "input_quality": {}}).model_copy(deep=True)
        return detached.model_copy(update=point_data)

    return wrapped

from app.market.daily_ohlcv_platform import build_taiwan_daily_cache_requirement, read_taiwan_latest_daily_evidence
from app.observability.provider_fallback import observe_provider_fallback
from app.market.daily_price_candidates import TaiwanCompletedDailyCandidateReader
from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.intraday_repository import TaiwanIntradayBarRepository
from app.market.public_quote_repository import TaiwanPublicQuoteRepository
from app.market.public_quote_platform import (
    project_taiwan_session_close,
    read_taiwan_session_close,
)
from app.market.trading_calendar import (
    TAIWAN_SESSION_CLOSE_TIME,
    TAIWAN_SESSION_OPEN_TIME,
    TAIWAN_CLOSING_AUCTION_TIME,
    TAIWAN_TZ,
    has_taiwan_calendar_year,
    is_taiwan_trading_day,
    previous_taiwan_trading_day,
    taiwan_market_session,
    taiwan_market_session_phase,
    taiwan_presentation_session,
)
from app.market.tw_bar_aggregation import (
    TAIWAN_BAR_AGGREGATION_VERSION,
    TaiwanDailyMaterializationComponentsOverlapError,
    aggregate_completed_session_to_1d,
    aggregate_daily_1d,
    aggregate_intraday_1m,
    continuous_session_coverage,
    observed_trade_coverage,
)
from app.market.tw_bar_contracts import (
    TAIWAN_1M_HISTORY_SLO_TRADING_SESSIONS,
    TAIWAN_HISTORY_SLO_CALENDAR_DAYS,
    TAIWAN_DAILY_INTERVALS,
    TAIWAN_INTRADAY_INTERVALS,
    BarBucketCoverage,
    BarBucketCoverageStatus,
    TaiwanBarSeriesRead,
    TaiwanBarReadDiagnostics,
    TaiwanBarSessionScope,
    TaiwanBarOutwardState,
    TaiwanChartPresentationEvent,
    TaiwanChartCloseEvidence,
    TaiwanHistoryCoverage,
    TaiwanHistoryStatus,
    TaiwanCurrentSessionCoverage,
    TaiwanCurrentSessionCoverageStatus,
    TaiwanCurrentSessionSnapshotPhase,
    TaiwanMissingBarRange,
    TaiwanReconciliationStatus,
    TaiwanReleaseStatus,
    TaiwanSessionResolutionManifest,
    normalize_taiwan_bar_interval,
)
from app.market.tw_bar_identity import build_taiwan_bar_series_identity
from app.market.tw_instrument import resolve_taiwan_instrument
from app.market.tw_disposition import get_taiwan_disposition_status
from app.market.tw_instrument_trading_policy import (
    TAIWAN_TRADING_POLICY_VERSION,
    continuous_taiwan_trading_policy,
    is_taiwan_continuous_time_bar_start,
    resolve_taiwan_instrument_trading_policy,
)
from app.market.tw_intraday_capabilities import (
    TW_INTRADAY_BARS_CAPABILITY_ID,
    TW_INTRADAY_DESCRIPTORS,
)
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    InstrumentKey,
    InstrumentType,
    MarketSession,
    Quantity,
    QuantityUnit,
    ResolvedBarSeries,
)
from app.market_data.gateway import MarketDataGateway
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    BarSeriesResolutionMode,
    DataRequirementV2,
    FreshnessBasis,
    FreshnessRequirement,
    InstrumentTarget,
    QualityRequirement,
    RequestBounds,
)
from app.market_data.policies import DataPurpose, RealtimePolicy


def _period_technical_eligibility(
    paired: list[tuple[BarObservation, TaiwanBarOutwardState]],
) -> Callable[[datetime, datetime], bool]:
    """Index the owner's sorted bar/state pairs without dropping duplicates.

    The inclusive timestamp window has the same empty-all semantics as the
    original per-period scan. This index lives only for this daily read.
    """
    timestamps = tuple(bar.start_at for bar, _ in paired)
    ineligible = [0]
    for _, state in paired:
        ineligible.append(ineligible[-1] + (not state.technical_eligible))

    def eligible(start_at: datetime, end_at: datetime) -> bool:
        if end_at < start_at:
            return True
        first = bisect_left(timestamps, start_at)
        last = bisect_right(timestamps, end_at)
        return ineligible[last] == ineligible[first]

    return eligible


_CURRENT_SESSION_SNAPSHOT_CACHE_MAX_ENTRIES = 64
_current_session_snapshot_cache: OrderedDict[
    tuple[object, str, str, bool, str],
    TaiwanBarSeriesRead,
] = OrderedDict()
_current_session_snapshot_cache_lock = Lock()
_CURRENT_SESSION_RECENT_CACHE_MAX_ENTRIES = 64
_CURRENT_SESSION_RECENT_LIVE_TTL_SECONDS = 15.0
_CURRENT_SESSION_RECENT_OFF_SESSION_TTL_SECONDS = 15.0
_current_session_recent_cache: OrderedDict[
    tuple[object, str, str, bool, date],
    tuple[float, str | None, TaiwanBarSeriesRead],
] = OrderedDict()


def _current_session_response_window(
    series: TaiwanBarSeriesRead,
    *,
    limit: int,
) -> TaiwanBarSeriesRead:
    """Project a response window without changing full-snapshot metadata."""

    if limit < 1 or limit > 5000:
        raise ValueError("limit must be between 1 and 5000")
    if len(series.bars) <= limit:
        return series
    bars = series.bars[-limit:]
    bar_states = series.bar_states[-limit:]
    history = series.history.model_copy(
        update={
            "available_from": bars[0].start_at,
            "available_to": bars[-1].end_at,
        }
    )
    identity = build_taiwan_bar_series_identity(
        instrument=series.instrument,
        requested_interval=series.requested_interval,
        base_interval=series.base_interval,
        bars=bars,
        coverage=series.bucket_coverage,
        aggregation_version=series.aggregation_version,
        state={
            "history_status": history.history_status.value,
            "requested_coverage_satisfied": history.requested_coverage_satisfied,
            "session_resolution": [
                {
                    "trade_date": item.trade_date.isoformat(),
                    "resolution_mode": item.resolution_mode.value,
                    "coverage_status": item.coverage_status.value,
                    "filled_bucket_count": item.filled_bucket_count,
                    "conflict_bucket_count": item.conflict_bucket_count,
                }
                for item in series.session_resolution
            ],
        },
    )
    return series.model_copy(
        update={
            "bars": bars,
            "bar_states": bar_states,
            "history": history,
            "identity": identity,
            "read_diagnostics": series.read_diagnostics.model_copy(update={"final_series_revision": identity.series_revision}) if series.read_diagnostics else None,
        }
    )


def _aware_taipei(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Taiwan Bar read timestamps must be timezone-aware")
    return value.astimezone(TAIWAN_TZ)


def _trading_dates(start: date, end: date) -> tuple[date, ...]:
    if start > end:
        raise ValueError("Taiwan Bar from_time cannot be after to_time")
    values: list[date] = []
    cursor = start
    while cursor <= end:
        if is_taiwan_trading_day(cursor):
            values.append(cursor)
        cursor += timedelta(days=1)
    return tuple(values)


def _period_start(day: date, interval: str) -> date:
    return day - timedelta(days=day.weekday()) if interval == "1w" else day.replace(day=1)


def default_taiwan_intraday_start(requested_interval: str, requested_at: datetime) -> datetime:
    local_now = _aware_taipei(requested_at)
    if requested_interval == "1m":
        trade_date = taiwan_presentation_session(local_now)["trade_date"]
        if not isinstance(trade_date, date):
            raise RuntimeError("Taiwan presentation session returned invalid trade date")
        first = trade_date
        for _ in range(TAIWAN_1M_HISTORY_SLO_TRADING_SESSIONS - 1):
            first = previous_taiwan_trading_day(first, include_value=False)
        return datetime.combine(first, time.min, tzinfo=TAIWAN_TZ)
    days = TAIWAN_HISTORY_SLO_CALENDAR_DAYS[requested_interval]
    return local_now - timedelta(days=days)


def _qualified_formal_close_component(
    db: Session,
    *,
    instrument: InstrumentKey,
    trade_date: date,
    requested_at: datetime,
) -> BarObservation | None:
    """Project a confirmed cache-only session close into daily Bar math.

    This remains event evidence rather than a synthetic 1m Bar or official EOD.
    The session-close reader owns date, authority, trade and confirmation gates.
    """

    if instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        return None
    formal_close_at = datetime.combine(
        trade_date, TAIWAN_SESSION_CLOSE_TIME, tzinfo=TAIWAN_TZ,
    )
    if requested_at < formal_close_at:
        return None
    try:
        result = read_taiwan_session_close(
            db,
            stock_id=instrument.symbol,
            requested_at=requested_at,
        )
        projection = project_taiwan_session_close(result)
    except ValueError:
        return None
    quote = result.resolved.quote
    event_at = quote.lineage.event_at if quote is not None else None
    if (
        projection.get("available") is not True
        or quote is None
        or quote.instrument != instrument
        or quote.lineage.authority is not AuthorityClass.EXCHANGE
        or event_at is None
        or event_at.astimezone(TAIWAN_TZ) != formal_close_at
        or quote.last_trade_price is None
    ):
        return None
    return BarObservation(
        instrument=instrument,
        lineage=quote.lineage,
        interval="closing_match",
        start_at=formal_close_at - timedelta(seconds=5),
        end_at=formal_close_at,
        open_price=quote.last_trade_price,
        high_price=quote.last_trade_price,
        low_price=quote.last_trade_price,
        close_price=quote.last_trade_price,
        volume=quote.last_trade_quantity,
        volume_status=("observed" if quote.last_trade_quantity is not None else "missing"),
        price_basis="raw",
        finalization=BarFinalization.FINAL,
    )


def _session_requirement(
    *,
    instrument,
    trade_date: date,
    requested_at: datetime,
    current_session: bool,
) -> DataRequirementV2:
    start_at = datetime.combine(
        trade_date,
        TAIWAN_SESSION_OPEN_TIME,
        tzinfo=TAIWAN_TZ,
    )
    formal_end_at = datetime.combine(
        trade_date,
        TAIWAN_SESSION_CLOSE_TIME,
        tzinfo=TAIWAN_TZ,
    )
    end_at = formal_end_at
    if current_session:
        # Current-session finalized Bars stop at the latest fully elapsed
        # minute. Keep the request valid before the first minute closes.
        latest_closed_boundary = requested_at.replace(second=0, microsecond=0)
        end_at = min(
            formal_end_at,
            max(start_at + timedelta(minutes=1), latest_closed_boundary),
        )
    policy = (
        RealtimePolicy.CACHE_ONLY
        if current_session
        else RealtimePolicy.COMPLETED_SESSION
    )
    return DataRequirementV2(
        target=InstrumentTarget(instrument=instrument),
        request=BarCapabilityRequest(
            capability_id=TW_INTRADAY_BARS_CAPABILITY_ID,
            interval="1m",
            start_at=start_at,
            end_at=end_at,
            max_bars=500,
            completed_only=not current_session,
            price_basis=(
                "raw"
                if instrument.instrument_type is InstrumentType.INDEX
                else "provider_default"
            ),
            series_resolution=BarSeriesResolutionMode.COMPOSE_BY_TIMESTAMP,
        ),
        purpose=DataPurpose.VIEWER,
        realtime_policy=policy,
        session=(taiwan_market_session(requested_at) if current_session else MarketSession.CLOSED),
        requested_at=requested_at,
        freshness=FreshnessRequirement(
            max_age_seconds=300 if current_session else 2_678_400,
            basis=(
                FreshnessBasis.EVENT_TIME
                if current_session
                else FreshnessBasis.COMPLETED_SESSION_DATE
            ),
        ),
        quality=QualityRequirement(
            require_canonical_lineage=True,
            allow_partial=True,
        ),
        # The executable catalog owns provider inventory. A copied literal of
        # three silently discarded Yahoo whenever all four providers existed.
        bounds=RequestBounds(
            max_candidates=len(TW_INTRADAY_DESCRIPTORS),
            max_rows=500,
        ),
    )


def _candidate_id(provider: str, source: str) -> str:
    return f"{provider}:{source}"


def missing_taiwan_bar_ranges(
    coverage: tuple[BarBucketCoverage, ...],
) -> tuple[TaiwanMissingBarRange, ...]:
    missing = tuple(
        item
        for item in coverage
        if item.expected_by_trading_policy
        and item.status is BarBucketCoverageStatus.MISSING_EVIDENCE
    )
    if not missing:
        return ()
    ranges: list[TaiwanMissingBarRange] = []
    start = missing[0].bucket_start
    end = missing[0].bucket_end
    count = 1
    for item in missing[1:]:
        if item.bucket_start == end:
            end = item.bucket_end
            count += 1
            continue
        ranges.append(
            TaiwanMissingBarRange(start_at=start, end_at=end, bucket_count=count)
        )
        start = item.bucket_start
        end = item.bucket_end
        count = 1
    ranges.append(TaiwanMissingBarRange(start_at=start, end_at=end, bucket_count=count))
    return tuple(ranges)


def _current_session_snapshot_phase(
    status: TaiwanCurrentSessionCoverageStatus,
    *,
    expected_bucket_count: int,
    observed_bucket_count: int,
    missing_bucket_count: int,
    session_closed: bool,
) -> tuple[TaiwanCurrentSessionSnapshotPhase, str]:
    sparse_gap_limit = max(3, (expected_bucket_count + 19) // 20)
    mostly_complete = bool(
        expected_bucket_count
        and observed_bucket_count >= 2
        and observed_bucket_count * 5 >= expected_bucket_count * 4
        and missing_bucket_count <= sparse_gap_limit
    )
    if status in {
        TaiwanCurrentSessionCoverageStatus.COMPLETE_PREFIX,
        TaiwanCurrentSessionCoverageStatus.COMPLETE_SESSION,
    }:
        return (
            TaiwanCurrentSessionSnapshotPhase.READY,
            "TW_CHART_SNAPSHOT_COMPLETE",
        )
    if status is TaiwanCurrentSessionCoverageStatus.PARTIAL_PREFIX:
        return (
            TaiwanCurrentSessionSnapshotPhase.DEGRADED,
            "TW_CHART_SNAPSHOT_PARTIAL_PREFIX",
        )
    if session_closed and status in {
        TaiwanCurrentSessionCoverageStatus.MISSING,
        TaiwanCurrentSessionCoverageStatus.TRAILING_WINDOW,
        TaiwanCurrentSessionCoverageStatus.PARTIAL_WINDOW,
    }:
        # Snapshot quality is not a running acquisition job. After close,
        # waiting for future trades cannot fill an incomplete session.
        return (
            TaiwanCurrentSessionSnapshotPhase.DEGRADED,
            f"TW_CHART_SNAPSHOT_{status.value.upper()}_POST_CLOSE",
        )
    if status is TaiwanCurrentSessionCoverageStatus.SPARSE:
        if not mostly_complete:
            if session_closed and observed_bucket_count >= 2:
                return (
                    TaiwanCurrentSessionSnapshotPhase.DEGRADED,
                    "TW_CHART_SNAPSHOT_SPARSE_POST_CLOSE",
                )
            return (
                TaiwanCurrentSessionSnapshotPhase.WARMING,
                "TW_CHART_SNAPSHOT_SPARSE_EXCESSIVE_GAPS",
            )
        return (
            TaiwanCurrentSessionSnapshotPhase.DEGRADED,
            "TW_CHART_SNAPSHOT_SPARSE",
        )
    if status is TaiwanCurrentSessionCoverageStatus.TRAILING_WINDOW:
        if mostly_complete:
            return (
                TaiwanCurrentSessionSnapshotPhase.DEGRADED,
                "TW_CHART_SNAPSHOT_TRAILING_WINDOW",
            )
        return (
            TaiwanCurrentSessionSnapshotPhase.WARMING,
            "TW_CHART_SNAPSHOT_TRAILING_ONLY",
        )
    if status is TaiwanCurrentSessionCoverageStatus.PARTIAL_WINDOW:
        return (
            TaiwanCurrentSessionSnapshotPhase.DEGRADED if observed_bucket_count else TaiwanCurrentSessionSnapshotPhase.WARMING,
            "TW_CHART_SNAPSHOT_PARTIAL_WINDOW",
        )
    return (
        TaiwanCurrentSessionSnapshotPhase.WARMING,
        "TW_CHART_SNAPSHOT_MISSING",
    )


def _current_session_coverage(
    coverage: tuple[BarBucketCoverage, ...],
    *,
    instrument,
    snapshot_bars,
    trade_date: date,
    instrument_type: InstrumentType,
    session_closed: bool,
) -> TaiwanCurrentSessionCoverage:
    expected = tuple(item for item in coverage if item.expected_by_trading_policy)
    observed = tuple(
        item
        for item in expected
        if item.status
        in {
            BarBucketCoverageStatus.OBSERVED_TRADE,
            BarBucketCoverageStatus.VERIFIED_NO_TRADE,
        }
    )
    missing_ranges = missing_taiwan_bar_ranges(coverage)
    missing_count = sum(item.bucket_count for item in missing_ranges)
    starts = {item.bucket_start for item in observed}
    first_covered = bool(expected and expected[0].bucket_start in starts)
    last_covered = bool(expected and expected[-1].bucket_start in starts)
    status = (
        TaiwanCurrentSessionCoverageStatus.MISSING
        if expected and not observed
        else (TaiwanCurrentSessionCoverageStatus.COMPLETE_SESSION if session_closed
              else TaiwanCurrentSessionCoverageStatus.COMPLETE_PREFIX)
        if expected and missing_count == 0
        else TaiwanCurrentSessionCoverageStatus.SPARSE
        if first_covered and last_covered
        else TaiwanCurrentSessionCoverageStatus.TRAILING_WINDOW
        if not first_covered and last_covered
        else TaiwanCurrentSessionCoverageStatus.PARTIAL_PREFIX
        if first_covered
        else TaiwanCurrentSessionCoverageStatus.PARTIAL_WINDOW
        if expected
        else TaiwanCurrentSessionCoverageStatus.MISSING
    )
    repair_recommended = bool(
        missing_count
        and instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}
    )
    snapshot_phase, snapshot_reason = _current_session_snapshot_phase(
        status,
        expected_bucket_count=len(expected),
        observed_bucket_count=len(observed),
        missing_bucket_count=missing_count,
        session_closed=session_closed,
    )
    snapshot_identity = build_taiwan_bar_series_identity(
        instrument=instrument,
        requested_interval="1m",
        base_interval="1m",
        bars=snapshot_bars,
        coverage=coverage,
        aggregation_version=None,
        state={"scope": "current_session_snapshot"},
    )
    snapshot_available_from = snapshot_bars[0].start_at if snapshot_bars else None
    snapshot_available_to = snapshot_bars[-1].end_at if snapshot_bars else None
    expected_from = (
        expected[0].bucket_start
        if expected
        else datetime.combine(trade_date, TAIWAN_SESSION_OPEN_TIME, tzinfo=TAIWAN_TZ)
    )
    expected_to = expected[-1].bucket_end if expected else expected_from
    return TaiwanCurrentSessionCoverage(
        trade_date=trade_date,
        status=status,
        session_completed=session_closed,
        snapshot_phase=snapshot_phase,
        snapshot_revision=snapshot_identity.series_revision,
        snapshot_bar_count=len(snapshot_bars),
        snapshot_available_from=snapshot_available_from,
        snapshot_available_to=snapshot_available_to,
        snapshot_reason_codes=(snapshot_reason, "TW_CHART_VERIFIED_NO_TRADE")
        if expected and not snapshot_bars and all(
            item.status == BarBucketCoverageStatus.VERIFIED_NO_TRADE for item in expected
        )
        else (snapshot_reason,),
        expected_from=expected_from,
        expected_to=expected_to,
        expected_bucket_count=len(expected),
        observed_bucket_count=len(observed),
        missing_bucket_count=missing_count,
        missing_ranges=missing_ranges,
        repair_recommended=repair_recommended,
        repair_operation_id=(
            "tw.refresh_intraday_bars"
            if repair_recommended
            else None
        ),
    )


class TaiwanBarService:
    """Read resolved Base Bars, then derive requested intervals in Backend."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def _remember_current_session_snapshot(
        self,
        series: TaiwanBarSeriesRead,
        *,
        include_partial: bool,
        trade_date: date,
        requested_to: datetime,
        storage_revision: str | None,
        reuse_storage_snapshot: bool = False,
    ) -> None:
        coverage = series.current_session_coverage
        if coverage is None:
            return
        key = (
            self._db.get_bind(),
            series.instrument.symbol,
            series.requested_interval,
            include_partial,
            coverage.snapshot_revision,
        )
        with _current_session_snapshot_cache_lock:
            _current_session_snapshot_cache.pop(key, None)
            _current_session_snapshot_cache[key] = series
            while (
                len(_current_session_snapshot_cache)
                > _CURRENT_SESSION_SNAPSHOT_CACHE_MAX_ENTRIES
            ):
                _current_session_snapshot_cache.popitem(last=False)
            recent_key = (
                self._db.get_bind(),
                series.instrument.symbol,
                series.requested_interval,
                include_partial,
                trade_date,
            )
            previous = _current_session_recent_cache.pop(recent_key, None)
            cached_at = previous[0] if reuse_storage_snapshot and previous else monotonic()
            _current_session_recent_cache[recent_key] = (cached_at, storage_revision, series)
            while (
                len(_current_session_recent_cache)
                > _CURRENT_SESSION_RECENT_CACHE_MAX_ENTRIES
            ):
                _current_session_recent_cache.popitem(last=False)

    def _recent_current_session_snapshot(
        self,
        *,
        instrument_id: str,
        interval: str,
        include_partial: bool,
        trade_date: date,
        requested_to: datetime,
        local_now: datetime,
        storage_revision: str | None,
    ) -> TaiwanBarSeriesRead | None:
        live_session = bool(
            local_now.date() == trade_date
            and (8, 45) <= (local_now.hour, local_now.minute) <= (13, 45)
        )
        ttl = (
            _CURRENT_SESSION_RECENT_LIVE_TTL_SECONDS
            if live_session
            else _CURRENT_SESSION_RECENT_OFF_SESSION_TTL_SECONDS
        )
        key = (
            self._db.get_bind(),
            instrument_id,
            interval,
            include_partial,
            trade_date,
        )
        with _current_session_snapshot_cache_lock:
            entry = _current_session_recent_cache.get(key)
            if entry is None:
                return None
            cached_at, cached_revision, series = entry
            if storage_revision is None or cached_revision != storage_revision or monotonic() - cached_at > ttl:
                _current_session_recent_cache.pop(key, None)
                return None
            _current_session_recent_cache.move_to_end(key)
            return series

    def read_current_session_snapshot_by_revision(
        self,
        *,
        instrument_id: str,
        interval: str,
        expected_snapshot_revision: str,
        limit: int = 5000,
        include_partial: bool = True,
        requested_at: datetime | None = None,
    ) -> TaiwanBarSeriesRead:
        """Reuse the exact full snapshot previously returned to a consumer.

        A miss falls back to a canonical cache-only read. The caller still
        performs the revision conflict check, so this cache cannot turn a
        changed snapshot into a successful match.
        """

        requested_interval = normalize_taiwan_bar_interval(interval)
        bind = self._db.get_bind()
        with _current_session_snapshot_cache_lock:
            matching_key = next(
                (
                    key
                    for key in reversed(_current_session_snapshot_cache)
                    if key[0] is bind
                    and key[1] == instrument_id
                    and key[2] == requested_interval
                    and key[3] is include_partial
                    and key[4] == expected_snapshot_revision
                ),
                None,
            )
            if matching_key is not None:
                cached = _current_session_snapshot_cache.pop(matching_key)
                _current_session_snapshot_cache[matching_key] = cached
                if cached.read_diagnostics is not None:
                    cached = cached.model_copy(update={"read_diagnostics": cached.read_diagnostics.model_copy(
                        update={"snapshot_cache_status": "hit"})})
                return _current_session_response_window(cached, limit=limit)
        return self.read_current_session_bars(
            instrument_id=instrument_id,
            interval=requested_interval,
            limit=limit,
            include_partial=include_partial,
            requested_at=requested_at,
        )

    def read_latest_completed_bars_batch(
        self,
        *,
        instrument_ids: tuple[str, ...],
        bars_per_instrument: int = 2,
        through_date: date | None = None,
        requested_at: datetime | None = None,
    ) -> dict[str, tuple[BarObservation, ...]]:
        """Read a bounded multi-symbol completed-daily projection.

        The official daily repository applies the canonical source, release,
        OHLC and deterministic provider gates once per session. Missing symbols
        stay missing; this read never fetches or repairs data.
        """

        if bars_per_instrument < 1 or bars_per_instrument > 5:
            raise ValueError("bars_per_instrument must be between 1 and 5")
        symbols = tuple(
            dict.fromkeys(
                value.strip().upper()
                for value in instrument_ids
                if value and value.strip()
            )
        )
        if len(symbols) > 100:
            raise ValueError("batch Taiwan Bar read cannot exceed 100 instruments")
        if not symbols:
            return {}
        now = _aware_taipei(requested_at or datetime.now(TAIWAN_TZ))
        cursor_date = previous_taiwan_trading_day(
            through_date or now.date(),
            include_value=True,
        )
        repository = TaiwanOfficialDailyBarRepository(self._db, available_at=now)
        collected: dict[str, list[BarObservation]] = {
            symbol: [] for symbol in symbols
        }
        max_session_reads = bars_per_instrument + 5
        for _ in range(max_session_reads):
            universe = repository.load_market_universe(
                trade_date=cursor_date,
                include_etf=True,
                symbols=symbols,
                max_rows=max(128, len(symbols) * 4),
            )
            for bar in universe.bars:
                target = collected.get(bar.instrument.symbol)
                if target is not None and len(target) < bars_per_instrument:
                    target.append(bar)
            if all(len(items) >= bars_per_instrument for items in collected.values()):
                break
            cursor_date = previous_taiwan_trading_day(
                cursor_date,
                include_value=False,
            )
        return {
            symbol: tuple(sorted(items, key=lambda item: item.start_at))
            for symbol, items in collected.items()
        }

    def read_current_session_bars(
        self,
        *,
        instrument_id: str,
        interval: str = "1m",
        limit: int = 5000,
        include_partial: bool = True,
        requested_at: datetime | None = None,
        bypass_snapshot_cache: bool = False,
    ) -> TaiwanBarSeriesRead:
        """Read only the Backend-owned Taiwan presentation session."""

        requested_interval = normalize_taiwan_bar_interval(interval)
        if limit < 1 or limit > 5000:
            raise ValueError("limit must be between 1 and 5000")
        if requested_interval not in TAIWAN_INTRADAY_INTERVALS:
            raise ValueError("current_session requires a Taiwan intraday interval")
        local_now, trade_date, from_time, to_time = taiwan_current_session_bar_window(
            requested_at
        )
        storage_revision = TaiwanIntradayBarRepository(self._db).current_session_storage_revision(
            instrument_id=instrument_id, from_time=from_time, to_time=to_time,
        )
        if storage_revision is not None:
            quote_revision = TaiwanPublicQuoteRepository(self._db).session_evidence_revision(
                resolve_taiwan_instrument(self._db, instrument_id), trade_date, local_now)
            storage_revision = hashlib.sha256((storage_revision + "|" + quote_revision).encode()).hexdigest()
        cached = self._recent_current_session_snapshot(
            instrument_id=instrument_id,
            interval=requested_interval,
            include_partial=include_partial,
            trade_date=trade_date,
            requested_to=to_time,
            local_now=local_now,
            storage_revision=storage_revision,
        )
        # A venue day report can corroborate (or correct) an empty regular session
        # without any minute-bar write. Re-read those dependencies after publication.
        if cached is not None and not cached.bars:
            from app.market.taiwan_rules import taiwan_daily_price_release_at
            if local_now >= taiwan_daily_price_release_at(trade_date):
                cached = None
        if cached is not None and not bypass_snapshot_cache and (
            cached.history.requested_to.replace(second=0, microsecond=0)
            == to_time.replace(second=0, microsecond=0)
        ):
            return _current_session_response_window(
                cached.model_copy(update={"market_phase": taiwan_market_session_phase(local_now),
                    "history": cached.history.model_copy(update={"requested_to": to_time}),
                    "read_diagnostics": TaiwanBarReadDiagnostics(snapshot_cache_status="hit",
                        canonical_store_status="hit" if cached.bars else "miss",
                        final_series_revision=cached.identity.series_revision, storage_revision=storage_revision)}),
                limit=limit,
            )
        # The persisted 1m snapshot can survive the next minute boundary. Only
        # expected coverage is time-dependent; reproject it through this owner.
        reusable = cached if (
            not bypass_snapshot_cache and cached is not None
            and requested_interval == "1m" and include_partial
            and cached.history.requested_to <= to_time
        ) else None
        if reusable is not None and TaiwanIntradayBarRepository(self._db).has_bars_entering_window(
            instrument_id=instrument_id,
            from_time=reusable.history.requested_to.replace(second=0, microsecond=0),
            to_time=to_time.replace(second=0, microsecond=0),
        ):
            reusable = None
        full_snapshot = self.read_bars(
            instrument_id=instrument_id,
            interval=requested_interval,
            from_time=from_time,
            to_time=to_time,
            limit=5000,
            include_partial=include_partial,
            requested_at=local_now,
            _session_scope=TaiwanBarSessionScope.CURRENT_SESSION,
            _current_session_base_snapshot=reusable,
        )
        full_snapshot = full_snapshot.model_copy(update={"read_diagnostics": TaiwanBarReadDiagnostics(
            snapshot_cache_status="bypassed" if bypass_snapshot_cache else "miss",
            canonical_store_status="hit" if full_snapshot.bars else "miss",
            final_series_revision=full_snapshot.identity.series_revision, storage_revision=storage_revision,
        )})
        self._remember_current_session_snapshot(
            full_snapshot,
            include_partial=include_partial,
            trade_date=trade_date,
            requested_to=to_time,
            storage_revision=storage_revision,
            reuse_storage_snapshot=reusable is not None,
        )
        return _current_session_response_window(full_snapshot, limit=limit)

    def read_current_session_presentation_events(
        self, *, series: TaiwanBarSeriesRead | None = None,
        instrument_id: str | None = None, trade_date: date | None = None,
        requested_at: datetime | None = None,
    ) -> tuple[TaiwanChartPresentationEvent, ...]:
        """Read display-only close evidence, independent of Bar availability."""
        effective_requested_at = _aware_taipei(requested_at or datetime.now(TAIWAN_TZ))
        if series is not None:
            if series.current_session_coverage is None:
                return ()
            if series.instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
                return ()
            instrument_id = series.instrument.symbol
            trade_date = series.current_session_coverage.trade_date
        presentation_date = taiwan_presentation_session(effective_requested_at)["trade_date"]
        latest_trade_date = trade_date or presentation_date
        if not instrument_id or latest_trade_date != presentation_date:
            return ()
        stock_id = instrument_id
        formal_close_at = datetime.combine(latest_trade_date, TAIWAN_SESSION_CLOSE_TIME, tzinfo=TAIWAN_TZ)
        if effective_requested_at < formal_close_at:
            return ()
        official_marker: dict | None = None
        session_marker: dict | None = None
        try:
            evidence = read_taiwan_latest_daily_evidence(
                self._db,
                stock_id,
                to_date=latest_trade_date,
                requested_at=effective_requested_at,
            )
            daily = evidence.daily
            if (
                daily is not None
                and daily.trade_date == latest_trade_date
                and evidence.resolved_health.facts_usable
            ):
                official_marker = {
                    "price": float(daily.close_price),
                    "bar_type": "official_close_marker",
                    "source_event_type": "official_close",
                    "market_event": "official_close",
                    "price_semantics": "official_close",
                    "evidence_finalization": "final",
                    "provider": daily.provider,
                    "source": daily.source,
                    "evidence_event_time": daily.event_at,
                    "official_close_price": float(daily.close_price),
                    "official_close_trade_date": daily.trade_date,
                    "official_close_event_time": daily.event_at,
                    "official_close_provider": daily.provider,
                    "official_close_source": daily.source,
                }
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="intraday.official_close_marker_cache_read",
            )

        try:
            projected = project_taiwan_session_close(
                read_taiwan_session_close(
                    self._db,
                    stock_id=stock_id,
                    requested_at=effective_requested_at,
                )
            )
            trade_date = projected.get("trade_date")
            if isinstance(trade_date, str):
                try:
                    trade_date = date.fromisoformat(trade_date)
                except ValueError:
                    trade_date = None
            if (
                projected.get("available") is True
                and trade_date == latest_trade_date
                and projected.get("price") is not None
            ):
                session_marker = {
                    "price": float(projected["price"]),
                    "bar_type": "session_close_marker",
                    "source_event_type": "session_close",
                    "market_event": "session_close",
                    "price_semantics": "session_close",
                    "evidence_finalization": projected.get("finalization"),
                    "provider": projected.get("provider"),
                    "source": projected.get("source"),
                    "evidence_event_time": projected.get("event_time"),
                    "session_close_price": projected.get("price"),
                    "session_close_trade_date": trade_date,
                    "session_close_event_time": projected.get("event_time"),
                    "session_close_provider": projected.get("provider"),
                    "session_close_source": projected.get("source"),
                    "closing_match_volume_shares": projected.get(
                        "closing_match_volume_shares"
                    ),
                    "closing_match_volume_lots": projected.get(
                        "closing_match_volume_lots"
                    ),
                    "closing_match_volume_semantics": projected.get(
                        "closing_match_volume_semantics"
                    ),
                    "closing_match_volume_source_field": projected.get(
                        "closing_match_volume_source_field"
                    ),
                    "session_cumulative_volume_shares": projected.get(
                        "session_cumulative_volume_shares"
                    ),
                    "session_cumulative_volume_lots": projected.get(
                        "session_cumulative_volume_lots"
                    ),
                    "session_cumulative_volume_trade_date": projected.get(
                        "session_cumulative_volume_trade_date"
                    ),
                    "session_cumulative_volume_event_time": projected.get(
                        "session_cumulative_volume_event_time"
                    ),
                    "session_cumulative_volume_source_field": projected.get(
                        "session_cumulative_volume_source_field"
                    ),
                    "volume_provider": projected.get("volume_provider"),
                    "volume_source": projected.get("volume_source"),
                    "volume_event_time": projected.get("volume_event_time"),
                    "volume_status": projected.get("volume_status"),
                    "volume_scope": projected.get("volume_scope"),
                }
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="intraday.session_close_marker_cache_read",
            )

        marker = official_marker or session_marker
        if marker is not None and session_marker is not None:
            marker = {
                **marker,
                **{
                    key: value
                    for key, value in session_marker.items()
                    if key.startswith("session_")
                    or key.startswith("closing_match_")
                    or key.startswith("volume_")
                },
            }

        if marker is None:
            return ()

        evidence = TaiwanChartCloseEvidence(**{
            key: value for key, value in marker.items()
            if key in TaiwanChartCloseEvidence.model_fields
        })
        event = TaiwanChartPresentationEvent(
            event_type=marker["bar_type"], event_at=formal_close_at,
            price=Decimal(str(marker["price"])), price_semantics=marker["price_semantics"],
            market_session="closing_auction", finalization=BarFinalization.FINAL,
            authority=AuthorityClass.EXCHANGE, official=official_marker is not None,
            provider=marker["provider"], source=marker["source"],
            volume=(Quantity(value=Decimal(str(evidence.closing_match_volume_shares)), unit=QuantityUnit.SHARE)
                    if evidence.closing_match_volume_shares is not None else None),
            evidence=evidence,
        )
        digest = hashlib.sha256(json.dumps(event.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        return (event.model_copy(update={"evidence_id": digest}),)

    def read_scoped_bars(
        self,
        *,
        instrument_id: str,
        interval: str,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
        limit: int = 5000,
        include_partial: bool = True,
        requested_at: datetime | None = None,
        session_scope: TaiwanBarSessionScope = TaiwanBarSessionScope.HISTORY,
    ) -> TaiwanBarSeriesRead:
        """Read a Backend-owned Bar scope without consumer-side date policy."""

        if session_scope is TaiwanBarSessionScope.CURRENT_SESSION:
            if from_time is not None or to_time is not None:
                raise ValueError(
                    "current_session bar scope cannot be combined with from/to"
                )
            return self.read_current_session_bars(
                instrument_id=instrument_id,
                interval=interval,
                limit=limit,
                include_partial=include_partial,
                requested_at=requested_at,
            )
        return self.read_bars(
            instrument_id=instrument_id,
            interval=interval,
            from_time=from_time,
            to_time=to_time,
            limit=limit,
            include_partial=include_partial,
            requested_at=requested_at,
        )

    def analysis_daily_prices(self, bars, *, anchor: date, requested_at: datetime):
        """The same bounded owner is used by full analysis and cheap projections."""
        from app.market.tw_corporate_events import taiwan_analysis_event_history, adjust_taiwan_daily_analysis_prices
        reads = _request_bar_reads.get()
        # Different period aggregations can share the very same frozen daily
        # observations, knowledge cutoff and corporate-action anchor.
        key = ("analysis_daily_basis", id(self._db), requested_at, anchor, tuple(map(id, bars)))
        if reads is not None and key in reads:
            _, adjusted, basis = reads[key]
            return adjusted, deepcopy(basis)
        history = (taiwan_analysis_event_history(instrument=bars[0].instrument,
            start=bars[0].start_at.astimezone(TAIWAN_TZ).date(), anchor=anchor, available_at=requested_at)
            if bars else {})
        adjusted, basis = adjust_taiwan_daily_analysis_prices(bars, history=history, anchor=anchor)
        if bars and basis["status"] != "ready":
            dates = [bar.start_at.astimezone(TAIWAN_TZ).date() for bar in bars]
            index = bisect_left(dates, _basis_suffix_start(basis, dates[0]))
            if 0 < index < len(bars):
                suffix_history = taiwan_analysis_event_history(instrument=bars[0].instrument,
                    start=dates[index], anchor=anchor, available_at=requested_at)
                suffix_bars, suffix = adjust_taiwan_daily_analysis_prices(
                    bars[index:], history=suffix_history, anchor=anchor)
                if suffix["status"] == "ready":
                    # Rebase daily OHLC before aggregating weeks/months. Never
                    # apply a verified tail factor to the unresolved prefix.
                    adjusted = (*adjusted[:index], *suffix_bars)
                    basis["qualified_suffix"] = suffix
                    if suffix["adjustment_applied"]:
                        basis.update(price_basis="mixed_input", adjustment_applied=True,
                                     adjustment_status="partially_applied")
                    for field in ("revision", "dependency_fingerprint"):
                        if field in basis and field in suffix:
                            basis[field] = hashlib.sha256((basis[field] + suffix[field]).encode("ascii")).hexdigest()
        if reads is not None:
            reads[key] = (bars, adjusted, deepcopy(basis))
        return adjusted, basis

    @exchange_calendar_read_scope()
    @_deduplicate_request_read
    def read_bars(
        self,
        *,
        instrument_id: str,
        interval: str,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
        limit: int = 5000,
        include_partial: bool = True,
        requested_at: datetime | None = None,
        _session_scope: TaiwanBarSessionScope = TaiwanBarSessionScope.HISTORY,
        allow_early_regular: bool = False,
        price_view: str = "raw",
        analysis_anchor: date | None = None,
        _current_session_base_snapshot: TaiwanBarSeriesRead | None = None,
    ) -> TaiwanBarSeriesRead:
        requested_interval = normalize_taiwan_bar_interval(interval)
        if price_view not in {"raw", "analysis"}:
            raise ValueError("Unsupported Taiwan price view")
        if price_view == "analysis" and requested_interval not in TAIWAN_DAILY_INTERVALS:
            raise ValueError("Analysis price view requires daily-based bars")
        if limit < 1 or limit > 5000:
            raise ValueError("limit must be between 1 and 5000")

        if requested_interval in TAIWAN_DAILY_INTERVALS:
            return self._read_daily_bars(
                instrument_id=instrument_id,
                requested_interval=requested_interval,
                from_time=from_time,
                to_time=to_time,
                limit=limit,
                include_partial=include_partial,
                requested_at=requested_at,
                allow_early_regular=allow_early_regular,
                price_view=price_view, analysis_anchor=analysis_anchor,
            )
        if requested_interval not in TAIWAN_INTRADAY_INTERVALS:
            raise ValueError("unsupported Taiwan Bar interval")

        now = _aware_taipei(requested_at or datetime.now(TAIWAN_TZ))
        requested_to = _aware_taipei(to_time or now)
        requested_from = _aware_taipei(
            from_time or default_taiwan_intraday_start(requested_interval, requested_to)
        )
        if requested_to <= requested_from:
            raise ValueError("to_time must be after from_time")

        instrument = resolve_taiwan_instrument(self._db, instrument_id)
        trading_policy = (
            continuous_taiwan_trading_policy(
                reason_code="INDEX_CONTINUOUS_TIME_BARS"
            )
            if instrument.instrument_type is InstrumentType.INDEX
            else resolve_taiwan_instrument_trading_policy(
                get_taiwan_disposition_status(
                    instrument.symbol,
                    market=str(instrument.venue or ""),
                    now=now,
                )
            )
        )
        trade_dates = _trading_dates(requested_from.date(), requested_to.date())
        presentation = taiwan_presentation_session(now)
        presentation_date = presentation["trade_date"]
        current_observing = presentation["state"] in {
            "today_pending",
            "observing",
        }

        base_bars = []
        base_coverage = []
        manifests: list[TaiwanSessionResolutionManifest] = []
        limitations: list[str] = []
        if not trading_policy.market_semantics_usable:
            limitations.extend(trading_policy.reason_codes)
        covered_sessions = 0
        current_coverage: TaiwanCurrentSessionCoverage | None = None
        reads = _request_bar_reads.get()
        repository = TaiwanIntradayBarRepository(self._db)
        for trade_date in trade_dates:
            current_session = bool(trade_date == presentation_date and (
                _session_scope is TaiwanBarSessionScope.CURRENT_SESSION or current_observing))
            session_key = ("intraday_resolution", id(self._db), instrument_id, now,
                           trade_date, current_session)
            if reads is not None and _current_session_base_snapshot is None and session_key in reads:
                session_bars, session_coverage, manifest, notes, counted, snapshot = reads[session_key]
                base_bars.extend(session_bars)
                base_coverage.extend(session_coverage)
                manifests.append(manifest)
                limitations.extend(notes)
                covered_sessions += counted
                if snapshot is not None:
                    current_coverage = snapshot
                continue
            notes_start = len(limitations)
            session_trading_policy = trading_policy
            if trade_date != now.date() and instrument.instrument_type is not InstrumentType.INDEX:
                session_trading_policy = resolve_taiwan_instrument_trading_policy(
                    get_taiwan_disposition_status(instrument.symbol,
                        market=str(instrument.venue or ""), now=now, trade_date=trade_date)
                )
                if not session_trading_policy.market_semantics_usable:
                    limitations.extend(session_trading_policy.reason_codes)
            requirement = _session_requirement(
                instrument=instrument,
                trade_date=trade_date,
                requested_at=now,
                current_session=current_session,
            )
            reusable = _current_session_base_snapshot if current_session else None
            result = None
            if reusable is None:
                result = MarketDataGateway().resolve_bars(
                    requirement,
                    reader=repository,
                )
                if not isinstance(result.resolved, ResolvedBarSeries):
                    raise RuntimeError("Taiwan Bar gateway returned non-Bar payload")
                resolved_session_bars = tuple(result.resolved.bars)
            else:
                resolved_session_bars = reusable.bars
            session_bars = tuple(
                item.model_copy(update={"finalization": BarFinalization.PROVISIONAL})
                if item.start_at <= now < item.end_at else item
                for item in resolved_session_bars
                if item.start_at <= now and is_taiwan_continuous_time_bar_start(item.start_at)
            )
            if len(session_bars) != len(resolved_session_bars):
                limitations.append("TW_CLOSING_AUCTION_TIME_BAR_REJECTED")
            if session_bars:
                base_bars.extend(session_bars)
            expected_elapsed = int((min(now, datetime.combine(trade_date, TAIWAN_CLOSING_AUCTION_TIME, tzinfo=TAIWAN_TZ))
                - datetime.combine(trade_date, TAIWAN_SESSION_OPEN_TIME, tzinfo=TAIWAN_TZ)).total_seconds() // 60)
            sparse = len(session_bars) < expected_elapsed
            session_coverage = continuous_session_coverage(
                session_bars,
                trade_date=trade_date,
                trading_policy_version=TAIWAN_TRADING_POLICY_VERSION,
                trading_policy=session_trading_policy,
                as_of=now,
                instrument=instrument,
                reconciled_empty_minutes=repository.reconciled_empty_minutes(
                    instrument, trade_date, now, session_bars) if sparse else None,
                opening_quote_evidence=(
                    TaiwanPublicQuoteRepository(self._db).load_opening_quote_evidence(
                        instrument, trade_date=trade_date, requested_at=now)
                    if sparse
                    else ()
                ),
            )
            expected_buckets = [item for item in session_coverage if item.expected_by_trading_policy]
            proven_empty = bool(expected_buckets) and all(
                item.status is BarBucketCoverageStatus.VERIFIED_NO_TRADE for item in expected_buckets)
            if session_bars or proven_empty:
                covered_sessions += 1
            base_coverage.extend(session_coverage)
            # The current unclosed minute can have real trades. Keep it out
            # of the completed-prefix manifest, but pass its observation to
            # aggregation so it is counted once in the provisional bucket.
            active_coverage = observed_trade_coverage(
                tuple(bar for bar in session_bars if bar.start_at <= now < bar.end_at),
                trading_policy_version=TAIWAN_TRADING_POLICY_VERSION)
            base_coverage.extend(active_coverage)

            if trade_date == presentation_date:
                current_coverage = _current_session_coverage(
                    session_coverage,
                    instrument=instrument,
                    snapshot_bars=session_bars,
                    trade_date=trade_date,
                    instrument_type=instrument.instrument_type,
                    session_closed=presentation["state"]
                    in {"completed", "previous_session"},
                )
                if current_coverage.repair_recommended:
                    limitations.append(
                        "TW_CURRENT_SESSION_BASELINE_REPAIR_RECOMMENDED"
                    )

            contributors = tuple(
                dict.fromkeys(
                    _candidate_id(item.lineage.provider, item.lineage.source)
                    for item in session_bars
                )
            )
            missing_count = sum(
                item.status.value == "missing_evidence" for item in session_coverage
            )
            coverage_status = (
                TaiwanHistoryStatus.MISSING
                if not session_bars and not proven_empty
                else TaiwanHistoryStatus.PARTIAL
                if missing_count or not session_trading_policy.market_semantics_usable
                else TaiwanHistoryStatus.READY
            )
            if reusable is not None:
                manifests.append(reusable.session_resolution[0].model_copy(update={
                    "coverage_status": coverage_status,
                    "market_semantics_usable": session_trading_policy.market_semantics_usable,
                }))
                limitations.extend(reusable.limitations)
                continue
            rejected_candidate_reasons: dict[str, list[str]] = {}
            for item in result.resolved.candidates:
                if item.eligible:
                    continue
                rejected_candidate_reasons.setdefault(
                    _candidate_id(item.provider, item.source),
                    [],
                ).append(item.reason_code)
            for item in result.candidate_rejections:
                rejected_candidate_reasons.setdefault(
                    _candidate_id(item.provider, item.source),
                    [],
                ).append(item.reason_code)
            manifests.append(
                TaiwanSessionResolutionManifest(
                    trade_date=trade_date,
                    resolution_mode=requirement.request.series_resolution,
                    current_session=current_session,
                    selected_candidate_id=None,
                    contributor_candidate_ids=contributors,
                    rejected_candidate_reasons={
                        candidate_id: tuple(dict.fromkeys(reasons))
                        for candidate_id, reasons in rejected_candidate_reasons.items()
                    },
                    filled_bucket_count=result.resolved.composition.filled_bucket_count,
                    conflict_bucket_count=result.resolved.composition.conflict_bucket_count,
                    market_semantics_usable=session_trading_policy.market_semantics_usable,
                    coverage_status=coverage_status,
                )
            )
            limitations.extend(result.limitations)
            if reads is not None and _current_session_base_snapshot is None:
                reads[session_key] = (session_bars, (*session_coverage, *active_coverage), manifests[-1],
                    tuple(limitations[notes_start:]), int(bool(session_bars or proven_empty)),
                    current_coverage if trade_date == presentation_date else None)

        ordered_base = tuple(sorted(base_bars, key=lambda item: item.start_at))
        ordered_coverage = tuple(
            sorted(base_coverage, key=lambda item: item.bucket_start)
        )
        if requested_interval == "1m":
            outward_bars = ordered_base
            outward_coverage = ordered_coverage
            aggregation_version = None
        else:
            outward_bars, outward_coverage = aggregate_intraday_1m(
                ordered_base,
                target_interval=requested_interval,
                bucket_coverage=ordered_coverage,
                as_of=now,
            )
            aggregation_version = TAIWAN_BAR_AGGREGATION_VERSION

        snapshot_bars = tuple(
            item
            for item in outward_bars
            if item.start_at < requested_to and item.end_at > requested_from
            and (include_partial or item.finalization.value != "provisional")
        )
        outward_coverage = tuple(
            item
            for item in outward_coverage
            if item.bucket_start < requested_to and item.bucket_end > requested_from
        )
        if current_coverage is not None:
            current_bars = tuple(bar for bar in snapshot_bars
                                 if _aware_taipei(bar.start_at).date() == current_coverage.trade_date)
            current_buckets = tuple(item for item in outward_coverage
                                    if _aware_taipei(item.bucket_start).date() == current_coverage.trade_date)
            snapshot_identity = build_taiwan_bar_series_identity(
                instrument=instrument,
                requested_interval=requested_interval,
                base_interval="1m",
                bars=current_bars,
                coverage=current_buckets,
                aggregation_version=aggregation_version,
                state={"scope": "current_session_snapshot"},
            )
            current_coverage = current_coverage.model_copy(
                update={
                    "snapshot_revision": snapshot_identity.series_revision,
                    "snapshot_bar_count": len(current_bars),
                    "snapshot_available_from": (
                        current_bars[0].start_at if current_bars else None
                    ),
                    "snapshot_available_to": (
                        current_bars[-1].end_at if current_bars else None
                    ),
                }
            )
        outward_bars = snapshot_bars[-limit:]
        available_from = outward_bars[0].start_at if outward_bars else None
        available_to = outward_bars[-1].end_at if outward_bars else None
        requested_session_count = len(trade_dates)
        requested_coverage_satisfied = (
            requested_session_count > 0
            and len(manifests) == requested_session_count
            and all(
                item.coverage_status is TaiwanHistoryStatus.READY
                for item in manifests
            )
        )
        history_status = (
            TaiwanHistoryStatus.MISSING
            if covered_sessions == 0
            else TaiwanHistoryStatus.READY
            if requested_coverage_satisfied
            else TaiwanHistoryStatus.WARMING_UP
            if from_time is None
            else TaiwanHistoryStatus.PARTIAL
        )
        history_limitations = (
            ()
            if requested_coverage_satisfied
            else ("TW_CANONICAL_1M_HISTORY_INCOMPLETE",)
        )
        history = TaiwanHistoryCoverage(
            requested_from=requested_from,
            requested_to=requested_to,
            available_from=available_from,
            available_to=available_to,
            requested_session_count=requested_session_count,
            covered_session_count=covered_sessions,
            history_status=history_status,
            requested_coverage_satisfied=requested_coverage_satisfied,
            limitations=history_limitations,
        )
        identity = build_taiwan_bar_series_identity(
            instrument=instrument,
            requested_interval=requested_interval,
            base_interval="1m",
            bars=outward_bars,
            coverage=outward_coverage,
            aggregation_version=aggregation_version,
            state={
                "history_status": history_status.value,
                "requested_coverage_satisfied": requested_coverage_satisfied,
                "session_resolution": [
                    {
                        "trade_date": item.trade_date.isoformat(),
                        "resolution_mode": item.resolution_mode.value,
                        "coverage_status": item.coverage_status.value,
                        "filled_bucket_count": item.filled_bucket_count,
                        "conflict_bucket_count": item.conflict_bucket_count,
                    }
                    for item in manifests
                ],
            },
        )
        coverage_by_start = {item.bucket_start: item for item in outward_coverage}
        # Conflict counts describe differences already resolved by candidate
        # priority; selected bars retain the resolver's per-bucket qualification.
        usable_dates = {item.trade_date for item in manifests if item.market_semantics_usable}
        outward_states = []
        for item in outward_bars:
            coverage = coverage_by_start.get(item.start_at)
            missing = getattr(coverage, "missing_evidence_count", 0)
            if isinstance(coverage, BarBucketCoverage) and coverage.status is BarBucketCoverageStatus.MISSING_EVIDENCE:
                missing = 1
            complete = coverage is not None and missing == 0 and item.start_at.astimezone(TAIWAN_TZ).date() in usable_dates
            ready = complete and item.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
            outward_states.append(TaiwanBarOutwardState(
                start_at=item.start_at, finalization=item.finalization, authority=item.lineage.authority,
                official=False, release_status=TaiwanReleaseStatus.NOT_APPLICABLE,
                reconciliation_status=TaiwanReconciliationStatus.NOT_APPLICABLE,
                persisted=requested_interval == "1m", source_interval="1m", technical_eligible=ready,
                source_point_count=getattr(coverage, "component_count", 1), missing_evidence_count=missing,
                quality_status="ok" if ready else "partial",
                gap_reason="MISSING_BASE_1M_EVIDENCE" if missing else None,
            ))
        return TaiwanBarSeriesRead(
            instrument=instrument,
            requested_interval=requested_interval,
            base_interval="1m",
            market_phase=taiwan_market_session_phase(now),
            derived=requested_interval != "1m",
            aggregation_version=aggregation_version,
            bars=outward_bars,
            bar_states=tuple(outward_states),
            bucket_coverage=outward_coverage,
            history=history,
            session_resolution=tuple(manifests),
            current_session_coverage=current_coverage,
            identity=identity,
            limitations=tuple(dict.fromkeys((*limitations, *history_limitations))),
        )

    def _completed_daily_inputs(self, repository, requirement: DataRequirementV2, *, prefix=None):
        """Share exact completed-day evidence only inside the existing read scope."""
        reads = _request_bar_reads.get()
        identity = (id(self._db), repository._price_only_research,
                    repository._allow_early_regular, requirement.model_dump_json())
        key = ("completed_daily_inputs", *identity, prefix.model_dump_json() if prefix else None)
        body_key = ("completed_daily_body", *identity)
        if reads is not None and key in reads:
            return reads[key]
        base_bars, day_states, limitations = [], [], []
        for window in (prefix, requirement) if prefix else (requirement,):
            # Weekly and monthly windows can share a 5000-row body but require
            # different first-period prefixes. Only reuse the unstitched body.
            shared_body = prefix is not None and window is requirement and reads is not None
            if shared_body and body_key in reads:
                result, states = reads[body_key]
                base_bars.extend(result.resolved.bars)
                limitations.extend(result.limitations)
                day_states.extend(states)
                continue
            with repository.completed_daily_candidate_read_scope():
                result = MarketDataGateway().resolve_bars(
                    window, reader=TaiwanCompletedDailyCandidateReader(repository),
                )
                if not isinstance(result.resolved, ResolvedBarSeries):
                    raise RuntimeError("Taiwan daily gateway returned non-Bar payload")
                base_bars.extend(result.resolved.bars)
                limitations.extend(result.limitations)
                states = tuple(repository.resolve_daily_days(
                    instrument=window.target.instrument,
                    start_date=window.request.start_at.astimezone(TAIWAN_TZ).date(),
                    end_date=window.request.end_at.astimezone(TAIWAN_TZ).date(),
                    resolved_bars=result.resolved.bars,
                    max_rows=window.bounds.max_rows,
                ))
                if shared_body:
                    reads[body_key] = result, states
                day_states.extend(states)
        # Carry-forward and event-reference bars need the continuous raw evidence
        # across a page boundary, including its preceding canonical close.
        if prefix:
            result = result.model_copy(update={"limitations": tuple(dict.fromkeys(limitations))})
        base_bars, day_states = repository.complete_no_trade_bars(
            resolved_bars=base_bars, day_states=day_states,
        )
        metadata = repository.outward_state_metadata(tuple(
            item.lineage.observation_id for item in base_bars if item.lineage.observation_id
        ))
        inputs = (result, tuple(base_bars), tuple(day_states), metadata)
        if reads is not None:
            reads[key] = inputs
        return inputs

    def _read_daily_bars(
        self,
        *,
        instrument_id: str,
        requested_interval: str,
        from_time: datetime | None,
        to_time: datetime | None,
        limit: int,
        include_partial: bool,
        requested_at: datetime | None,
        allow_early_regular: bool = False,
        price_view: str = "raw",
        analysis_anchor: date | None = None,
    ) -> TaiwanBarSeriesRead:
        now = _aware_taipei(requested_at or datetime.now(TAIWAN_TZ))
        requested_to = _aware_taipei(to_time or now)
        daily_end = (requested_to - timedelta(microseconds=1)).date()
        anchor = None
        if price_view == "analysis":
            from app.market.taiwan_rules import expected_daily_research_date
            anchor = analysis_anchor or min(daily_end, expected_daily_research_date(now=now))
            if anchor > min(daily_end, now.date()):
                raise ValueError("Analysis anchor exceeds event-date bound")
            daily_end = anchor
        instrument = resolve_taiwan_instrument(self._db, instrument_id)
        reads = _request_bar_reads.get()
        repository = TaiwanOfficialDailyBarRepository(
            self._db,
            # The replay key binds the immutable raw ID, digest, parser, source and symbol.
            # Each reader still selects its own visible revisions and checks release eligibility.
            receipt_replays=reads.setdefault(("receipt_replays", self._db.get_bind()), {}) if reads is not None else None,
            request_reads=reads,
            available_at=now, price_only_research=price_view == "analysis",
            allow_early_regular=(include_partial or allow_early_regular) and requested_interval == "1d",
        )
        base_row_limit = min(
            5000,
            limit
            * (
                1
                if requested_interval == "1d"
                else 6
                if requested_interval == "1w"
                else 24
            ),
        )
        lookback_days = min(
            36_600,
            max(
                limit
                * (
                    2
                    if requested_interval == "1d"
                    else 8
                    if requested_interval == "1w"
                    else 32
                ),
                31,
            ),
        )
        # The same profile receipt must bound the component read and the
        # aggregated period's missing-session count, including historical PIT.
        @cache
        def verified_listing():
            from app.market.tw_company_profile import read_taiwan_listing
            return read_taiwan_listing(self._db, instrument, now)

        prefix = None
        listing_limitations = []
        if from_time is not None:
            requested_from = _aware_taipei(from_time)
        else:
            horizon_key = ("observed_daily_horizon", id(self._db), instrument, now, daily_end,
                           base_row_limit, repository._allow_early_regular)
            if reads is not None and horizon_key in reads:
                latest_start = reads[horizon_key]
            else:
                latest_start = repository.latest_candidate_start_date(
                    instrument=instrument, end_date=daily_end, max_rows=base_row_limit,
                    include_observed_history=True,
                )
                if reads is not None:
                    reads[horizon_key] = latest_start
            requested_from = (
                datetime.combine(latest_start, time.min, tzinfo=TAIWAN_TZ)
                if latest_start is not None
                else min(requested_to, datetime.combine(daily_end + timedelta(days=1), time.min, TAIWAN_TZ))
                     - timedelta(days=lookback_days)
            )
            if latest_start is not None and requested_interval in {"1w", "1mo"}:
                first = _period_start(latest_start, requested_interval)
                if first < latest_start:
                    listing = verified_listing()
                    if listing and first < listing.listed_date <= latest_start:
                        first = listing.listed_date
                        listing_limitations.append(
                            f"TW_COMPONENT_EXPECTATION_FROM_VERIFIED_LISTING:{first}:raw_fetch_result:{listing.raw_result_id}")
                extra_days = (latest_start - first).days
                requested_from = datetime.combine(first, time.min, TAIWAN_TZ)
                if base_row_limit + extra_days <= 5000:
                    base_row_limit += extra_days
                elif extra_days:
                    # The repository accepts at most 5000 observations per read.
                    # Preserve that entire horizon and read only its first period's prefix.
                    prefix = build_taiwan_daily_cache_requirement(
                        instrument=instrument, from_date=first, to_date=latest_start - timedelta(days=1),
                        requested_at=now, max_rows=extra_days, minimum_authority=AuthorityClass.DERIVED,
                    )
        if requested_to <= requested_from:
            raise ValueError("to_time must be after from_time")
        requirement = build_taiwan_daily_cache_requirement(
            instrument=instrument,
            from_date=latest_start if prefix else requested_from.date(),
            # A valid explicit window may lie wholly after the requested
            # analysis anchor. The bounded query can inspect one day; the
            # existing anchor predicate then yields the correct empty series.
            to_date=max(requested_from.date(), daily_end),
            requested_at=now,
            max_rows=base_row_limit,
            minimum_authority=AuthorityClass.DERIVED,
            purpose=DataPurpose.RESEARCH if (include_partial or allow_early_regular) and requested_interval == "1d" else DataPurpose.VIEWER,
        )
        if prefix:
            result, completed_bars, day_states, metadata = self._completed_daily_inputs(repository, requirement, prefix=prefix)
        else:
            result, completed_bars, day_states, metadata = self._completed_daily_inputs(repository, requirement)
        base_bars = list(completed_bars)
        from app.market.tw_daily_day_state import TaiwanDailyState
        from app.market.taiwan_rules import expected_daily_price_date
        completed_through = expected_daily_price_date(
            now=now, allow_early_regular=repository._allow_early_regular)
        # A requested calendar day can still be forming. Its minute overlay
        # has its own coverage; it is not an overdue official daily input.
        day_states = tuple(item for item in day_states if item.trade_date <= completed_through
                           or item.state is not TaiwanDailyState.MISSING_EVIDENCE)
        nontrading_dates = frozenset(item.trade_date for item in day_states
            if item.state is TaiwanDailyState.INSTRUMENT_SUSPENDED)
        expected_sessions = tuple(item.trade_date for item in day_states if item.confirmed_expected_session)
        conflicted_dates = {item.trade_date for item in day_states
                            if item.state is TaiwanDailyState.CONFLICTED_EVIDENCE}
        projection_limitations = [f"TW_DAILY_DAY_STATE:{item.trade_date}:{item.state.value}:{blocker}"
                                  for item in day_states for blocker in item.blockers]
        projection_limitations.extend(
            limitation for bar in base_bars if bar.derivation_kind
            for limitation in bar.limitations)
        base_states: list[TaiwanBarOutwardState] = []
        for item in base_bars:
            state = metadata.get(item.lineage.observation_id or "", {})
            base_states.append(
                TaiwanBarOutwardState(
                    start_at=item.start_at,
                    finalization=item.finalization,
                    authority=item.lineage.authority,
                    official=bool(
                        state.get("official")
                        if state.get("official") is not None
                        else item.lineage.authority is AuthorityClass.EXCHANGE
                    ),
                    release_status=(TaiwanReleaseStatus.PENDING_RELEASE
                        if state.get("release_status") == "regular_research"
                        else TaiwanReleaseStatus(state.get("release_status") or "released")),
                    reconciliation_status=TaiwanReconciliationStatus(
                        state.get("reconciliation_status") or "pending"
                    ),
                    persisted=not (item.lineage.authority is AuthorityClass.DERIVED and item.derivation_kind in {
                        "official_zero_trade_carry_forward", "official_zero_trade_event_reference"}),
                    source_interval="1d",
                    technical_eligible=(
                        state.get("release_status") != "regular_research"
                        and
                        state.get("reconciliation_status") != "mismatched"
                        and item.start_at.astimezone(TAIWAN_TZ).date() not in conflicted_dates
                    ),
                    research_eligible=(
                        state.get("release_status") == "regular_research"
                        and "OFFICIAL_FINAL_PENDING" in item.limitations
                        and item.finalization is BarFinalization.FINAL
                        and item.lineage.authority is AuthorityClass.EXCHANGE
                        and state.get("reconciliation_status") != "mismatched"
                        and item.start_at.astimezone(TAIWAN_TZ).date() not in conflicted_dates
                    ),
                )
            )

        current_date = taiwan_presentation_session(now)["trade_date"]
        current_session_from = datetime.combine(
            current_date,
            TAIWAN_SESSION_OPEN_TIME,
            tzinfo=TAIWAN_TZ,
        )
        current_session_to = min(
            requested_to,
            datetime.combine(
                current_date,
                TAIWAN_SESSION_CLOSE_TIME,
                tzinfo=TAIWAN_TZ,
            ),
        )
        if (
            include_partial
            and (anchor is None or current_date <= anchor)
            and requested_from.date() <= current_date <= requested_to.date()
            and not any(item.start_at.date() == current_date for item in base_bars)
            and current_session_to > current_session_from
        ):
            current_1m = self.read_bars(
                instrument_id=instrument.symbol,
                interval="1m",
                from_time=current_session_from,
                to_time=current_session_to,
                limit=500,
                include_partial=True,
                requested_at=now,
            )
            expected_coverage = tuple(
                item
                for item in current_1m.bucket_coverage
                if item.expected_by_trading_policy
            )
            coverage_complete = (
                current_1m.history.requested_coverage_satisfied
                and bool(expected_coverage)
                and all(
                    item.status.value
                    in {"observed_trade", "verified_no_trade"}
                    for item in expected_coverage
                )
            )
            if current_1m.bars:
                try:
                    formal_close_component = _qualified_formal_close_component(
                        self._db,
                        instrument=instrument,
                        trade_date=current_date,
                        requested_at=now,
                    )
                    projection = aggregate_completed_session_to_1d(
                        current_1m.bars,
                        output_provider="omi_taiwan_bar_service",
                        output_source="tw.current_session.daily_projection",
                        source_interval="1m",
                        coverage_complete=coverage_complete,
                        as_of=now,
                        formal_close_component=formal_close_component,
                    )
                except TaiwanDailyMaterializationComponentsOverlapError:
                    projection_limitations.extend(
                        (
                            "TW_CURRENT_SESSION_DAILY_PROJECTION_INVALID",
                            "TW_CURRENT_SESSION_DAILY_COMPONENTS_OVERLAP",
                        )
                    )
                else:
                    base_bars.append(projection)
                    base_states.append(
                        TaiwanBarOutwardState(
                            start_at=projection.start_at,
                            finalization=projection.finalization,
                            authority=AuthorityClass.DERIVED,
                            official=False,
                            release_status=TaiwanReleaseStatus.PENDING_RELEASE,
                            reconciliation_status=TaiwanReconciliationStatus.PENDING,
                            persisted=False,
                            source_interval="1m",
                            technical_eligible=False,
                            missing_evidence_count=current_1m.current_session_coverage.missing_bucket_count
                                if current_1m.current_session_coverage else None,
                            gap_reason=None if coverage_complete else "DAILY_COMPONENT_COVERAGE_INCOMPLETE",
                        )
                    )

        analysis_basis = None
        if price_view == "analysis":
            pairs = [(bar, state) for bar, state in zip(base_bars, base_states)
                     if bar.start_at.astimezone(TAIWAN_TZ).date() <= anchor]
            # The raw reader over-reads daily components to find N periods.
            # Only periods actually returned can require a rebasing event.
            if pairs and requested_interval != "1d":
                lower = sorted({_period_start(bar.start_at.astimezone(TAIWAN_TZ).date(), requested_interval)
                                for bar, _ in pairs})[-limit:][0]
                pairs = [(bar, state) for bar, state in pairs if bar.start_at.astimezone(TAIWAN_TZ).date() >= lower]
                requested_from = max(requested_from, datetime.combine(lower, time.min, TAIWAN_TZ))
            base_bars, base_states = [p[0] for p in pairs], [p[1] for p in pairs]
            base_bars, analysis_basis = self.analysis_daily_prices(tuple(base_bars), anchor=anchor, requested_at=now)
            base_states = [state.model_copy(update={"authority": bar.lineage.authority,
                "official": False, "persisted": False}) if bar.price_basis == "adjusted" else state
                for bar, state in zip(base_bars, base_states)]
            day_states = tuple(state for state in day_states if requested_from.date() <= state.trade_date <= anchor)
            expected_sessions = tuple(day for day in expected_sessions if requested_from.date() <= day <= anchor)
            projection_limitations = [f"TW_DAILY_DAY_STATE:{item.trade_date}:{item.state.value}:{blocker}"
                for item in day_states for blocker in item.blockers]
            projection_limitations.extend(limitation for bar in base_bars for limitation in bar.limitations)
        paired = sorted(zip(base_bars, base_states), key=lambda item: item[0].start_at)
        ordered_base = tuple(item[0] for item in paired)
        ordered_states = tuple(item[1] for item in paired)
        if requested_interval == "1d":
            outward_bars = ordered_base
            outward_states = ordered_states
            aggregation_version = None
        else:
            outward_bars = aggregate_daily_1d(
                ordered_base,
                target_interval=requested_interval,
            )
            component_dates = {
                base.start_at.astimezone(TAIWAN_TZ).date() for base in ordered_base
            }
            period_technical_eligible = _period_technical_eligibility(paired)
            earliest_component_date = min(component_dates, default=None)
            def missing_period_components(item: BarObservation) -> int | None:
                first = item.start_at.astimezone(TAIWAN_TZ).date()
                first = _period_start(first, requested_interval)
                # end_at is the last observed daily component, not a claim that
                # the current week/month has completed.
                period_end = (
                    first + timedelta(days=6)
                    if requested_interval == "1w"
                    else (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
                )
                last = min(period_end, current_date, completed_through,
                           anchor or requested_to.astimezone(TAIWAN_TZ).date())
                if first > last:
                    # The new period has provisional observations but no daily
                    # component due for official release yet.
                    return 0
                if not all(has_taiwan_calendar_year(year) for year in range(first.year, last.year + 1)):
                    # Weekday fallback cannot prove historical holiday gaps.
                    return None
                missing = set(_trading_dates(first, last)) - nontrading_dates - component_dates
                if earliest_component_date is not None and any(day < earliest_component_date for day in missing):
                    listing = verified_listing()
                    if listing and listing.listed_date <= earliest_component_date:
                        # A completed IPO month contains only the instrument's
                        # actual sessions. This never manufactures pre-IPO bars,
                        # excuses post-listing holes, or changes the full seed.
                        excluded = {day for day in missing if day < listing.listed_date}
                        if excluded:
                            missing -= excluded
                            projection_limitations.append(
                                f"TW_COMPONENT_EXPECTATION_FROM_VERIFIED_LISTING:{listing.listed_date}:raw_fetch_result:{listing.raw_result_id}")
                return len(missing)

            outward_states = tuple(
                TaiwanBarOutwardState(
                    start_at=item.start_at,
                    finalization=item.finalization,
                    authority=AuthorityClass.DERIVED,
                    official=False,
                    release_status=TaiwanReleaseStatus.NOT_APPLICABLE,
                    reconciliation_status=(
                        TaiwanReconciliationStatus.NOT_APPLICABLE
                    ),
                    persisted=False,
                    source_interval="1d",
                    component_missing_trading_day_count=missing_period_components(item),
                    technical_eligible=period_technical_eligible(item.start_at, item.end_at),
                )
                for item in outward_bars
            )
            aggregation_version = TAIWAN_BAR_AGGREGATION_VERSION
        selected_pairs = tuple(
            (bar, state)
            for bar, state in zip(outward_bars, outward_states)
            if bar.start_at < requested_to and bar.end_at > requested_from
            and (include_partial or bar.finalization.value != "provisional")
        )[-limit:]
        outward_bars = tuple(item[0] for item in selected_pairs)
        outward_states = tuple(item[1] for item in selected_pairs)
        coverage = observed_trade_coverage(
            outward_bars,
            trading_policy_version="tw.trading_policy.daily.v1",
        )
        last_requested_day = min((requested_to - timedelta(microseconds=1)).date(),
                                 current_date, completed_through, anchor or current_date)
        requested_dates = [day for day in expected_sessions
                           if requested_from.date() <= day <= last_requested_day]
        calendar_unknown = sum(item.market_open is None for item in day_states
                               if requested_from.date() <= item.trade_date <= last_requested_day)
        covered_dates = {item.start_at.date() for item in ordered_base}
        covered_session_count = len(set(requested_dates) & covered_dates)
        history_status = (
            TaiwanHistoryStatus.MISSING
            if not ordered_base
            else TaiwanHistoryStatus.READY
            if requested_dates and covered_session_count == len(requested_dates) and not calendar_unknown
            else TaiwanHistoryStatus.PARTIAL
        )
        history = TaiwanHistoryCoverage(
            requested_from=requested_from,
            requested_to=requested_to,
            available_from=(outward_bars[0].start_at if outward_bars else None),
            available_to=(outward_bars[-1].end_at if outward_bars else None),
            requested_session_count=len(requested_dates),
            covered_session_count=covered_session_count,
            confirmed_missing_session_count=len(requested_dates) - covered_session_count,
            calendar_unknown_day_count=calendar_unknown,
            history_status=history_status,
            requested_coverage_satisfied=(
                bool(requested_dates)
                and not calendar_unknown
                and covered_session_count == len(requested_dates)
            ),
            limitations=(
                *(("TW_CANONICAL_1D_HISTORY_INCOMPLETE",) if covered_session_count < len(requested_dates) else ()),
                *(("MARKET_CALENDAR_COVERAGE_UNKNOWN",) if calendar_unknown else ()),
            ),
        )
        identity = build_taiwan_bar_series_identity(
            instrument=instrument,
            requested_interval=requested_interval,
            base_interval="1d",
            bars=outward_bars,
            coverage=coverage,
            aggregation_version=aggregation_version,
            json_state={
                "history_status": history_status.value,
                "day_states": [item.model_dump(mode="json") for item in day_states],
                "bar_states": [item.model_dump(mode="json") for item in outward_states],
                **({"analysis_basis": analysis_basis["revision"]} if analysis_basis else {}),
            },
        )
        return TaiwanBarSeriesRead(
            instrument=instrument,
            requested_interval=requested_interval,
            base_interval="1d",
            market_phase=taiwan_market_session_phase(now),
            derived=requested_interval != "1d" or any(bar.derivation_kind for bar in outward_bars),
            nontrading_dates=tuple(sorted(nontrading_dates)),
            expected_sessions=expected_sessions,
            day_states=day_states,
            aggregation_version=aggregation_version,
            bars=outward_bars,
            bar_states=outward_states,
            bucket_coverage=coverage,
            history=history,
            session_resolution=(),
            identity=identity,
            analysis_basis=analysis_basis,
            limitations=tuple(
                dict.fromkeys(
                    (
                        *result.limitations,
                        *listing_limitations,
                        *history.limitations,
                        *projection_limitations,
                        *(
                            ("TW_DAILY_RECONCILIATION_MISMATCH",)
                            if any(
                                item.reconciliation_status
                                is TaiwanReconciliationStatus.MISMATCHED
                                for item in outward_states
                            )
                            else ()
                        ),
                    )
                )
            ),
        )


def read_taiwan_index_intraday_bars(
    db: Session,
    *,
    index_id: str,
    interval: str = "1m",
    trade_date: date | None = None,
    requested_at: datetime | None = None,
) -> TaiwanBarSeriesRead:
    """Read one exact index session at the requested interval from Canonical 1m."""

    scope, _, bounds = taiwan_requested_bar_scope(trade_date, requested_at=requested_at)
    return TaiwanBarService(db).read_scoped_bars(
        instrument_id=index_id,
        interval=interval,
        limit=500,
        session_scope=scope,
        **bounds,
    )


def taiwan_requested_bar_scope(
    trade_date: date | None,
    *,
    requested_at: datetime | None = None,
) -> tuple[TaiwanBarSessionScope, date, dict[str, datetime]]:
    """Bind an optional exact date to the canonical presentation-session window."""

    now, current_date, _, _ = taiwan_current_session_bar_window(requested_at)
    if trade_date is None or trade_date == current_date:
        return TaiwanBarSessionScope.CURRENT_SESSION, current_date, {"requested_at": now}
    return TaiwanBarSessionScope.HISTORY, trade_date, {
        "requested_at": now,
        "from_time": datetime.combine(trade_date, TAIWAN_SESSION_OPEN_TIME, TAIWAN_TZ),
        "to_time": datetime.combine(trade_date, TAIWAN_SESSION_CLOSE_TIME, TAIWAN_TZ)
        + timedelta(minutes=1),
    }


def taiwan_current_session_bar_window(
    requested_at: datetime | None = None,
) -> tuple[datetime, date, datetime, datetime]:
    """Resolve the one presentation-session time window used by all consumers."""

    local_now = _aware_taipei(requested_at or datetime.now(TAIWAN_TZ))
    presentation = taiwan_presentation_session(local_now)
    trade_date = presentation["trade_date"]
    if not isinstance(trade_date, date):
        raise RuntimeError("Taiwan presentation session returned invalid trade date")
    from_time = datetime.combine(
        trade_date,
        TAIWAN_SESSION_OPEN_TIME,
        tzinfo=TAIWAN_TZ,
    )
    session_end = datetime.combine(
        trade_date,
        TAIWAN_SESSION_CLOSE_TIME,
        tzinfo=TAIWAN_TZ,
    ) + timedelta(minutes=1)
    to_time = min(local_now, session_end) if trade_date == local_now.date() else session_end
    if to_time <= from_time:
        to_time = from_time + timedelta(minutes=1)
    return local_now, trade_date, from_time, to_time


def project_taiwan_index_intraday_bars(
    series: TaiwanBarSeriesRead,
) -> dict[str, object]:
    """Project the canonical Bar contract without re-resolving providers."""

    payload = series.model_dump(mode="json")
    latest = series.bars[-1] if series.bars else None
    trade_dates = tuple(item.trade_date for item in series.session_resolution)
    return {
        **payload,
        "kind": "taiwan_index_intraday_bars",
        "trade_date": trade_dates[0].isoformat() if len(trade_dates) == 1 else None,
        "provider": latest.lineage.provider if latest is not None else None,
        "source": latest.lineage.source if latest is not None else None,
        "points": [
            {
                "time": bar.start_at.isoformat(),
                "bar_time": bar.start_at.isoformat(),
                "event_time": bar.lineage.event_at.isoformat() if bar.lineage.event_at else None,
                "bucket_end": bar.end_at.isoformat(),
                "price": float(bar.close_price),
                "close": float(bar.close_price),
                "provider": bar.lineage.provider,
                "source": bar.lineage.source,
            }
            for bar in series.bars
        ],
    }


__all__ = [
    "TaiwanBarService",
    "project_taiwan_index_intraday_bars",
    "read_taiwan_index_intraday_bars",
    "taiwan_current_session_bar_window",
]
