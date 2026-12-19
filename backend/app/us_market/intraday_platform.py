"""Gateway-first US quote and intraday application boundary."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from collections.abc import Callable
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.market_data.contracts import (
    BarFinalization,
    BarObservation,
    MarketSession,
    ResolvedEvidenceStatus,
)
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market_data.gateway import MarketDataGateway
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    BarCoverageRequirement,
    BarSeriesResolutionMode,
    CompletedBarFreshness,
    CompletedBarSessionWindow,
    DataRequirementV2,
    EvidenceTarget,
    FreshnessBasis,
    FreshnessRequirement,
    InstrumentTarget,
    MarketDataResultV1,
    QualityRequirement,
    RequestBounds,
    SnapshotCapabilityRequest,
)
from app.market_data.policies import DataPurpose, RealtimePolicy
from app.market_data.provider_catalog import ProviderCapabilityDescriptorV2, ProviderResourceRouteV2
from app.us_market.daily_market_state import (
    USInstrumentIdentity, resolve_us_instrument_identities, resolve_us_instrument_identity,
)
from app.us_market.intraday_acquisition import USIntradayAcquisitionExecutor
from app.us_market.intraday_profiles import (
    US_BOOTSTRAP_INTRADAY_PROFILE,
    US_RECURRING_INTRADAY_PROFILE,
    USIntradayOperationProfile,
)
from app.us_market.intraday_read_model_cache import invalidate_us_intraday_read_cache
from app.us_market.intraday_repository import (
    USIntradayBarRepository,
    USIntradayVolumeSession,
    USQuoteRepository,
)
from app.us_market.intraday_transaction import USIntradayBarTransaction, USQuoteTransaction
from app.us_market.market_data.descriptors import US_INTRADAY_PROVIDER_DESCRIPTORS, US_QUOTE_PROVIDER_DESCRIPTORS
from app.us_market.market_data_projection import project_resolved_us_bars, project_resolved_us_quote
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.trading_calendar import is_us_trading_day, us_session_close_time, us_post_market_close_time
from app.us_market.historical_intraday import (
    US_INTRADAY_HISTORY_DAYS,
    completed_intraday_window,
    requested_us_intraday_scope,
    USIntradayRequestedScope,
    session_intraday_coverage,
)


US_EASTERN = ZoneInfo("America/New_York")
US_INTRADAY_CACHE_HISTORY_DAYS = US_INTRADAY_HISTORY_DAYS
# Compatibility export for callers that only need the historical hard ceiling.
US_INTRADAY_ACQUISITION_HISTORY_DAYS = (
    US_BOOTSTRAP_INTRADAY_PROFILE.acquisition_history_days
)


def _completed_minute_freshness(now: datetime) -> CompletedBarFreshness:
    """Resolve market sessions here; the shared policy only evaluates supplied grids."""
    day = now.astimezone(US_EASTERN).date()
    windows = []
    if is_us_trading_day(day):
        opening = datetime.combine(day, time(9, 30), US_EASTERN)
        closing = datetime.combine(day, us_session_close_time(day), US_EASTERN)
        boundaries = (datetime.combine(day, time(4), US_EASTERN), opening,
                      closing, closing + timedelta(minutes=1),
                      datetime.combine(day, us_post_market_close_time(day), US_EASTERN))
        windows = [CompletedBarSessionWindow(start_at=start, end_at=end)
                   for start, end in zip(boundaries, boundaries[1:])]
    return CompletedBarFreshness(provider_keys=("twelve_data",), interval="1m", interval_seconds=60,
                                 session_windows=tuple(windows))

@dataclass(frozen=True, slots=True)
class USIntradayPlatformResult:
    identity: USInstrumentIdentity
    result: MarketDataResultV1
    projection: dict
    profile_id: str
    postcondition_satisfied: bool
    postcondition_reasons: tuple[str, ...] = ()


def _postcondition(
    result: MarketDataResultV1,
    *,
    profile: USIntradayOperationProfile,
) -> tuple[bool, tuple[str, ...]]:
    resolved = result.resolved
    selected = bool(
        getattr(resolved, "quote", None) is not None
        or getattr(resolved, "bars", ())
    )
    health = resolved.health
    reasons: list[str] = []
    if not selected:
        reasons.append("REQUIRED_EVIDENCE_MISSING")
    if not health.facts_usable:
        reasons.append("REQUIRED_FACTS_UNUSABLE")
    if health.status is ResolvedEvidenceStatus.POLICY_UNSATISFIED:
        reasons.append("RESOLUTION_POLICY_UNSATISFIED")
    if health.status is ResolvedEvidenceStatus.STALE:
        if (
            profile.evidence_target is EvidenceTarget.LATEST_AVAILABLE
            and selected
            and health.facts_usable
        ):
            reasons.append("LATEST_AVAILABLE_STALE_ACCEPTED")
        else:
            reasons.append("FRESHNESS_POSTCONDITION_UNSATISFIED")
    blocking = {
        "REQUIRED_EVIDENCE_MISSING",
        "REQUIRED_FACTS_UNUSABLE",
        "RESOLUTION_POLICY_UNSATISFIED",
        "FRESHNESS_POSTCONDITION_UNSATISFIED",
    }
    return not any(reason in blocking for reason in reasons), tuple(reasons)


def _session(now: datetime) -> MarketSession:
    local = now.astimezone(US_EASTERN)
    if not is_us_trading_day(local.date()):
        return MarketSession.CLOSED
    return us_session_for_timestamp(now)


def _baseline(current_volume: int | None, samples: list[tuple[object, int]], days: int) -> dict:
    selected = samples[-days:]
    values = [value for _trade_date, value in selected]
    baseline = float(median(values)) if values else None
    return {
        "requested_days": days,
        "sample_days": len(values),
        "median_cumulative_volume": baseline,
        "pace_ratio": (
            current_volume / baseline
            if current_volume is not None and baseline not in {None, 0}
            else None
        ),
        "sample_trade_dates": [str(trade_date) for trade_date, _value in selected],
    }


def build_us_resolved_volume_pace(
    *,
    symbol: str,
    intraday_bars: tuple[BarObservation, ...],
    daily_bars: tuple[BarObservation, ...],
    historical_sessions: tuple[USIntradayVolumeSession, ...] | None = None,
) -> dict:
    """Build volume pace only from already-resolved Intraday and Daily series."""

    regular = [
        bar
        for bar in intraday_bars
        if bar.volume is not None
        and us_session_for_timestamp(bar.start_at) is MarketSession.CONTINUOUS
    ]
    if not regular:
        return {
            "kind": "stock_same_time_volume_pace",
            "stock_id": symbol,
            "market": "US",
            "session_scope": "regular",
            "status": "empty",
            "current_cumulative_volume": None,
            "same_time_baseline_5d": _baseline(None, [], 5),
            "same_time_baseline_20d": _baseline(None, [], 20),
            "warnings": ["Resolved regular-session intraday volume is unavailable."],
            "source_refs": [
                {"type": "dataset", "name": "us.intraday.bars"},
                {"type": "dataset", "name": "us.daily.ohlcv"},
            ],
        }
    grouped: dict[object, list[BarObservation]] = {}
    for bar in regular:
        trade_date = bar.start_at.astimezone(US_EASTERN).date()
        grouped.setdefault(trade_date, []).append(bar)
    current_date = max(grouped)
    current_bars = sorted(grouped[current_date], key=lambda item: item.start_at)
    latest = current_bars[-1].start_at.astimezone(US_EASTERN)
    comparison = (latest.hour, latest.minute)
    current_volume = sum(int(bar.volume.value) for bar in current_bars if bar.volume is not None)
    daily_totals = {
        bar.end_at.astimezone(US_EASTERN).date(): int(bar.volume.value)
        for bar in daily_bars
        if bar.volume is not None
    }
    samples: list[tuple[object, int]] = []
    incomplete: list[str] = []
    missing_daily: list[str] = []
    historical = (
        tuple(
            (
                item.trade_date,
                item.cumulative_volume,
                item.total_volume,
            )
            for item in historical_sessions
            if item.trade_date < current_date
        )
        if historical_sessions is not None
        else tuple(
            (
                trade_date,
                sum(
                    int(bar.volume.value)
                    for bar in grouped[trade_date]
                    if bar.volume is not None
                    and (
                        bar.start_at.astimezone(US_EASTERN).hour,
                        bar.start_at.astimezone(US_EASTERN).minute,
                    )
                    <= comparison
                ),
                sum(
                    int(bar.volume.value)
                    for bar in grouped[trade_date]
                    if bar.volume is not None
                ),
            )
            for trade_date in sorted(date for date in grouped if date < current_date)
        )
    )
    for trade_date, cumulative, intraday_total in historical:
        daily_total = daily_totals.get(trade_date)
        if daily_total is None or daily_total <= 0:
            missing_daily.append(str(trade_date))
            continue
        completion_ratio = intraday_total / daily_total
        if not 0.85 <= completion_ratio <= 1.15:
            incomplete.append(str(trade_date))
            continue
        samples.append((trade_date, cumulative))
    baseline_5d = _baseline(current_volume, samples, 5)
    baseline_20d = _baseline(current_volume, samples, 20)
    warnings: list[str] = []
    if baseline_5d["sample_days"] < 5:
        warnings.append("Fewer than 5 resolved complete prior sessions are available; volume pace is provisional.")
    if baseline_20d["sample_days"] < 20:
        warnings.append("Fewer than 20 resolved complete prior sessions are available; the 20-day volume pace baseline is provisional.")
    if incomplete:
        warnings.append(f"Excluded {len(incomplete)} incomplete resolved intraday session(s) after Daily reconciliation.")
    if missing_daily:
        warnings.append(f"Excluded {len(missing_daily)} session(s) without resolved Daily volume.")
    if any(bar.lineage.provider == "twelve_data" for bar in current_bars):
        warnings.append("Twelve Data US volume is partial provider evidence and is not consolidated SIP volume.")
    return {
        "kind": "stock_same_time_volume_pace",
        "stock_id": symbol,
        "market": "US",
        "session_scope": "regular",
        "status": (
            "ready"
            if baseline_5d["sample_days"] >= 5
            and baseline_20d["sample_days"] >= 20
            else "partial"
        ),
        "as_of": latest.isoformat(),
        "trade_date": str(current_date),
        "comparison_minute": latest.strftime("%H:%M"),
        "calculation_basis": "Resolved current cumulative share volume versus resolved complete prior sessions at the same US market minute.",
        "current_cumulative_volume": current_volume,
        "same_time_baseline_5d": baseline_5d,
        "same_time_baseline_20d": baseline_20d,
        "excluded_incomplete_trade_dates": incomplete,
        "excluded_missing_daily_trade_dates": missing_daily,
        "warnings": warnings,
        "source_refs": [
            {"type": "dataset", "name": "us.intraday.bars"},
            {"type": "dataset", "name": "us.daily.ohlcv"},
        ],
    }


class USIntradayMarketPlatform:
    def __init__(
        self,
        db: Session,
        *,
        gateway: MarketDataGateway | None = None,
        acquisition: USIntradayAcquisitionExecutor | None = None,
        quote_transaction: USQuoteTransaction | None = None,
        bar_transaction: USIntradayBarTransaction | None = None,
        quote_descriptors: tuple[ProviderCapabilityDescriptorV2, ...] | None = None,
        bar_descriptors: tuple[ProviderCapabilityDescriptorV2, ...] | None = None,
        quote_cache_invalidator: Callable[[str], None] = invalidate_us_intraday_read_cache,
    ) -> None:
        self._db = db
        self._gateway = gateway or MarketDataGateway()
        self._acquisition = acquisition or USIntradayAcquisitionExecutor()
        self._quote_descriptors = quote_descriptors or US_QUOTE_PROVIDER_DESCRIPTORS
        self._bar_descriptors = bar_descriptors or US_INTRADAY_PROVIDER_DESCRIPTORS
        self._quote_reader = USQuoteRepository(db)
        self._bar_reader = USIntradayBarRepository(db)
        self._quote_transaction = quote_transaction or USQuoteTransaction(db)
        self._bar_transaction = bar_transaction or USIntradayBarTransaction(db)
        self._quote_cache_invalidator = quote_cache_invalidator

    @staticmethod
    def _validate_now(now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")

    def _quote_requirement(self, identity: USInstrumentIdentity, *, now: datetime, allow_acquisition: bool, require_live: bool, max_provider_calls: int, profile: USIntradayOperationProfile) -> DataRequirementV2:
        return DataRequirementV2(
            target=InstrumentTarget(instrument=identity.instrument),
            request=SnapshotCapabilityRequest(
                capability_id="quote.snapshot",
                required_fields=("last_trade_price",),
            ),
            purpose=profile.purpose if allow_acquisition else DataPurpose.VIEWER,
            realtime_policy=RealtimePolicy.REQUIRE_LIVE if require_live else RealtimePolicy.PREFER_LIVE if allow_acquisition else RealtimePolicy.CACHE_ONLY,
            session=_session(now),
            requested_at=now,
            freshness=FreshnessRequirement(
                max_age_seconds=(
                    profile.producer_refresh_due_seconds
                    if allow_acquisition
                    else profile.consumer_stale_after_seconds
                ),
                basis=FreshnessBasis.FETCHED_TIME,
                evidence_target=profile.evidence_target,
            ),
            quality=QualityRequirement(required_fields=("last_trade_price",), allow_partial=True, require_canonical_lineage=True),
            bounds=RequestBounds(
                max_provider_attempts=max_provider_calls if allow_acquisition else 0,
                max_external_calls=max_provider_calls if allow_acquisition else 0,
                max_subscriptions=0,
                max_candidates=8,
                max_rows=64,
            ),
        )

    def _bar_requirement(
        self,
        identity: USInstrumentIdentity,
        *,
        now: datetime,
        bars: int,
        history_days: int | None,
        allow_acquisition: bool,
        require_live: bool,
        max_provider_calls: int,
        profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        completed_only: bool = False,
    ) -> DataRequirementV2:
        if bars < 1 or bars > 5000:
            raise ValueError("bars must be between 1 and 5000")
        if (start_at is None) is not (end_at is None):
            raise ValueError("start_at and end_at must be provided together")
        if start_at is None or end_at is None:
            if history_days is None or history_days < 1:
                raise ValueError("history_days must be positive")
            start_at = now - timedelta(days=history_days)
            end_at = now + timedelta(minutes=1)
        elif (
            start_at.tzinfo is None
            or start_at.utcoffset() is None
            or end_at.tzinfo is None
            or end_at.utcoffset() is None
            or end_at <= start_at
        ):
            raise ValueError("explicit intraday range must be timezone-aware and ordered")
        return DataRequirementV2(
            target=InstrumentTarget(instrument=identity.instrument),
            request=BarCapabilityRequest(
                capability_id="intraday.bars",
                interval="1m",
                series_resolution=(
                    BarSeriesResolutionMode.SINGLE_CANDIDATE if completed_only
                    else BarSeriesResolutionMode.LATEST_STALE_CANDIDATE
                ),
                start_at=start_at.astimezone(timezone.utc),
                end_at=end_at.astimezone(timezone.utc),
                max_bars=bars,
                completed_only=completed_only,
                acquisition_window="dated" if completed_only else "relative",
                coverage=(BarCoverageRequirement(minimum_bar_count=int((end_at - start_at).total_seconds() // 60),
                                                 allow_verified_absent_slots=True) if completed_only else None),
                price_basis="raw",
            ),
            purpose=profile.purpose if allow_acquisition else DataPurpose.VIEWER,
            realtime_policy=RealtimePolicy.REQUIRE_LIVE if require_live else RealtimePolicy.PREFER_LIVE if allow_acquisition else RealtimePolicy.CACHE_ONLY,
            session=_session(now),
            requested_at=now,
            freshness=FreshnessRequirement(
                max_age_seconds=(
                    profile.producer_refresh_due_seconds
                    if allow_acquisition
                    else profile.consumer_stale_after_seconds
                ),
                basis=FreshnessBasis.COMPLETED_SESSION_DATE if completed_only and not allow_acquisition else FreshnessBasis.EVENT_TIME,
                evidence_target=EvidenceTarget.LATEST_AVAILABLE if completed_only else profile.evidence_target,
                completed_bar=(_completed_minute_freshness(now)
                               if allow_acquisition and not completed_only
                               and profile.completed_minute_freshness
                               and profile.evidence_target is EvidenceTarget.CURRENT else None),
            ),
            quality=QualityRequirement(required_fields=("open_price", "high_price", "low_price", "close_price"), allow_partial=True, require_canonical_lineage=True),
            bounds=RequestBounds(
                max_provider_attempts=max_provider_calls if allow_acquisition else 0,
                max_external_calls=max_provider_calls if allow_acquisition else 0,
                max_subscriptions=0,
                max_candidates=8,
                max_rows=min(5000, max(bars * len(self._bar_descriptors), 64)),
            ),
        )

    def _platform_result(
        self,
        *,
        identity: USInstrumentIdentity,
        result: MarketDataResultV1,
        projection: dict,
        profile: USIntradayOperationProfile,
    ) -> USIntradayPlatformResult:
        satisfied, reasons = _postcondition(result, profile=profile)
        capability_id = result.requirement.request.capability_id
        descriptors = (
            self._quote_descriptors
            if capability_id == "quote.snapshot"
            else self._bar_descriptors
        )
        interval = getattr(result.requirement.request, "interval", None)
        eligible_providers = tuple(
            dict.fromkeys(
                descriptor.provider_key
                for descriptor in descriptors
                if identity.instrument.instrument_type in descriptor.instrument_types
                and (not interval or not descriptor.intervals or interval in descriptor.intervals)
            )
        )
        single_source = len(eligible_providers) == 1
        limitations = list(projection.get("limitations") or [])
        if single_source and "US_SINGLE_ELIGIBLE_PROVIDER" not in limitations:
            limitations.append("US_SINGLE_ELIGIBLE_PROVIDER")
        projection.update(
            {
                "eligible_providers": list(eligible_providers),
                "eligible_provider_count": len(eligible_providers),
                "single_source": single_source,
                "limitations": limitations,
            }
        )
        return USIntradayPlatformResult(
            identity=identity,
            result=result,
            projection=projection,
            profile_id=profile.profile_id,
            postcondition_satisfied=satisfied,
            postcondition_reasons=reasons,
        )

    def read_quote(self, *, symbol: str, now: datetime | None = None, profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE) -> USIntradayPlatformResult:
        requested_at = now or datetime.now(timezone.utc)
        self._validate_now(requested_at)
        identity = resolve_us_instrument_identity(self._db, symbol)
        requirement = self._quote_requirement(identity, now=requested_at, allow_acquisition=False, require_live=False, max_provider_calls=0, profile=profile)
        return self._resolve_cached_quote(identity, requirement, self._quote_reader, profile)

    def _resolve_cached_quote(self, identity, requirement, reader, profile):
        result = self._gateway.resolve_quote(requirement, reader=reader)
        return self._platform_result(identity=identity, result=result, projection=project_resolved_us_quote(result.resolved), profile=profile)

    @exchange_calendar_read_scope()
    def read_quotes(self, *, symbols: tuple[str, ...], now: datetime,
                    profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE
                    ) -> dict[str, USIntradayPlatformResult]:
        """Resolve normalized watchlist symbols with no provider calls or cross-request cache."""
        self._validate_now(now)
        results = {}
        # Match the public watchlist request size while continuing longer internal requests.
        page_size = 100
        for offset in range(0, len(symbols), page_size):
            identities = resolve_us_instrument_identities(self._db, symbols[offset:offset + page_size])
            requirements = {
                key: self._quote_requirement(identity, now=now, allow_acquisition=False,
                                             require_live=False, max_provider_calls=0, profile=profile)
                for key, identity in identities.items()
            }
            reader = USQuoteRepository(self._db)
            reader.preload_quotes(requirements)
            for symbol, requirement in requirements.items():
                results[symbol] = self._resolve_cached_quote(identities[symbol], requirement, reader, profile)
        return results

    @exchange_calendar_read_scope()
    def refresh_quote(self, *, symbol: str, now: datetime | None = None, require_live: bool = False, max_provider_calls: int | None = None, profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE) -> USIntradayPlatformResult:
        if max_provider_calls is not None and max_provider_calls < 1:
            raise ValueError("max_provider_calls must be positive")
        max_provider_calls = min(max_provider_calls or len(self._quote_descriptors), len(self._quote_descriptors))
        requested_at = now or datetime.now(timezone.utc)
        self._validate_now(requested_at)
        identity = resolve_us_instrument_identity(self._db, symbol)
        requirement = self._quote_requirement(identity, now=requested_at, allow_acquisition=True, require_live=require_live, max_provider_calls=max_provider_calls, profile=profile)
        result = self._gateway.resolve_quote(
            requirement,
            reader=self._quote_reader,
            descriptors=self._quote_descriptors,
            acquisition_port=self._acquisition,
            transaction_port=self._quote_transaction,
            route_resolution_gate=True,
        )
        if result.persistence.committed and result.persistence.observations_written > 0:
            self._quote_cache_invalidator(identity.instrument.symbol)
        return self._platform_result(identity=identity, result=result, projection=project_resolved_us_quote(result.resolved), profile=profile)

    def read_intraday_bars(self, *, symbol: str, bars: int = 500, now: datetime | None = None, profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE) -> USIntradayPlatformResult:
        requested_at = now or datetime.now(timezone.utc)
        self._validate_now(requested_at)
        identity = resolve_us_instrument_identity(self._db, symbol)
        requirement = self._bar_requirement(
            identity,
            now=requested_at,
            bars=bars,
            history_days=US_INTRADAY_CACHE_HISTORY_DAYS,
            allow_acquisition=False,
            require_live=False,
            max_provider_calls=0,
            profile=profile,
        )
        result = self._gateway.resolve_bars(requirement, reader=self._bar_reader)
        return self._platform_result(identity=identity, result=result, projection=project_resolved_us_bars(result.resolved, max_bars=bars), profile=profile)

    def latest_intraday_trade_date(
        self,
        *,
        symbol: str,
        interval: str = "1m",
    ) -> date | None:
        identity = resolve_us_instrument_identity(self._db, symbol)
        latest = self._bar_reader.latest_bar_time(
            instrument=identity.instrument,
            interval=interval,
        )
        return latest.astimezone(US_EASTERN).date() if latest is not None else None

    @exchange_calendar_read_scope()
    def read_intraday_bars_for_trade_date(
        self,
        *,
        symbol: str,
        trade_date: date,
        bars: int = 1000,
        now: datetime | None = None,
        profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE,
        completed_regular: bool = False,
        completed_scope: str | None = None,
    ) -> USIntradayPlatformResult:
        """Read one cache-only US trade date with extended-hours headroom."""

        requested_at = now or datetime.now(timezone.utc)
        self._validate_now(requested_at)
        identity = resolve_us_instrument_identity(self._db, symbol)
        local_start = datetime.combine(trade_date, time.min, tzinfo=US_EASTERN)
        local_end = datetime.combine(
            trade_date + timedelta(days=1),
            time.min,
            tzinfo=US_EASTERN,
        )
        if completed_regular:
            completed_scope = "regular"
        if completed_scope is not None:
            local_start, local_end = completed_intraday_window(
                trade_date, now=requested_at, session_scope=completed_scope,
            )
            bars = max(bars, int((local_end - local_start).total_seconds() // 60))
        requirement = self._bar_requirement(
            identity,
            now=requested_at,
            bars=bars,
            history_days=None,
            allow_acquisition=False,
            require_live=False,
            max_provider_calls=0,
            profile=profile,
            start_at=local_start.astimezone(timezone.utc),
            end_at=local_end.astimezone(timezone.utc),
            completed_only=completed_scope is not None,
        )
        # Repository ranges are inclusive; the session end is exclusive.
        requirement = requirement.model_copy(update={"request": requirement.request.model_copy(
            update={"end_at": requirement.request.end_at - timedelta(microseconds=1)},
        )})
        if completed_scope is not None:
            requirement = requirement.model_copy(update={"request": requirement.request.model_copy(
                update={"coverage": requirement.request.coverage.model_copy(
                    update={"allow_partial_fallback": True},
                )},
            )})
        result = self._gateway.resolve_bars(requirement, reader=self._bar_reader)
        if completed_scope is not None and not result.resolved.bars:
            # No finalized source is eligible. Keep provisional factual evidence
            # visible without promoting it to completed-session quality.
            requirement = requirement.model_copy(update={
                "request": requirement.request.model_copy(update={"completed_only": False, "coverage": None}),
                "freshness": requirement.freshness.model_copy(update={"basis": FreshnessBasis.EVENT_TIME}),
            })
            result = self._gateway.resolve_bars(requirement, reader=self._bar_reader)
        projection = project_resolved_us_bars(result.resolved, max_bars=bars)
        if completed_scope is not None:
            resolved = result.resolved
            coverage = session_intraday_coverage([bar.start_at for bar in resolved.bars],
                trade_date=trade_date, session_scope=completed_scope, unfinalized_times=[
                    bar.start_at for bar in resolved.bars if bar.finalization not in {BarFinalization.FINAL, BarFinalization.CORRECTED}])
            if coverage["missing_slot_count"] and not any(
                    coverage[key] for key in ("off_grid_count", "duplicate_count", "non_monotonic_count")):
                receipt_id = self._bar_reader.completed_minute_receipt(
                    symbol=identity.instrument.symbol, bars=resolved.bars, start=local_start, end=local_end,
                    cutoff=requested_at)
                if receipt_id is not None:
                    for row in coverage["sessions"].values():
                        row.update(source_absent_slot_count=row["unverified_slot_count"], unverified_slot_count=0,
                                   coverage_status="partial" if row["unfinalized_count"] else "complete")
                    all_final = all(row["coverage_status"] == "complete" for row in coverage["sessions"].values())
                    coverage.update(coverage_status="complete" if all_final else "partial", source_absent_slot_count=coverage["missing_slot_count"],
                                    absent_slot_evidence="NO_QUALIFYING_SIP_AGGREGATE_REPORTED", raw_result_id=receipt_id)
            projection["coverage"] = coverage
        return self._platform_result(identity=identity, result=result, projection=projection, profile=profile)

    def read_observed_chart_series(self, read: USIntradayPlatformResult):
        """Resolve all cache-visible minute timestamps within the same dated viewer request."""
        previous = read.result
        requirement = previous.requirement
        if requirement.realtime_policy is not RealtimePolicy.CACHE_ONLY or requirement.request.completed_only:
            raise ValueError("US_OBSERVED_CHART_REQUIRES_CURRENT_CACHE")
        request = requirement.request.model_copy(update={
            "series_resolution": BarSeriesResolutionMode.COMPOSE_OBSERVED_BY_TIMESTAMP,
        })
        resolved = self._gateway.resolve_bars(requirement.model_copy(update={"request": request}),
                                              reader=self._bar_reader).resolved
        return resolved

    def read_volume_sessions(
        self,
        *,
        symbol: str,
        provider: str,
        source: str,
        current_trade_date,
        comparison_time,
        max_sessions: int = 20,
    ) -> tuple[USIntradayVolumeSession, ...]:
        identity = resolve_us_instrument_identity(self._db, symbol)
        return self._bar_reader.read_volume_sessions(
            instrument=identity.instrument,
            provider=provider,
            source=source,
            current_trade_date=current_trade_date,
            comparison_time=comparison_time,
            lookback_days=US_INTRADAY_CACHE_HISTORY_DAYS,
            max_sessions=max_sessions,
        )

    @exchange_calendar_read_scope()
    def refresh_released_minutes(self, *, symbols, start, stop, now, fetcher=None):
        """Materialize one released SIP range for the actual equity demand set."""
        from functools import partial
        from time import monotonic
        from app.db.models import USStockMaster
        from app.us_market.daily_market_state import us_stock_identity
        from app.us_market.history_acquisition import daily_symbol_batches, history_pages
        from app.us_market.history_platform import _plan, read_cached_history_page
        from app.us_market.market_data.descriptors import ALPACA_BATCH_MINUTE_DESCRIPTOR

        day = start.astimezone(US_EASTERN).date()
        listed = {stock.symbol: stock for stock in self._db.query(
            USStockMaster.symbol, USStockMaster.exchange, USStockMaster.is_etf, USStockMaster.is_active
        ).filter(USStockMaster.symbol.in_(symbols))}
        active = {s: stock for s, stock in listed.items() if stock.is_active and stock.exchange}
        excluded = {s: ("US_LISTING_NOT_IN_MASTER" if s not in listed else
                        "US_LISTING_INACTIVE" if not listed[s].is_active else "US_LISTING_VENUE_UNKNOWN")
                    for s in sorted(set(symbols).difference(active))}
        ordered = [s for s in dict.fromkeys(symbols) if s in active]
        instruments = {s: us_stock_identity(active[s], s) for s in ordered}
        requirements = {s: self._bar_requirement(identity, now=now, bars=int((stop-start).total_seconds() // 60),
            history_days=None, allow_acquisition=True, require_live=False, max_provider_calls=1,
            start_at=start, end_at=stop) for s, identity in instruments.items()}
        cached = partial(read_cached_history_page, self._db, knowledge_day=start)
        returned = set()
        raw_ids = []
        calls = bars = writes = provider_ms = 0
        writer_seconds = 0.
        parse_seconds = 0.
        cached_pages = 0
        timings = {"sqlite_writer_admission_seconds": 0., "sqlite_commit_seconds": 0.}
        began = monotonic()
        for group in daily_symbol_batches(ordered, day=day, max_symbols=ALPACA_BATCH_MINUTE_DESCRIPTOR.max_symbols_per_call,
                                         minute_window=(start, stop - timedelta(microseconds=1))):
            requirement, plan = _plan(ALPACA_BATCH_MINUTE_DESCRIPTOR, symbols=group, start=day, end=day, now=now,
                                      scope="scheduler_equity_demand")
            for page in history_pages(requirement, plan, instruments={s: instruments[s].instrument for s in group},
                                      minute_window=(start, stop), read_cached_page=cached, fetcher=fetcher):
                acquisition = page.acquisition
                calls += acquisition.summary.external_calls
                cached_pages += int(acquisition.summary.external_calls == 0)
                provider_ms += acquisition.summary.elapsed_ms or 0
                parse_seconds += page.parse_seconds
                write_start = monotonic()
                persisted = self._bar_transaction.persist_minute_page({s: requirements[s] for s in group}, acquisition,
                                                                      timings=timings)
                writer_seconds += monotonic() - write_start
                raw_ids.extend(persisted.raw_result_ids)
                writes += persisted.observations_written
                returned.update(b.instrument.symbol for b in acquisition.observations)
                bars += len(acquisition.observations)
        return {"start": start.isoformat(), "end_exclusive": stop.isoformat(), "eligible": len(ordered),
                "excluded": list(excluded), "excluded_reasons": excluded, "returned": len(returned), "bars": bars,
                "observations_written": writes, "external_calls": calls, "raw_result_ids": raw_ids,
                "provider_ms": provider_ms, "parse_seconds": round(parse_seconds, 3), "cached_pages": cached_pages,
                **{key: round(value, 3) for key, value in timings.items()}, "write_seconds": round(writer_seconds, 3),
                "duration_seconds": round(monotonic() - began, 3)}

    @exchange_calendar_read_scope()
    def refresh_intraday_bars(self, *, symbol: str, bars: int = 500, now: datetime | None = None, require_live: bool = False, max_provider_calls: int | None = None, profile: USIntradayOperationProfile = US_RECURRING_INTRADAY_PROFILE, trade_date: date | str | None = None, session_scope: str = "regular", excluded_providers: tuple[str, ...] = (), before_acquire: Callable[[ProviderResourceRouteV2], None] | None = None) -> USIntradayPlatformResult:
        if max_provider_calls is not None and max_provider_calls < 1:
            raise ValueError("max_provider_calls must be positive")
        max_provider_calls = min(max_provider_calls or len(self._bar_descriptors), len(self._bar_descriptors))
        requested_at = now or datetime.now(timezone.utc)
        self._validate_now(requested_at)
        historical_range = {}
        if trade_date is not None:
            requested_scope = requested_us_intraday_scope(trade_date, now=requested_at, session_scope=session_scope)
            if requested_scope.scope is USIntradayRequestedScope.INELIGIBLE:
                raise ValueError(requested_scope.reason_code)
        is_historical = trade_date is not None and requested_scope.scope is USIntradayRequestedScope.COMPLETED_HISTORY
        if is_historical:
            if require_live:
                raise ValueError("historical intraday cannot satisfy require_live")
            start, end = completed_intraday_window(trade_date, now=requested_at, session_scope=session_scope)
            historical_range = {"start_at": start, "end_at": end, "completed_only": True}
            bars = max(bars, int((end - start).total_seconds() // 60))
        identity = resolve_us_instrument_identity(self._db, symbol)
        requirement = self._bar_requirement(
            identity,
            now=requested_at,
            bars=bars,
            history_days=US_INTRADAY_CACHE_HISTORY_DAYS,
            allow_acquisition=True,
            require_live=require_live,
            max_provider_calls=max_provider_calls,
            profile=profile,
            **historical_range,
        )
        acquisition_requirement = self._bar_requirement(
            identity,
            now=requested_at,
            bars=bars,
            history_days=profile.acquisition_history_days,
            allow_acquisition=True,
            require_live=require_live,
            max_provider_calls=max_provider_calls,
            profile=profile,
            **historical_range,
        )
        descriptors = self._bar_descriptors
        if is_historical and session_scope in {"extended", "all"}:
            # SIP supplies a complete aggregate-response receipt for sparse sessions.
            descriptors = tuple(item.model_copy(update={"priority": 1}) if item.provider_key == "alpaca"
                                else item for item in descriptors)
        result = self._gateway.resolve_bars(
            requirement,
            reader=self._bar_reader,
            descriptors=descriptors,
            acquisition_port=self._acquisition,
            transaction_port=self._bar_transaction,
            acquisition_requirement=acquisition_requirement,
            route_resolution_gate=True,
            excluded_providers=excluded_providers,
            before_acquire=before_acquire,
        )
        projection = project_resolved_us_bars(result.resolved, max_bars=bars)
        if is_historical:
            # Full-session acquisition can fail its coverage requirement while
            # committed partial evidence remains useful and must stay visible.
            # Gateway records its own persisted receipt cutoff even when strict
            # full-session selection rejects useful partial observations.
            completed_at = result.resolution_at or requested_at
            reread = self.read_intraday_bars_for_trade_date(symbol=symbol, trade_date=start.date(), bars=1000, now=completed_at, completed_scope=session_scope)
            selected_bars = tuple(bar for bar in reread.result.resolved.bars if start <= bar.start_at < end
                                  and (session_scope != "extended" or us_session_for_timestamp(bar.start_at) != MarketSession.CONTINUOUS))
            projection = project_resolved_us_bars(reread.result.resolved.model_copy(update={"bars": selected_bars}), max_bars=bars)
            coverage = reread.projection["coverage"]
            projection.update(
                requested_trade_date=start.date().isoformat(), session_scope=session_scope,
                coverage=coverage, is_partial=coverage["coverage_status"] != "complete",
                decision_usable=False, is_live=False, is_realtime=False,
            )
        platform_result = self._platform_result(identity=identity, result=result, projection=projection, profile=profile)
        if is_historical:
            complete = (
                coverage["coverage_status"] == "complete"
                and (reread.result.resolved.health.facts_usable or (not selected_bars and coverage.get("raw_result_id")))
                and all(
                    bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
                    for bar in selected_bars
                )
            )
            projection["is_partial"] = not complete
            return replace(
                platform_result,
                postcondition_satisfied=complete,
                postcondition_reasons=() if complete else ("HISTORICAL_SESSION_COVERAGE_INCOMPLETE",),
            )
        if trade_date is not None:
            projection.update(requested_trade_date=requested_scope.trade_date.isoformat(), session_scope=session_scope)
        return platform_result


__all__ = [
    "USIntradayMarketPlatform",
    "USIntradayPlatformResult",
    "US_INTRADAY_ACQUISITION_HISTORY_DAYS",
    "US_INTRADAY_CACHE_HISTORY_DAYS",
    "build_us_resolved_volume_pace",
]
