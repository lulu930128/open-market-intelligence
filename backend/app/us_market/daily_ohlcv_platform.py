"""Stable Gateway-first US daily OHLCV read and explicit refresh service."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market_data.contracts import ResolvedEvidenceStatus
from app.market_data.gateway import MarketDataGateway
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    BarCoverageRequirement,
    DataRequirementV2,
    FreshnessRequirement,
    InstrumentTarget,
    MarketDataResultV1,
    RequestBounds,
)
from app.market_data.policies import DataPurpose, RealtimePolicy
from app.market_data.provider_catalog import ProviderCapabilityDescriptorV2
from app.market_data.rollout import CapabilityRolloutState
from app.us_market.daily_market_state import (
    USCompletedDailyState,
    USInstrumentIdentity,
    expected_us_completed_daily_state,
    resolve_us_instrument_identity,
    resolve_us_instrument_identities,
    requested_us_completed_daily_state,
)
from app.us_market.daily_ohlcv_acquisition import USDailyOhlcvAcquisitionExecutor
from app.us_market.daily_rollout import require_us_daily_acquisition_enabled
from app.us_market.daily_price_candidates import USCompletedDailyCandidateReader
from app.us_market.daily_price_repository import USDailyBarRepository
from app.us_market.daily_price_transaction import USDailyPriceTransaction
from app.us_market.market_data.descriptors import (
    US_DAILY_PROVIDER_DESCRIPTORS,
    us_daily_history_descriptors,
)
from app.us_market.market_data_projection import project_resolved_us_daily_bars
from app.us_market.ohlc_continuity import build_us_daily_continuity
from app.us_market.trading_calendar import (
    previous_us_trading_day,
    us_daily_price_finalization_time,
    us_session_close_time,
)


US_EASTERN = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class USDailyPlatformResult:
    identity: USInstrumentIdentity
    expected_state: USCompletedDailyState
    result: MarketDataResultV1
    projection: dict
    postcondition_satisfied: bool
    temporal_postcondition_satisfied: bool
    coverage_postcondition_satisfied: bool


class USDailyOhlcvPlatform:
    def __init__(
        self,
        db: Session,
        *,
        gateway: MarketDataGateway | None = None,
        acquisition: USDailyOhlcvAcquisitionExecutor | None = None,
        transaction: USDailyPriceTransaction | None = None,
        rollout_state: CapabilityRolloutState | None = None,
        descriptors: tuple[ProviderCapabilityDescriptorV2, ...] | None = None,
    ) -> None:
        self._db = db
        self._gateway = gateway or MarketDataGateway()
        self._descriptors = descriptors or US_DAILY_PROVIDER_DESCRIPTORS
        self._reader = USCompletedDailyCandidateReader(USDailyBarRepository(db))
        self._acquisition = acquisition or USDailyOhlcvAcquisitionExecutor()
        self._transaction = transaction or USDailyPriceTransaction(db)
        self._rollout_state = rollout_state

    def _requirement(
        self,
        *,
        identity: USInstrumentIdentity,
        expected_date: date,
        bars: int,
        requested_at: datetime,
        allow_acquisition: bool,
        max_provider_calls: int,
        require_history_coverage: bool,
    ) -> DataRequirementV2:
        if bars < 1 or bars > 5000:
            raise ValueError("bars must be between 1 and 5000")
        start_date = expected_date - timedelta(days=max(14, bars * 3))
        return DataRequirementV2(
            target=InstrumentTarget(instrument=identity.instrument),
            request=BarCapabilityRequest(
                capability_id="daily.ohlcv",
                interval="1d",
                start_at=datetime.combine(
                    start_date,
                    time(9, 30),
                    tzinfo=US_EASTERN,
                ),
                end_at=datetime.combine(
                    expected_date,
                    us_session_close_time(expected_date),
                    tzinfo=US_EASTERN,
                ),
                max_bars=bars,
                completed_only=True,
                price_basis="raw",
                coverage=(
                    BarCoverageRequirement(minimum_bar_count=bars)
                    if require_history_coverage
                    else None
                ),
            ),
            purpose=DataPurpose.RESEARCH,
            realtime_policy=(
                RealtimePolicy.PREFER_LIVE
                if allow_acquisition
                else RealtimePolicy.COMPLETED_SESSION
            ),
            session="closed",
            requested_at=requested_at,
            freshness=FreshnessRequirement(max_age_seconds=14 * 86400),
            bounds=RequestBounds(
                max_provider_attempts=max_provider_calls if allow_acquisition else 0,
                max_external_calls=max_provider_calls if allow_acquisition else 0,
                max_subscriptions=0,
                max_candidates=8,
                max_rows=min(5000, max(bars * 6, 30)),
            ),
        )

    @exchange_calendar_read_scope()
    def _run(
        self,
        *,
        symbol: str,
        bars: int,
        now: datetime,
        to_date: date | None,
        allow_acquisition: bool,
        max_provider_calls: int = 0,
        require_history_coverage: bool = False,
        identity: USInstrumentIdentity | None = None,
    ) -> USDailyPlatformResult:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        identity = identity or resolve_us_instrument_identity(self._db, symbol)
        current_state = expected_us_completed_daily_state(now=now)
        expected_date = (
            previous_us_trading_day(to_date, include_value=True)
            if to_date is not None
            else current_state.expected_trade_date
        )
        expected_state = current_state.model_copy(
            update={
                "expected_trade_date": expected_date,
                "release_at": us_daily_price_finalization_time(expected_date),
                "reason_code": (
                    "REQUESTED_COMPLETED_SESSION"
                    if to_date is not None
                    else current_state.reason_code
                ),
            }
        )
        requirement = self._requirement(
            identity=identity,
            expected_date=expected_date,
            bars=bars,
            requested_at=now,
            allow_acquisition=allow_acquisition,
            max_provider_calls=max_provider_calls,
            require_history_coverage=require_history_coverage,
        )
        active_descriptors = (
            us_daily_history_descriptors(self._descriptors)
            if allow_acquisition and require_history_coverage
            else self._descriptors
        )
        result = self._gateway.resolve_bars(
            requirement,
            reader=self._reader,
            descriptors=(active_descriptors if allow_acquisition else ()),
            acquisition_port=(self._acquisition if allow_acquisition else None),
            transaction_port=(self._transaction if allow_acquisition else None),
            route_resolution_gate=allow_acquisition,
        )
        projection = project_resolved_us_daily_bars(result.resolved, max_bars=bars)
        latest_date = (
            result.resolved.bars[-1].end_at.astimezone(US_EASTERN).date()
            if result.resolved.bars
            else None
        )
        temporal_postcondition = (
            latest_date == expected_date
            and result.resolved.health.status
            in {ResolvedEvidenceStatus.SELECTED, ResolvedEvidenceStatus.FALLBACK}
            and result.resolved.health.research_usable
        )
        continuity = build_us_daily_continuity(
            available_dates=(
                bar.end_at.astimezone(US_EASTERN).date()
                for bar in result.resolved.bars
            ),
            expected_data_date=expected_date,
            available_bar_count=len(result.resolved.bars),
            requested_bar_count=bars,
            history_fetch_scope="canonical_cache",
        )
        coverage_postcondition = continuity["coverage_status"] == "complete"
        boundary = None
        if (temporal_postcondition and not coverage_postcondition and continuity["continuity_status"] == "complete"
                and 0 < len(result.resolved.bars) < bars
                and all(bar.price_basis == "raw" and bar.finalization.value in ("final", "corrected")
                        for bar in result.resolved.bars)):
            boundary = USDailyBarRepository(self._db).history_boundary(
                instrument=identity.instrument, first=continuity["first_data_date"], basis=expected_date,
                bars=bars, available_at=now)
            if boundary and boundary["available_bars"] != len(result.resolved.bars):
                boundary = None
            if boundary:
                projection["history_boundary"] = boundary
        postcondition = temporal_postcondition and (
            coverage_postcondition if require_history_coverage else True
        )
        freshness_status = (
            "missing"
            if latest_date is None
            else "stale"
            if latest_date < expected_date
            else "future"
            if latest_date > expected_date
            else "current" if temporal_postcondition else "stale"
        )
        facts_usable = bool(result.resolved.health.facts_usable)
        decision_usable = bool(temporal_postcondition)
        projection.update(
            {
                "expected_trade_date": expected_date.isoformat(),
                "latest_trade_date": latest_date.isoformat() if latest_date else None,
                "freshness_status": freshness_status,
                **continuity,
                "request_coverage_status": continuity["coverage_status"],
                "temporal_postcondition_satisfied": temporal_postcondition,
                "coverage_postcondition_satisfied": coverage_postcondition,
                "is_current": temporal_postcondition,
                "refresh_recommended": not temporal_postcondition,
                "coverage_refresh_recommended": not coverage_postcondition and not boundary,
                "facts_usable": facts_usable,
                "decision_usable": decision_usable,
                "usability_status": (
                    "decision_usable"
                    if decision_usable
                    else "facts_only"
                    if facts_usable
                    else "unusable"
                ),
                "volume_applicability": identity.volume_applicability,
                "identity_source": identity.identity_source,
                "limitations": list(dict.fromkeys((
                    *projection.get("limitations", ()), *result.limitations,
                    "VENDOR_DAILY_NOT_OFFICIAL_CLOSE_PROOF",
                    *([boundary["reason"]] if boundary else []),
                ))),
            }
        )
        return USDailyPlatformResult(
            identity=identity,
            expected_state=expected_state,
            result=result,
            projection=projection,
            postcondition_satisfied=postcondition,
            temporal_postcondition_satisfied=temporal_postcondition,
            coverage_postcondition_satisfied=coverage_postcondition,
        )

    @staticmethod
    def _validate_read_date(to_date: date | None, now: datetime) -> None:
        if to_date is not None:
            requested = requested_us_completed_daily_state(trade_date=to_date, now=now)
            if not requested.eligible:
                # Never substitute an older cached bar for an unreleased exact session.
                raise ValueError(requested.reason_code)

    @exchange_calendar_read_scope()
    def read_many(self, *, symbols: tuple[str, ...], bars: int, now: datetime, to_date: date | None,
                  project: Callable[[USDailyPlatformResult], dict] | None = None) -> dict:
        """Read the same gateway requirement as a single chart for each normalized symbol."""
        if not symbols:
            return {}
        self._validate_read_date(to_date, now)
        expected = to_date or expected_us_completed_daily_state(now=now).expected_trade_date
        # Keep individual PG/SQLite joins at the scale of a single ranking read.
        # Longer chart windows reduce batch size, never truncate membership.
        result = {}
        page_size = 500
        for offset in range(0, len(symbols), page_size):
            group = symbols[offset:offset + page_size]
            identities = resolve_us_instrument_identities(self._db, group)
            requirement = self._requirement(identity=identities[group[0]], expected_date=expected,
                bars=bars, requested_at=now, allow_acquisition=False, max_provider_calls=0,
                require_history_coverage=False)
            max_rows = requirement.bounds.max_rows
            # One 500-member ranking page at the minimum per-instrument row bound.
            batch_size = max(1, page_size * 30 // max_rows)
            for start in range(0, len(group), batch_size):
                batch = group[start:start + batch_size]
                repository = USDailyBarRepository(self._db)
                repository.preload_daily_window(symbols=batch,
                    start_date=requirement.request.start_at.astimezone(US_EASTERN).date(),
                    end_date=expected, available_at=now, max_rows=max_rows)
                platform = USDailyOhlcvPlatform(self._db, gateway=self._gateway, descriptors=self._descriptors,
                                                rollout_state=self._rollout_state)
                platform._reader = USCompletedDailyCandidateReader(repository)
                for symbol in batch:
                    daily = platform._run(symbol=symbol, identity=identities[symbol],
                        bars=bars, now=now, to_date=to_date, allow_acquisition=False)
                    result[symbol] = daily.projection if project is None else project(daily)
        return result

    def read_market_pair(self, *, expected_date: date, now: datetime, members=None) -> dict:
        """Batch IO, unchanged candidate reader and Gateway selection per identity."""
        from app.db.models import USStockMaster
        from app.market_data.contracts import InstrumentKey, InstrumentType, Market
        from app.us_market.catalog_store import us_common_stock_universe_filters

        if members is None:
            members = self._db.query(USStockMaster.symbol, USStockMaster.exchange).filter(*us_common_stock_universe_filters()).all()
            identities = [(row.symbol, row.exchange) for row in members]
        else:
            identities = [(member.symbol, member.venue) for member in members]
        repository = USDailyBarRepository(self._db)
        repository.preload_market_pair(start_date=previous_us_trading_day(expected_date, include_value=False),
                                      end_date=expected_date, available_at=now,
                                      member_symbols=[symbol for symbol, _ in identities])
        platform = USDailyOhlcvPlatform(self._db)
        platform._reader = USCompletedDailyCandidateReader(repository)
        results = {}
        for symbol, venue in identities:
            if not venue or venue == "UNKNOWN":
                results[symbol] = None
                continue
            identity = USInstrumentIdentity(instrument=InstrumentKey(market=Market.US,
                symbol=symbol, venue=venue, instrument_type=InstrumentType.STOCK),
                identity_source="us_stock_master", volume_applicability="required")
            results[symbol] = platform._run(symbol=symbol, bars=2, now=now,
                to_date=expected_date, allow_acquisition=False, identity=identity)
        return results

    def read(
        self,
        *,
        symbol: str,
        bars: int = 90,
        now: datetime | None = None,
        to_date: date | None = None,
    ) -> USDailyPlatformResult:
        resolved_now = now or datetime.now(timezone.utc)
        self._validate_read_date(to_date, resolved_now)
        return self._run(
            symbol=symbol,
            bars=bars,
            now=resolved_now,
            to_date=to_date,
            allow_acquisition=False,
            max_provider_calls=0,
            require_history_coverage=False,
        )

    def refresh(
        self,
        *,
        symbol: str,
        bars: int = 90,
        now: datetime | None = None,
        to_date: date | None = None,
        max_provider_calls: int | None = None,
    ) -> USDailyPlatformResult:
        if max_provider_calls is not None and max_provider_calls < 1:
            raise ValueError("max_provider_calls must be positive")
        require_us_daily_acquisition_enabled(
            symbol,
            state=self._rollout_state,
        )
        return self._run(
            symbol=symbol,
            bars=bars,
            now=now or datetime.now(timezone.utc),
            to_date=to_date,
            allow_acquisition=True,
            max_provider_calls=min(max_provider_calls or len(self._descriptors), len(self._descriptors)),
            require_history_coverage=False,
        )

    def ensure_history_coverage(
        self,
        *,
        symbol: str,
        bars: int,
        now: datetime | None = None,
        to_date: date | None = None,
        max_provider_calls: int | None = None,
    ) -> USDailyPlatformResult:
        """Explicitly ensure one provider-coherent completed Daily history."""

        if max_provider_calls is not None and max_provider_calls < 1:
            raise ValueError("max_provider_calls must be positive")
        require_us_daily_acquisition_enabled(
            symbol,
            state=self._rollout_state,
        )
        return self._run(
            symbol=symbol,
            bars=bars,
            now=now or datetime.now(timezone.utc),
            to_date=to_date,
            allow_acquisition=True,
            max_provider_calls=min(max_provider_calls or len(self._descriptors), len(self._descriptors)),
            require_history_coverage=True,
        )


def refresh_us_daily_ohlcv(
    db: Session,
    *,
    symbol: str,
    outputsize: str = "compact",
    adjusted: bool = False,
    rollout_state: CapabilityRolloutState | None = None,
    to_date: date | None = None,
    bars: int | None = None,
    max_provider_calls: int | None = None,
) -> dict:
    """Run the canonical explicit refresh and retain the legacy command shape."""

    if outputsize not in {"compact", "full"}:
        raise ValueError("outputsize must be one of: compact, full")
    if adjusted:
        raise ValueError(
            "canonical US daily refresh currently supports price_basis=raw only"
        )
    if to_date is not None:
        requested = requested_us_completed_daily_state(
            trade_date=to_date, now=datetime.now(timezone.utc)
        )
        if not requested.eligible:
            raise ValueError(requested.reason_code)
    refreshed = USDailyOhlcvPlatform(db, rollout_state=rollout_state).refresh(
        symbol=symbol,
        bars=bars if bars is not None else 5000 if outputsize == "full" else 90,
        to_date=to_date,
        max_provider_calls=max_provider_calls,
    )
    persistence = refreshed.result.persistence
    acquisition = refreshed.result.acquisition
    observation_count = (
        persistence.observations_written + persistence.observations_unchanged
    )
    return {
        "status": (
            "success" if refreshed.postcondition_satisfied else "partial_success"
        ),
        "provider": refreshed.projection.get("selected_provider") or "unresolved",
        "symbol": refreshed.identity.instrument.symbol,
        "fetched_count": observation_count,
        "eligible_count": observation_count,
        "skipped_count": len(refreshed.result.candidate_rejections),
        "inserted_count": persistence.observations_inserted,
        "updated_count": persistence.observations_updated,
        "unchanged_count": persistence.observations_unchanged,
        "expected_trade_date": refreshed.expected_state.expected_trade_date,
        "latest_eligible_trade_date": refreshed.projection.get("latest_trade_date"),
        "selected_event_at": refreshed.projection.get("selected_event_at"),
        "selected_source": refreshed.projection.get("selected_source"),
        "fallback_used": bool(refreshed.projection.get("fallback_used")),
        "selection_reason": refreshed.projection.get("selection_reason"),
        "external_call_count": acquisition.external_calls,
        "providers_attempted": list(acquisition.providers_attempted),
        "resource_attempts": [
            {
                "provider": attempt.provider,
                "resource_id": attempt.resource_id,
            }
            for attempt in acquisition.resource_attempts
        ],
        "persistence_committed": persistence.committed,
        "postcondition_satisfied": refreshed.postcondition_satisfied,
        "raw_result_ids": list(persistence.raw_result_ids),
        "warnings": list(
            dict.fromkeys(
                (
                    *refreshed.result.limitations,
                    *refreshed.projection.get("limitations", []),
                    *persistence.limitations,
                )
            )
        ),
        "message": (
            "Canonical US daily refresh satisfied mandatory Gateway reread."
            if refreshed.postcondition_satisfied
            else "Canonical US daily refresh did not satisfy the expected-session postcondition."
        ),
    }


__all__ = [
    "USDailyOhlcvPlatform",
    "USDailyPlatformResult",
    "refresh_us_daily_ohlcv",
]
