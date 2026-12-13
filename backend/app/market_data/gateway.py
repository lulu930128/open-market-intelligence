"""Cache-first application gateway for canonical market-data evidence.

The gateway coordinates reads, pure resolution, bounded acquisition, and the
mandatory post-acquisition reread. It owns no provider catalog, SQL, market
semantics, or outward presentation formatting.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from sqlite3 import Error as SQLiteError
from traceback import walk_tb
from typing import Generic, Protocol, TypeVar, cast

from app.market_data.candidate_repository import CandidateRowRejection
from app.market_data.contracts import (
    AuctionObservation,
    BarObservation,
    DatasetHealth,
    DepthObservation,
    MarketBreadthObservation,
    MarketIndexObservation,
    ProviderResourceHealth,
    QuoteObservation,
    ResolvedEvidenceStatus,
    ResolvedBarSeries,
    ResolvedMarketIndex,
)
from app.market_data.integration_contracts import (
    AcquisitionStatus,
    AcquisitionSummary,
    BarCapabilityRequest,
    DataRequirementV2,
    DatasetCapabilityRequest,
    DatasetTarget,
    EvidenceTarget,
    InstrumentTarget,
    MarketDataResultV1,
    PersistenceSummary,
    RawFetchReceiptV1,
    RefreshRequirementV1,
    SnapshotCapabilityRequest,
)
from app.market_data.policies import allows_external_acquisition
from app.market_data.provider_catalog import (
    DataAcquisitionPlanV2,
    ProviderCapabilityDescriptorV2,
    ProviderResourceRouteV2,
    plan_data_acquisition_v2,
)
from app.market_data.resolution import (
    BarSeriesCandidate,
    ResolutionCandidate,
    resolve_bar_series,
    resolve_auction,
    resolve_depth,
    resolve_market_breadth,
    resolve_market_index,
    resolve_quote,
)


@dataclass(frozen=True, slots=True)
class BarCandidateBatch:
    candidates: tuple[BarSeriesCandidate, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class BarCandidateReader(Protocol):
    def read_bar_candidates(self, requirement: DataRequirementV2) -> BarCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class QuoteCandidateBatch:
    candidates: tuple[ResolutionCandidate[QuoteObservation], ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class QuoteCandidateReader(Protocol):
    def read_quote_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> QuoteCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class DepthCandidateBatch:
    candidates: tuple[ResolutionCandidate[DepthObservation], ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class DepthCandidateReader(Protocol):
    def read_depth_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> DepthCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class AuctionCandidateBatch:
    candidates: tuple[ResolutionCandidate[AuctionObservation], ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class AuctionCandidateReader(Protocol):
    def read_auction_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> AuctionCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class MarketBreadthCandidateBatch:
    candidates: tuple[ResolutionCandidate[MarketBreadthObservation], ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class MarketBreadthCandidateReader(Protocol):
    def read_market_breadth_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> MarketBreadthCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class MarketIndexCandidateBatch:
    candidates: tuple[ResolutionCandidate[MarketIndexObservation], ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()
    dataset_health: DatasetHealth | None = None
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


class MarketIndexCandidateReader(Protocol):
    def read_market_index_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> MarketIndexCandidateBatch: ...


@dataclass(frozen=True, slots=True)
class BarAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[BarObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


@dataclass(frozen=True, slots=True)
class QuoteAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[QuoteObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


@dataclass(frozen=True, slots=True)
class DepthAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[DepthObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


@dataclass(frozen=True, slots=True)
class AuctionAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[AuctionObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


@dataclass(frozen=True, slots=True)
class MarketIndexAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[MarketIndexObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


@dataclass(frozen=True, slots=True)
class MarketBreadthAcquisitionResult:
    summary: AcquisitionSummary
    observations: tuple[MarketBreadthObservation, ...] = ()
    receipts: tuple[RawFetchReceiptV1, ...] = ()
    provider_health: tuple[ProviderResourceHealth, ...] = ()


class _AcquisitionResultLike(Protocol):
    @property
    def summary(self) -> AcquisitionSummary: ...

    @property
    def observations(self) -> tuple[object, ...]: ...

    @property
    def receipts(self) -> tuple[RawFetchReceiptV1, ...]: ...

    @property
    def provider_health(self) -> tuple[ProviderResourceHealth, ...]: ...


AcquisitionResultT = TypeVar("AcquisitionResultT", bound=_AcquisitionResultLike)
CandidateBatchT = TypeVar("CandidateBatchT")
ResolvedResultT = TypeVar("ResolvedResultT")


@dataclass(frozen=True, slots=True)
class _RouteGateOutcome(Generic[CandidateBatchT, ResolvedResultT]):
    acquisition: AcquisitionSummary
    persistence: PersistenceSummary
    final_batch: CandidateBatchT
    resolved: ResolvedResultT
    acquisition_health: tuple[ProviderResourceHealth, ...]


class BarAcquisitionPort(Protocol):
    def acquire_bar_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> BarAcquisitionResult: ...


class QuoteAcquisitionPort(Protocol):
    def acquire_quote_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> QuoteAcquisitionResult: ...


class DepthAcquisitionPort(Protocol):
    def acquire_depth_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> DepthAcquisitionResult: ...


class AuctionAcquisitionPort(Protocol):
    def acquire_auction_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> AuctionAcquisitionResult: ...


class MarketIndexAcquisitionPort(Protocol):
    def acquire_market_index_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> MarketIndexAcquisitionResult: ...


class MarketBreadthAcquisitionPort(Protocol):
    def acquire_market_breadth_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> MarketBreadthAcquisitionResult: ...


class BarTransactionPort(Protocol):
    def persist_bar_acquisition(
        self,
        requirement: DataRequirementV2 | RefreshRequirementV1,
        acquisition: BarAcquisitionResult,
    ) -> PersistenceSummary: ...


def _post_acquisition_reread_requirement(
    requirement: DataRequirementV2,
    receipts: Iterable[RawFetchReceiptV1],
) -> DataRequirementV2:
    """Advance only the reread cutoff to include evidence fetched by this request."""

    latest_receipt_at = max(
        (receipt.fetched_at for receipt in receipts),
        default=requirement.requested_at,
    )
    if latest_receipt_at <= requirement.requested_at:
        return requirement
    return requirement.model_copy(update={"requested_at": latest_receipt_at})


class QuoteTransactionPort(Protocol):
    def persist_quote_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: QuoteAcquisitionResult,
    ) -> PersistenceSummary: ...


class DepthTransactionPort(Protocol):
    def persist_depth_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: DepthAcquisitionResult,
    ) -> PersistenceSummary: ...


class AuctionTransactionPort(Protocol):
    def persist_auction_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: AuctionAcquisitionResult,
    ) -> PersistenceSummary: ...


class MarketIndexTransactionPort(Protocol):
    def persist_market_index_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: MarketIndexAcquisitionResult,
    ) -> PersistenceSummary: ...


class MarketBreadthTransactionPort(Protocol):
    def persist_market_breadth_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: MarketBreadthAcquisitionResult,
    ) -> PersistenceSummary: ...


class AcquisitionBudgetExceeded(RuntimeError):
    """Raised when a provider port reports work beyond the request budget."""


class PostAcquisitionError(RuntimeError):
    """Preserve known external-work accounting when later processing fails."""

    def __init__(
        self, message: str, *, acquisition: AcquisitionSummary,
        stage: str | None = None,
        acquired: _AcquisitionResultLike | None = None,
        persistence: PersistenceSummary | None = None,
        route: ProviderResourceRouteV2 | None = None,
        requirement: DataRequirementV2 | None = None,
    ) -> None:
        super().__init__(message)
        self.acquisition = acquisition
        # Optional for existing callers; never retain arbitrary diagnostic text.
        self.stage = stage if isinstance(stage, str) and stage in {
            "persistence", "validation", "reread_resolve",
        } else None
        self.context = {
            "provider": route.provider_key if route is not None else None,
            "resource_id": route.resource_id if route is not None else None,
            "symbol": (requirement.target.instrument.symbol
                if requirement is not None and isinstance(requirement.target, InstrumentTarget) else None),
            "requested_at": requirement.requested_at.isoformat() if requirement is not None else None,
            "receipt_count": len(acquired.receipts) if acquired is not None else None,
            "observation_count": len(acquired.observations) if acquired is not None else None,
            "receipt_fetched_at": [r.fetched_at.isoformat() for r in acquired.receipts[:4]] if acquired is not None else [],
            # A later rollback is not evidence that an earlier port commit was undone.
            "persistence_committed": persistence.committed if isinstance(persistence, PersistenceSummary) else None,
            "raw_result_ids": list(persistence.raw_result_ids[:4]) if isinstance(persistence, PersistenceSummary) else [],
        }

    def diagnostics(self) -> dict:
        """Bounded locations and SQLite diagnostics; never format a SQL wrapper."""
        causes = []
        seen = set()
        cause = self.__cause__
        while cause is not None and id(cause) not in seen and len(causes) < 3:
            seen.add(id(cause))
            frames = deque(maxlen=3)
            app_frames = deque(maxlen=3)
            for frame, line in walk_tb(cause.__traceback__):
                location = {
                    "file": frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1][:128],
                    "function": frame.f_code.co_name[:96], "line": line,
                }
                frames.append(location)
                if str(frame.f_globals.get("__name__", "")).startswith("app."):
                    app_frames.append(location)
            detail = {
                "type": type(cause).__name__[:96], "module": type(cause).__module__[:160],
                "frames": list(frames), "app_frames": list(app_frames),
            }
            # Inspect the actual orig object, not an unrelated chained cause.
            # SQLite is the only driver whose short native message is exposed;
            # SQLAlchemy text includes SQL/parameters and must never be logged.
            original = getattr(cause, "orig", None)
            dbapi = original if isinstance(original, SQLiteError) else cause
            if isinstance(dbapi, SQLiteError):
                message = dbapi.args[0] if dbapi.args and isinstance(dbapi.args[0], str) else None
                code = getattr(dbapi, "sqlite_errorcode", None)
                name = getattr(dbapi, "sqlite_errorname", None)
                detail["dbapi"] = {
                    "origin": "orig" if dbapi is original else "self",
                    "type": type(dbapi).__name__[:96], "module": type(dbapi).__module__[:160],
                    "sqlite_errorcode": code if isinstance(code, int) else None,
                    "sqlite_errorname": name[:80] if isinstance(name, str) else None,
                    "message": " ".join(message[:240].split()) if message is not None else None,
                }
            causes.append(detail)
            next_cause = cause.__cause__
            if next_cause is None and isinstance(original, SQLiteError):
                next_cause = original
            cause = next_cause
        return {**self.context, "stage": self.stage, "causes": causes}


def _not_attempted(reason: str) -> AcquisitionSummary:
    return AcquisitionSummary(
        attempted=False,
        status=AcquisitionStatus.NOT_ATTEMPTED,
        limitations=(reason,),
    )


def _plan_unavailable(plan: DataAcquisitionPlanV2) -> AcquisitionSummary:
    skip_reasons = tuple(item.reason_code for item in plan.skipped_resources)
    return AcquisitionSummary(
        attempted=False,
        status=AcquisitionStatus.NOT_ATTEMPTED,
        limitations=_unique((*plan.limitations, *skip_reasons)),
    )


def _not_persisted(reason: str) -> PersistenceSummary:
    return PersistenceSummary(attempted=False, limitations=(reason,))


def _is_satisfied(status: ResolvedEvidenceStatus) -> bool:
    return status in {
        ResolvedEvidenceStatus.SELECTED,
        ResolvedEvidenceStatus.FALLBACK,
    }


def _market_index_requirement_satisfied(
    requirement: DataRequirementV2,
    resolved: ResolvedMarketIndex,
) -> bool:
    """Allow explicitly bounded partial index facts to avoid redundant acquisition."""

    if _is_satisfied(resolved.health.status):
        return True
    return (
        resolved.health.status is ResolvedEvidenceStatus.PARTIAL
        and requirement.quality.allow_partial
        and resolved.market_index is not None
        and resolved.health.facts_usable
        and not resolved.health.missing_fields
    )


def _bar_requirement_satisfied(
    requirement: DataRequirementV2,
    *,
    status: ResolvedEvidenceStatus,
    bar_count: int,
) -> bool:
    if not _is_satisfied(status):
        return False
    request = requirement.request
    if not isinstance(request, BarCapabilityRequest) or request.coverage is None:
        return True
    return bar_count >= request.coverage.minimum_bar_count


def _unique(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in values if item))


def _merge_provider_health(
    *groups: tuple[ProviderResourceHealth, ...],
) -> tuple[ProviderResourceHealth, ...]:
    merged: dict[tuple[str, str, str, str | None], ProviderResourceHealth] = {}
    for group in groups:
        for item in group:
            merged[
                (
                    item.provider,
                    item.market.value,
                    item.capability,
                    item.resource_id,
                )
            ] = item
    return tuple(merged.values())


def _single_route_plan(
    plan: DataAcquisitionPlanV2,
    route: ProviderResourceRouteV2,
) -> DataAcquisitionPlanV2:
    """Project one planned route without changing its requirement or bounds."""

    return DataAcquisitionPlanV2(
        requirement=plan.requirement,
        routes=(route,),
        acquisition_required=True,
        unfillable=False,
        subscription_execution=plan.subscription_execution,
        limitations=plan.limitations,
    )


def _merge_acquisition_summaries(
    summaries: tuple[AcquisitionSummary, ...],
    *,
    requirement_satisfied: bool,
    observation_count: int,
    limitations: tuple[str, ...] = (),
) -> AcquisitionSummary:
    attempted = any(summary.attempted for summary in summaries)
    resource_attempts = tuple(
        attempt for summary in summaries for attempt in summary.resource_attempts
    )
    providers_attempted = (
        tuple(dict.fromkeys(attempt.provider for attempt in resource_attempts))
        if resource_attempts
        else tuple(
            dict.fromkeys(
                provider
                for summary in summaries
                for provider in summary.providers_attempted
            )
        )
    )
    attempted_statuses = tuple(
        summary.status for summary in summaries if summary.attempted
    )
    if not attempted:
        status = AcquisitionStatus.NOT_ATTEMPTED
    elif requirement_satisfied:
        status = (
            AcquisitionStatus.PARTIAL
            if any(item is not AcquisitionStatus.COMPLETED for item in attempted_statuses)
            else AcquisitionStatus.COMPLETED
        )
    elif observation_count or any(
        item in {AcquisitionStatus.COMPLETED, AcquisitionStatus.PARTIAL}
        for item in attempted_statuses
    ):
        status = AcquisitionStatus.PARTIAL
    else:
        status = AcquisitionStatus.FAILED
    elapsed_values = tuple(
        summary.elapsed_ms for summary in summaries if summary.elapsed_ms is not None
    )
    return AcquisitionSummary(
        attempted=attempted,
        status=status,
        providers_attempted=providers_attempted,
        resource_attempts=resource_attempts,
        external_calls=sum(summary.external_calls for summary in summaries),
        subscriptions_created=sum(
            summary.subscriptions_created for summary in summaries
        ),
        elapsed_ms=sum(elapsed_values) if elapsed_values else None,
        limitations=_unique(
            (
                *(item for summary in summaries for item in summary.limitations),
                *limitations,
            )
        ),
    )


def _merge_persistence_summaries(
    summaries: tuple[PersistenceSummary, ...],
    *,
    acquisition_attempted: bool,
) -> PersistenceSummary:
    if not summaries:
        return _not_persisted(
            "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
            if acquisition_attempted
            else "ACQUISITION_NOT_ATTEMPTED"
        )
    return PersistenceSummary(
        attempted=True,
        committed=all(summary.committed for summary in summaries),
        receipts_written=sum(summary.receipts_written for summary in summaries),
        observations_written=sum(
            summary.observations_written for summary in summaries
        ),
        observations_inserted=sum(
            summary.observations_inserted for summary in summaries
        ),
        observations_updated=sum(
            summary.observations_updated for summary in summaries
        ),
        observations_unchanged=sum(
            summary.observations_unchanged for summary in summaries
        ),
        raw_result_ids=tuple(
            dict.fromkeys(
                raw_id for summary in summaries for raw_id in summary.raw_result_ids
            )
        ),
        limitations=_unique(
            tuple(
                limitation
                for summary in summaries
                for limitation in summary.limitations
            )
        ),
    )


def _resolved_evidence_present(resolved: object) -> bool:
    for field_name in ("quote", "depth", "auction", "breadth", "market_index"):
        if hasattr(resolved, field_name):
            return getattr(resolved, field_name) is not None
    if hasattr(resolved, "bars"):
        return bool(getattr(resolved, "bars"))
    return False


def _resolved_requirement_satisfied(
    requirement: DataRequirementV2,
    resolved: object,
) -> bool:
    health = getattr(resolved, "health")
    evidence_present = _resolved_evidence_present(resolved)
    satisfied = (
        _is_satisfied(health.status)
        or (
            health.status is ResolvedEvidenceStatus.PARTIAL
            and requirement.quality.allow_partial
            and health.facts_usable
            and not health.missing_fields
            and evidence_present
        )
        or (
            requirement.freshness.evidence_target is EvidenceTarget.LATEST_AVAILABLE
            and health.status is ResolvedEvidenceStatus.STALE
            and health.facts_usable
            and not health.missing_fields
            and evidence_present
        )
    )
    if not satisfied:
        return False
    if isinstance(requirement.request, BarCapabilityRequest):
        coverage = requirement.request.coverage
        if coverage is not None:
            return len(getattr(resolved, "bars", ())) >= coverage.minimum_bar_count
    return True


def _mark_route_fallback(
    requirement: DataRequirementV2,
    resolved: ResolvedResultT,
) -> ResolvedResultT:
    health = getattr(resolved, "health")
    status = (
        ResolvedEvidenceStatus.FALLBACK
        if health.status is ResolvedEvidenceStatus.SELECTED
        else health.status
    )
    updated_health = health.model_copy(
        update={
            "status": status,
            "fallback_used": True,
            "selection_reason": (
                f"{requirement.realtime_policy.value.upper()}_"
                f"{status.value.upper()}_AFTER_ROUTE_FALLBACK"
            ),
            "limitations": _unique(
                (
                    *health.limitations,
                    "Higher-priority acquisition route did not satisfy the requirement.",
                )
            ),
        }
    )
    return cast(
        ResolvedResultT,
        resolved.model_copy(update={"health": updated_health}),
    )


class MarketDataGateway:
    def _read(
        self,
        requirement: DataRequirementV2,
        reader: BarCandidateReader,
    ) -> BarCandidateBatch:
        batch = reader.read_bar_candidates(requirement)
        if len(batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        return batch

    def _resolve(
        self,
        requirement: DataRequirementV2,
        batch: BarCandidateBatch,
    ):
        return resolve_bar_series(
            batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
        )

    @staticmethod
    def _validate_acquisition_budget(
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
        result: (
            BarAcquisitionResult
            | QuoteAcquisitionResult
            | DepthAcquisitionResult
            | AuctionAcquisitionResult
            | MarketIndexAcquisitionResult
            | MarketBreadthAcquisitionResult
        ),
    ) -> None:
        MarketDataGateway._validate_acquisition_totals(
            requirement,
            plan,
            summary=result.summary,
            observation_count=len(result.observations),
            receipt_count=len(result.receipts),
        )

    @staticmethod
    def _validate_acquisition_totals(
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
        *,
        summary: AcquisitionSummary,
        observation_count: int,
        receipt_count: int,
    ) -> None:
        if summary.external_calls > requirement.bounds.max_external_calls:
            raise AcquisitionBudgetExceeded("acquisition exceeded max_external_calls")
        if summary.subscriptions_created > requirement.bounds.max_subscriptions:
            raise AcquisitionBudgetExceeded("acquisition exceeded max_subscriptions")
        if len(summary.providers_attempted) > requirement.bounds.max_provider_attempts:
            raise AcquisitionBudgetExceeded("acquisition exceeded max_provider_attempts")
        if (
            summary.elapsed_ms is not None
            and summary.elapsed_ms > requirement.bounds.timeout_seconds * 1000
        ):
            raise AcquisitionBudgetExceeded("acquisition exceeded timeout_seconds")
        if observation_count > requirement.bounds.max_rows:
            raise AcquisitionBudgetExceeded("acquisition exceeded bounds.max_rows")
        receipt_budget = (
            requirement.bounds.max_external_calls
            + requirement.bounds.max_subscriptions
        )
        if receipt_count > receipt_budget:
            raise AcquisitionBudgetExceeded(
                "receipt count exceeded external-work bounds"
            )
        planned_resources = {
            (route.provider_key, route.resource_id) for route in plan.routes
        }
        attempted_resources = {
            (attempt.provider, attempt.resource_id)
            for attempt in summary.resource_attempts
        }
        if not attempted_resources <= planned_resources:
            raise AcquisitionBudgetExceeded(
                "acquisition attempted a provider resource outside the shared plan"
            )
        if (summary.external_calls or summary.subscriptions_created) and not attempted_resources:
            raise AcquisitionBudgetExceeded(
                "acquisition reported external work without resource attempts"
            )

    def _execute_route_resolution_gate(
        self,
        acquisition_requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
        *,
        resolution_requirement: DataRequirementV2 | None = None,
        initial_batch: CandidateBatchT,
        initial_resolved: ResolvedResultT,
        acquire_route: Callable[[DataAcquisitionPlanV2], AcquisitionResultT],
        persist_route: Callable[[AcquisitionResultT], PersistenceSummary],
        post_acquisition: Callable[
            [AcquisitionResultT],
            tuple[CandidateBatchT, ResolvedResultT],
        ],
        label: str,
        coverage_satisfied: Callable[[ResolvedResultT], bool] | None = None,
    ) -> _RouteGateOutcome[CandidateBatchT, ResolvedResultT]:
        """Run planned routes until persisted, reread evidence satisfies the request."""

        gate_requirement = resolution_requirement or acquisition_requirement
        summaries: list[AcquisitionSummary] = []
        persistence_summaries: list[PersistenceSummary] = []
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        final_batch = initial_batch
        resolved = initial_resolved
        cumulative_observations = 0
        cumulative_receipts = 0
        gate_limitations: list[str] = []
        satisfied = False

        for route_index, route in enumerate(plan.routes):
            route_plan = _single_route_plan(plan, route)
            acquired = acquire_route(route_plan)
            self._validate_acquisition_budget(
                acquisition_requirement,
                route_plan,
                acquired,
            )
            summaries.append(acquired.summary)
            cumulative_observations += len(acquired.observations)
            cumulative_receipts += len(acquired.receipts)
            acquisition_health = _merge_provider_health(
                acquisition_health,
                acquired.provider_health,
            )
            aggregate = _merge_acquisition_summaries(
                tuple(summaries),
                requirement_satisfied=False,
                observation_count=cumulative_observations,
                limitations=tuple(gate_limitations),
            )
            self._validate_acquisition_totals(
                acquisition_requirement,
                plan,
                summary=aggregate,
                observation_count=cumulative_observations,
                receipt_count=cumulative_receipts,
            )

            if acquired.summary.attempted and (
                acquired.receipts or acquired.observations
            ):
                stage = "persistence"
                persisted = None
                try:
                    persisted = persist_route(acquired)
                    stage = "validation"
                    self._validate_persistence_result(acquired, persisted)
                    persistence_summaries.append(persisted)
                    stage = "reread_resolve"
                    final_batch, resolved = post_acquisition(acquired)
                except Exception as exc:
                    raise PostAcquisitionError(
                        f"{label} route post-acquisition processing failed: {exc}",
                        acquisition=aggregate,
                        stage=stage,
                        acquired=acquired, persistence=persisted,
                        route=route, requirement=acquisition_requirement,
                    ) from exc

                if (coverage_satisfied(resolved) if coverage_satisfied else
                        _resolved_requirement_satisfied(gate_requirement, resolved)):
                    satisfied = True
                    if route_index > 0:
                        resolved = _mark_route_fallback(
                            gate_requirement,
                            resolved,
                        )
                    break
            gate_limitations.append(
                f"ROUTE_REQUIREMENT_UNSATISFIED:{route.provider_key}:"
                f"{route.resource_id}"
            )

        acquisition = _merge_acquisition_summaries(
            tuple(summaries),
            requirement_satisfied=satisfied,
            observation_count=cumulative_observations,
            limitations=tuple(gate_limitations),
        )
        self._validate_acquisition_totals(
            acquisition_requirement,
            plan,
            summary=acquisition,
            observation_count=cumulative_observations,
            receipt_count=cumulative_receipts,
        )
        persistence = _merge_persistence_summaries(
            tuple(persistence_summaries),
            acquisition_attempted=acquisition.attempted,
        )
        return _RouteGateOutcome(
            acquisition=acquisition,
            persistence=persistence,
            final_batch=final_batch,
            resolved=resolved,
            acquisition_health=acquisition_health,
        )

    @staticmethod
    def _validate_persistence_result(
        acquisition: (
            BarAcquisitionResult
            | QuoteAcquisitionResult
            | DepthAcquisitionResult
            | AuctionAcquisitionResult
            | MarketIndexAcquisitionResult
            | MarketBreadthAcquisitionResult
        ),
        persistence: PersistenceSummary,
    ) -> None:
        if not persistence.attempted:
            raise ValueError("transaction port must report an attempted persistence")
        if not persistence.committed:
            raise ValueError("transaction port returned without an atomic commit")
        if persistence.receipts_written > len(acquisition.receipts):
            raise ValueError("transaction port wrote more receipts than acquired")
        persisted_observations = (
            persistence.observations_written + persistence.observations_unchanged
        )
        if persisted_observations > len(acquisition.observations):
            raise ValueError("transaction port accounted for more observations than acquired")

    def resolve_bars(
        self,
        requirement: DataRequirementV2,
        *,
        reader: BarCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: BarAcquisitionPort | None = None,
        transaction_port: BarTransactionPort | None = None,
        acquisition_requirement: DataRequirementV2 | None = None,
        route_resolution_gate: bool = False,
        excluded_providers: tuple[str, ...] = (),
        before_acquire: Callable[[ProviderResourceRouteV2], None] | None = None,
        coverage_satisfied: Callable[[ResolvedBarSeries], bool] | None = None,
        refresh_requested: bool = False,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("bar resolution requires an instrument target")
        if not isinstance(requirement.request, BarCapabilityRequest):
            raise ValueError("bar resolution requires a bars capability request")
        acquire_requirement = acquisition_requirement or requirement
        if not isinstance(acquire_requirement.target, InstrumentTarget):
            raise ValueError("bar acquisition requires an instrument target")
        if not isinstance(acquire_requirement.request, BarCapabilityRequest):
            raise ValueError("bar acquisition requires a bars capability request")
        if acquire_requirement.target != requirement.target:
            raise ValueError("bar read and acquisition targets must match")
        if (
            acquire_requirement.request.capability_id
            != requirement.request.capability_id
            or acquire_requirement.request.interval != requirement.request.interval
            or acquire_requirement.request.price_basis != requirement.request.price_basis
        ):
            raise ValueError("bar read and acquisition capability semantics must match")
        if acquire_requirement.requested_at != requirement.requested_at:
            raise ValueError("bar read and acquisition requested_at must match")
        if acquire_requirement.realtime_policy is not requirement.realtime_policy:
            raise ValueError("bar read and acquisition realtime policy must match")
        if (
            acquire_requirement.request.start_at < requirement.request.start_at
            or acquire_requirement.request.end_at > requirement.request.end_at
        ):
            raise ValueError("bar acquisition range must stay within the cache read range")

        if before_acquire is not None and (
            not route_resolution_gate
            or acquire_requirement.bounds.max_external_calls != 1
            or acquire_requirement.bounds.max_provider_attempts != 1
            or acquire_requirement.bounds.max_subscriptions != 0
        ):
            raise ValueError("durable bar admission requires one fetch route")

        initial_batch = self._read(requirement, reader)
        resolved = self._resolve(requirement, initial_batch)
        resolution_at = requirement.requested_at
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")

        initial_satisfied = coverage_satisfied(resolved) if coverage_satisfied else _bar_requirement_satisfied(
            requirement,
            status=resolved.health.status,
            bar_count=len(resolved.bars),
        )
        # An explicit refresh requests new evidence even if local depth is
        # already sufficient. Policy, provider eligibility and budgets still apply.
        if initial_satisfied and not refresh_requested:
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or (
                requirement.bounds.max_external_calls == 0
                and requirement.bounds.max_subscriptions == 0
            )
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                acquire_requirement,
                descriptors,
                initial_batch.provider_health,
                excluded_providers=excluded_providers,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            elif route_resolution_gate:
                def acquire_planned_route(route_plan: DataAcquisitionPlanV2) -> BarAcquisitionResult:
                    if before_acquire is not None:
                        route = route_plan.routes[0]
                        if len(route_plan.routes) != 1 or route.max_external_calls != 1 or route.subscription_allowed:
                            raise ValueError("durable bar admission requires one fetch route")
                        # Owner must durably commit admission; denial raises before IO.
                        before_acquire(route)
                    return acquisition_port.acquire_bar_observations(acquire_requirement, route_plan)

                def post_acquisition(
                    acquired: BarAcquisitionResult,
                ) -> tuple[BarCandidateBatch, object]:
                    nonlocal resolution_at
                    reread_requirement = _post_acquisition_reread_requirement(
                        requirement,
                        acquired.receipts,
                    )
                    resolution_at = max(resolution_at, reread_requirement.requested_at)
                    reread_requirement = reread_requirement.model_copy(update={"requested_at": resolution_at})
                    batch = self._read(reread_requirement, reader)
                    return batch, self._resolve(reread_requirement, batch)

                gate = self._execute_route_resolution_gate(
                    acquire_requirement,
                    plan,
                    resolution_requirement=requirement,
                    initial_batch=initial_batch,
                    initial_resolved=resolved,
                    acquire_route=acquire_planned_route,
                    persist_route=lambda acquired: (
                        transaction_port.persist_bar_acquisition(
                            acquire_requirement,
                            acquired,
                        )
                    ),
                    post_acquisition=post_acquisition,
                    label="bar",
                    coverage_satisfied=coverage_satisfied,
                )
                acquisition = gate.acquisition
                persistence = gate.persistence
                final_batch = gate.final_batch
                resolved = gate.resolved
                acquisition_health = gate.acquisition_health
            else:
                acquired = acquisition_port.acquire_bar_observations(
                    acquire_requirement,
                    plan,
                )
                self._validate_acquisition_budget(
                    acquire_requirement,
                    plan,
                    acquired,
                )
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                stage = "persistence"
                persisted = None
                try:
                    if acquisition.attempted and (
                        acquired.receipts or acquired.observations
                    ):
                        persistence = transaction_port.persist_bar_acquisition(
                            acquire_requirement,
                            acquired,
                        )
                        persisted = persistence
                        stage = "validation"
                        self._validate_persistence_result(acquired, persistence)
                        stage = "reread_resolve"
                        reread_requirement = _post_acquisition_reread_requirement(
                            requirement,
                            acquired.receipts,
                        )
                        resolution_at = reread_requirement.requested_at
                        final_batch = self._read(reread_requirement, reader)
                        resolved = self._resolve(reread_requirement, final_batch)
                    elif acquisition.attempted:
                        persistence = _not_persisted(
                            "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                        )
                    else:
                        persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")
                except Exception as exc:
                    raise PostAcquisitionError(
                        f"bar post-acquisition processing failed: {exc}",
                        acquisition=acquired.summary,
                        stage=stage,
                        acquired=acquired, persistence=persisted,
                        route=plan.routes[0] if len(plan.routes) == 1 else None,
                        requirement=acquire_requirement,
                    ) from exc

        return MarketDataResultV1(
            requirement=requirement,
            result_kind="bar_series",
            resolution_at=resolution_at,
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (
                    *final_batch.limitations,
                    *resolved.composition.limitations,
                    *acquisition.data_limitations,
                )
            ),
        )

    def resolve_quote(
        self,
        requirement: DataRequirementV2,
        *,
        reader: QuoteCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: QuoteAcquisitionPort | None = None,
        transaction_port: QuoteTransactionPort | None = None,
        route_resolution_gate: bool = False,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("quote resolution requires an instrument target")
        if not isinstance(requirement.request, SnapshotCapabilityRequest):
            raise ValueError("quote resolution requires a snapshot capability request")

        initial_batch = reader.read_quote_candidates(requirement)
        if len(initial_batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        resolved = resolve_quote(
            initial_batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
        )
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")

        if _is_satisfied(resolved.health.status):
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or (
                requirement.bounds.max_external_calls == 0
                and requirement.bounds.max_subscriptions == 0
            )
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                requirement,
                descriptors,
                initial_batch.provider_health,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            elif route_resolution_gate:
                def post_acquisition(
                    _acquired: QuoteAcquisitionResult,
                ) -> tuple[QuoteCandidateBatch, object]:
                    reread_requirement = _post_acquisition_reread_requirement(
                        requirement, _acquired.receipts,
                    )
                    batch = reader.read_quote_candidates(reread_requirement)
                    if len(batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError(
                            "candidate reader exceeded bounds.max_candidates"
                        )
                    return batch, resolve_quote(
                        batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                    )

                gate = self._execute_route_resolution_gate(
                    requirement,
                    plan,
                    initial_batch=initial_batch,
                    initial_resolved=resolved,
                    acquire_route=lambda route_plan: (
                        acquisition_port.acquire_quote_observations(
                            requirement,
                            route_plan,
                        )
                    ),
                    persist_route=lambda acquired: (
                        transaction_port.persist_quote_acquisition(
                            requirement,
                            acquired,
                        )
                    ),
                    post_acquisition=post_acquisition,
                    label="quote",
                )
                acquisition = gate.acquisition
                persistence = gate.persistence
                final_batch = gate.final_batch
                resolved = gate.resolved
                acquisition_health = gate.acquisition_health
            else:
                acquired = acquisition_port.acquire_quote_observations(
                    requirement,
                    plan,
                )
                self._validate_acquisition_budget(requirement, plan, acquired)
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                stage = "persistence"
                persisted = None
                try:
                    if acquisition.attempted and (
                        acquired.receipts or acquired.observations
                    ):
                        persistence = transaction_port.persist_quote_acquisition(
                            requirement,
                            acquired,
                        )
                        persisted = persistence
                        stage = "validation"
                        self._validate_persistence_result(acquired, persistence)
                        stage = "reread_resolve"
                        reread_requirement = _post_acquisition_reread_requirement(
                            requirement, acquired.receipts,
                        )
                        final_batch = reader.read_quote_candidates(reread_requirement)
                        if (
                            len(final_batch.candidates)
                            > requirement.bounds.max_candidates
                        ):
                            raise ValueError(
                                "candidate reader exceeded bounds.max_candidates"
                            )
                        resolved = resolve_quote(
                            final_batch.candidates,
                            policy=requirement.realtime_policy,
                            now=reread_requirement.requested_at,
                            max_age=timedelta(
                                seconds=requirement.freshness.max_age_seconds
                            ),
                            requirement=reread_requirement,
                        )
                    elif acquisition.attempted:
                        persistence = _not_persisted(
                            "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                        )
                    else:
                        persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")
                except Exception as exc:
                    raise PostAcquisitionError(
                        f"quote post-acquisition processing failed: {exc}",
                        acquisition=acquired.summary,
                        stage=stage,
                        acquired=acquired, persistence=persisted,
                        route=plan.routes[0] if len(plan.routes) == 1 else None,
                        requirement=requirement,
                    ) from exc

        return MarketDataResultV1(
            requirement=requirement,
            result_kind="quote",
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (
                    *final_batch.limitations,
                    *acquisition.data_limitations,
                )
            ),
        )

    def resolve_depth(
        self,
        requirement: DataRequirementV2,
        *,
        reader: DepthCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: DepthAcquisitionPort | None = None,
        transaction_port: DepthTransactionPort | None = None,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("depth resolution requires an instrument target")
        if not isinstance(requirement.request, SnapshotCapabilityRequest):
            raise ValueError("depth resolution requires a snapshot capability request")

        initial_batch = reader.read_depth_candidates(requirement)
        if len(initial_batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        resolved = resolve_depth(
            initial_batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
        )
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")

        if _is_satisfied(resolved.health.status):
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or (
                requirement.bounds.max_external_calls == 0
                and requirement.bounds.max_subscriptions == 0
            )
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                requirement,
                descriptors,
                initial_batch.provider_health,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            else:
                acquired = acquisition_port.acquire_depth_observations(
                    requirement,
                    plan,
                )
                self._validate_acquisition_budget(requirement, plan, acquired)
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                if acquisition.attempted and (
                    acquired.receipts or acquired.observations
                ):
                    persistence = transaction_port.persist_depth_acquisition(
                        requirement,
                        acquired,
                    )
                    self._validate_persistence_result(acquired, persistence)
                    reread_requirement = _post_acquisition_reread_requirement(
                        requirement, acquired.receipts,
                    )
                    final_batch = reader.read_depth_candidates(reread_requirement)
                    if len(final_batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError(
                            "candidate reader exceeded bounds.max_candidates"
                        )
                    resolved = resolve_depth(
                        final_batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                    )
                elif acquisition.attempted:
                    persistence = _not_persisted(
                        "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                    )
                else:
                    persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")

        return MarketDataResultV1(
            requirement=requirement,
            result_kind="depth",
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (
                    *final_batch.limitations,
                    *acquisition.data_limitations,
                )
            ),
        )

    def resolve_auction(
        self,
        requirement: DataRequirementV2,
        *,
        reader: AuctionCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: AuctionAcquisitionPort | None = None,
        transaction_port: AuctionTransactionPort | None = None,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("auction resolution requires an instrument target")
        if not isinstance(requirement.request, SnapshotCapabilityRequest):
            raise ValueError("auction resolution requires a snapshot capability request")

        initial_batch = reader.read_auction_candidates(requirement)
        if len(initial_batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        resolved = resolve_auction(
            initial_batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
        )
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")

        if _is_satisfied(resolved.health.status):
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or (
                requirement.bounds.max_external_calls == 0
                and requirement.bounds.max_subscriptions == 0
            )
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                requirement,
                descriptors,
                initial_batch.provider_health,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            else:
                acquired = acquisition_port.acquire_auction_observations(
                    requirement,
                    plan,
                )
                self._validate_acquisition_budget(requirement, plan, acquired)
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                if acquisition.attempted and (
                    acquired.receipts or acquired.observations
                ):
                    persistence = transaction_port.persist_auction_acquisition(
                        requirement,
                        acquired,
                    )
                    self._validate_persistence_result(acquired, persistence)
                    reread_requirement = _post_acquisition_reread_requirement(
                        requirement, acquired.receipts,
                    )
                    final_batch = reader.read_auction_candidates(reread_requirement)
                    if len(final_batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError(
                            "candidate reader exceeded bounds.max_candidates"
                        )
                    resolved = resolve_auction(
                        final_batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                    )
                elif acquisition.attempted:
                    persistence = _not_persisted(
                        "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                    )
                else:
                    persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")

        return MarketDataResultV1(
            requirement=requirement,
            result_kind="auction",
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (
                    *final_batch.limitations,
                    *acquisition.data_limitations,
                )
            ),
        )

    def resolve_market_breadth(
        self,
        requirement: DataRequirementV2,
        *,
        reader: MarketBreadthCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: MarketBreadthAcquisitionPort | None = None,
        transaction_port: MarketBreadthTransactionPort | None = None,
        route_resolution_gate: bool = False,
        completion_clock=None,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, DatasetTarget):
            raise ValueError("market breadth resolution requires a dataset target")
        if not isinstance(requirement.request, DatasetCapabilityRequest):
            raise ValueError("market breadth resolution requires a dataset capability")
        if requirement.request.capability_id not in {
            "market.breadth",
            "market.breadth.current",
        }:
            raise ValueError("market breadth resolver requires a breadth capability")
        resolution_at = requirement.requested_at
        initial_batch = reader.read_market_breadth_candidates(requirement)
        if len(initial_batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        resolved = resolve_market_breadth(
            initial_batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
        )
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")
        if _is_satisfied(resolved.health.status):
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or requirement.bounds.max_external_calls == 0
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                requirement,
                descriptors,
                initial_batch.provider_health,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            elif route_resolution_gate:
                def post_acquisition(
                    _acquired: MarketBreadthAcquisitionResult,
                ) -> tuple[MarketBreadthCandidateBatch, object]:
                    nonlocal resolution_at
                    reread_requirement = requirement
                    if completion_clock is not None:
                        completed_at = completion_clock()
                        if completed_at.utcoffset() is None or completed_at < requirement.requested_at:
                            raise ValueError("acquisition completion clock must be aware and monotonic")
                        resolution_at = max(resolution_at, completed_at)
                        reread_requirement = requirement.model_copy(update={"requested_at": resolution_at})
                    batch = reader.read_market_breadth_candidates(reread_requirement)
                    if len(batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError(
                            "candidate reader exceeded bounds.max_candidates"
                        )
                    return batch, resolve_market_breadth(
                        batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                    )

                gate = self._execute_route_resolution_gate(
                    requirement,
                    plan,
                    initial_batch=initial_batch,
                    initial_resolved=resolved,
                    acquire_route=lambda route_plan: (
                        acquisition_port.acquire_market_breadth_observations(
                            requirement,
                            route_plan,
                        )
                    ),
                    persist_route=lambda acquired: (
                        transaction_port.persist_market_breadth_acquisition(
                            requirement,
                            acquired,
                        )
                    ),
                    post_acquisition=post_acquisition,
                    label="market breadth",
                )
                acquisition = gate.acquisition
                persistence = gate.persistence
                final_batch = gate.final_batch
                resolved = gate.resolved
                acquisition_health = gate.acquisition_health
            else:
                acquired = acquisition_port.acquire_market_breadth_observations(
                    requirement,
                    plan,
                )
                self._validate_acquisition_budget(requirement, plan, acquired)
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                if acquisition.attempted and (
                    acquired.receipts or acquired.observations
                ):
                    persistence = transaction_port.persist_market_breadth_acquisition(
                        requirement,
                        acquired,
                    )
                    self._validate_persistence_result(acquired, persistence)
                    reread_requirement = requirement
                    if completion_clock is not None:
                        completed_at = completion_clock()
                        if completed_at.utcoffset() is None or completed_at < requirement.requested_at:
                            raise ValueError("acquisition completion clock must be aware and monotonic")
                        resolution_at = completed_at
                        reread_requirement = requirement.model_copy(update={"requested_at": resolution_at})
                    final_batch = reader.read_market_breadth_candidates(reread_requirement)
                    if len(final_batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError("candidate reader exceeded bounds.max_candidates")
                    resolved = resolve_market_breadth(
                        final_batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                    )
                elif acquisition.attempted:
                    persistence = _not_persisted(
                        "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                    )
                else:
                    persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")
        return MarketDataResultV1(
            requirement=requirement,
            result_kind="market_breadth",
            resolution_at=resolution_at,
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (*final_batch.limitations, *acquisition.data_limitations)
            ),
        )

    def resolve_market_index(
        self,
        requirement: DataRequirementV2,
        *,
        reader: MarketIndexCandidateReader,
        descriptors: Iterable[ProviderCapabilityDescriptorV2] = (),
        acquisition_port: MarketIndexAcquisitionPort | None = None,
        transaction_port: MarketIndexTransactionPort | None = None,
        official_first: bool = True,
        route_resolution_gate: bool = False,
        completion_clock=None,
    ) -> MarketDataResultV1:
        if not isinstance(requirement.target, DatasetTarget):
            raise ValueError("market index resolution requires a dataset target")
        if not isinstance(requirement.request, DatasetCapabilityRequest):
            raise ValueError("market index resolution requires a dataset capability")
        if requirement.request.capability_id not in {
            "market.index.daily",
            "market.index.snapshot",
        }:
            raise ValueError("market index resolver requires an index capability")
        initial_batch = reader.read_market_index_candidates(requirement)
        if len(initial_batch.candidates) > requirement.bounds.max_candidates:
            raise ValueError("candidate reader exceeded bounds.max_candidates")
        resolved = resolve_market_index(
            initial_batch.candidates,
            policy=requirement.realtime_policy,
            now=requirement.requested_at,
            max_age=timedelta(seconds=requirement.freshness.max_age_seconds),
            requirement=requirement,
            official_first=official_first,
        )
        final_batch = initial_batch
        acquisition_health: tuple[ProviderResourceHealth, ...] = ()
        persistence = _not_persisted("PERSISTENCE_NOT_REQUIRED")
        if _market_index_requirement_satisfied(requirement, resolved):
            acquisition = _not_attempted("PRE_RESOLUTION_SATISFIED")
        elif not allows_external_acquisition(requirement.realtime_policy):
            acquisition = _not_attempted("READ_POLICY_FORBIDS_ACQUISITION")
        elif (
            requirement.bounds.max_provider_attempts == 0
            or requirement.bounds.max_external_calls == 0
        ):
            acquisition = _not_attempted("ACQUISITION_BUDGET_ZERO")
        else:
            plan = plan_data_acquisition_v2(
                requirement,
                descriptors,
                initial_batch.provider_health,
            )
            if plan.unfillable:
                acquisition = _plan_unavailable(plan)
            elif acquisition_port is None:
                acquisition = _not_attempted("ACQUISITION_PORT_UNAVAILABLE")
            elif transaction_port is None:
                acquisition = _not_attempted("TRANSACTION_PORT_UNAVAILABLE")
                persistence = _not_persisted("TRANSACTION_PORT_UNAVAILABLE")
            elif route_resolution_gate:
                def post_acquisition(
                    _acquired: MarketIndexAcquisitionResult,
                ) -> tuple[MarketIndexCandidateBatch, ResolvedMarketIndex]:
                    reread_requirement = requirement
                    if completion_clock is not None:
                        completed_at = completion_clock()
                        if completed_at.utcoffset() is None or completed_at < requirement.requested_at:
                            raise ValueError("acquisition completion clock must be aware and monotonic")
                        reread_requirement = requirement.model_copy(update={"requested_at": completed_at})
                    batch = reader.read_market_index_candidates(reread_requirement)
                    if len(batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError(
                            "candidate reader exceeded bounds.max_candidates"
                        )
                    return batch, resolve_market_index(
                        batch.candidates,
                        policy=requirement.realtime_policy,
                        now=reread_requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=reread_requirement,
                        official_first=official_first,
                    )

                gate = self._execute_route_resolution_gate(
                    requirement,
                    plan,
                    initial_batch=initial_batch,
                    initial_resolved=resolved,
                    acquire_route=lambda route_plan: (
                        acquisition_port.acquire_market_index_observations(
                            requirement,
                            route_plan,
                        )
                    ),
                    persist_route=lambda acquired: (
                        transaction_port.persist_market_index_acquisition(
                            requirement,
                            acquired,
                        )
                    ),
                    post_acquisition=post_acquisition,
                    label="market index",
                )
                acquisition = gate.acquisition
                persistence = gate.persistence
                final_batch = gate.final_batch
                resolved = gate.resolved
                acquisition_health = gate.acquisition_health
            else:
                acquired = acquisition_port.acquire_market_index_observations(
                    requirement,
                    plan,
                )
                self._validate_acquisition_budget(requirement, plan, acquired)
                acquisition = acquired.summary
                acquisition_health = acquired.provider_health
                if acquisition.attempted and (
                    acquired.receipts or acquired.observations
                ):
                    persistence = transaction_port.persist_market_index_acquisition(
                        requirement,
                        acquired,
                    )
                    self._validate_persistence_result(acquired, persistence)
                    if completion_clock is not None:
                        completed_at = completion_clock()
                        if completed_at.utcoffset() is None or completed_at < requirement.requested_at:
                            raise ValueError("acquisition completion clock must be aware and monotonic")
                        requirement = requirement.model_copy(update={"requested_at": completed_at})
                    final_batch = reader.read_market_index_candidates(requirement)
                    if len(final_batch.candidates) > requirement.bounds.max_candidates:
                        raise ValueError("candidate reader exceeded bounds.max_candidates")
                    resolved = resolve_market_index(
                        final_batch.candidates,
                        policy=requirement.realtime_policy,
                        now=requirement.requested_at,
                        max_age=timedelta(
                            seconds=requirement.freshness.max_age_seconds
                        ),
                        requirement=requirement,
                        official_first=official_first,
                    )
                elif acquisition.attempted:
                    persistence = _not_persisted(
                        "NO_PERSISTABLE_ACQUISITION_EVIDENCE"
                    )
                else:
                    persistence = _not_persisted("ACQUISITION_NOT_ATTEMPTED")
        return MarketDataResultV1(
            requirement=requirement,
            result_kind="market_index",
            resolved=resolved,
            provider_health=_merge_provider_health(
                final_batch.provider_health,
                acquisition_health,
            ),
            dataset_health=final_batch.dataset_health,
            acquisition=acquisition,
            persistence=persistence,
            candidate_rejections=final_batch.rejections,
            limitations=_unique(
                (*final_batch.limitations, *acquisition.data_limitations)
            ),
        )


__all__ = [
    "AcquisitionBudgetExceeded",
    "AuctionAcquisitionPort",
    "AuctionAcquisitionResult",
    "AuctionCandidateBatch",
    "AuctionCandidateReader",
    "AuctionTransactionPort",
    "BarAcquisitionPort",
    "BarAcquisitionResult",
    "BarCandidateBatch",
    "BarCandidateReader",
    "BarTransactionPort",
    "DepthAcquisitionPort",
    "DepthAcquisitionResult",
    "DepthCandidateBatch",
    "DepthCandidateReader",
    "DepthTransactionPort",
    "MarketDataGateway",
    "MarketBreadthAcquisitionPort",
    "MarketBreadthAcquisitionResult",
    "MarketBreadthCandidateBatch",
    "MarketBreadthCandidateReader",
    "MarketBreadthTransactionPort",
    "MarketIndexAcquisitionPort",
    "MarketIndexAcquisitionResult",
    "MarketIndexCandidateBatch",
    "MarketIndexCandidateReader",
    "MarketIndexTransactionPort",
    "QuoteAcquisitionPort",
    "QuoteAcquisitionResult",
    "QuoteCandidateBatch",
    "QuoteCandidateReader",
    "QuoteTransactionPort",
]
