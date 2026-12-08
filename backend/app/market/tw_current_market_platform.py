"""Shared Data Core application platform for Taiwan current-session aggregates."""

from __future__ import annotations

from app.market.tw_breadth_projection import project_breadth_coverage

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Literal

from pydantic import Field
from sqlalchemy.orm import Session

from app.market.official_index_platform import read_taiwan_official_index
from app.market.trading_calendar import (
    TAIWAN_TZ,
    TAIWAN_SESSION_OPEN_TIME,
    TAIWAN_SESSION_CLOSE_TIME,
    is_taiwan_trading_day,
    latest_released_trading_day,
    previous_taiwan_trading_day,
    taiwan_market_session,
    taiwan_presentation_session,
)
from app.market.tw_current_market_acquisition import (
    TaiwanCurrentBreadthAcquisitionExecutor,
    TaiwanCurrentIndexAcquisitionExecutor,
)
from app.market.tw_current_market_capabilities import (
    FUGLE_CURRENT_INDEX_DESCRIPTOR,
    TW_CURRENT_BREADTH_CAPABILITY_ID,
    TW_CURRENT_BREADTH_DATASET_ID,
    TW_CURRENT_BREADTH_DESCRIPTORS,
    TW_CURRENT_BREADTH_WINDOW_SECONDS,
    TW_CURRENT_INDEX_CAPABILITY_ID,
    TW_CURRENT_INDEX_DATASET_ID,
    TW_CURRENT_INDEX_DESCRIPTORS,
    TW_INDEX_INTRADAY_CAPABILITY_ID,
    TW_INDEX_INTRADAY_DATASET_ID,
)
from app.market.tw_current_market_repository import (
    TaiwanCurrentMarketRepository,
    TaiwanIndexSeriesRow,
)
from app.market.tw_current_market_transaction import TaiwanCurrentMarketTransaction
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    CanonicalModel,
    IndexPreviousCloseReference,
    Market,
    MarketSession,
)
from app.market_data.gateway import MarketDataGateway, MarketIndexTransactionPort, MarketBreadthTransactionPort
from app.market_data.integration_contracts import (
    DataRequirementV2,
    DatasetCapabilityRequest,
    DatasetTarget,
    FreshnessRequirement,
    MarketDataResultV1,
    QualityRequirement,
    RequestBounds,
)
from app.market_data.policies import DataPurpose, RealtimePolicy
from app.market_data.resolution import resolve_market_breadth, resolve_market_index, resolve_market_trade_value
from app.market_data.provider_catalog import ProviderCapabilityDescriptorV2


class TaiwanIndexPreviousCloseSeed(CanonicalModel):
    """Market-owned lineage for deriving one current-session index change."""

    contract_version: str = "omi.market.tw_index_previous_close_seed.v1"
    index_id: str = Field(min_length=1, max_length=32)
    event_trade_date: date
    reference_trade_date: date
    previous_close: Decimal = Field(gt=0)
    reference: IndexPreviousCloseReference | None = None
    provider: str = Field(min_length=1, max_length=64)
    source: str = Field(min_length=1, max_length=128)
    basis: Literal[
        "official_completed_session",
        "same_session_non_fugle",
    ]


class TaiwanIndexIntradayPoint(CanonicalModel):
    minute_at: datetime
    event_at: datetime
    open_value: Decimal = Field(gt=0)
    high_value: Decimal = Field(gt=0)
    low_value: Decimal = Field(gt=0)
    close_value: Decimal = Field(gt=0)
    provider: str
    source: str
    authority: AuthorityClass
    raw_result_id: int = Field(gt=0)
    source_observation_count: int = Field(gt=0)
    session: MarketSession
    finalization: BarFinalization
    official: bool
    provisional: bool


class TaiwanIndexIntradaySeries(CanonicalModel):
    contract_version: str = "tw.market_index.intraday.v1"
    dataset_id: str = TW_INDEX_INTRADAY_DATASET_ID
    capability_id: str = TW_INDEX_INTRADAY_CAPABILITY_ID
    status: Literal["available", "partial", "missing"]
    index_id: str
    trade_date: date
    points: tuple[TaiwanIndexIntradayPoint, ...] = ()
    previous_close: Decimal | None = None
    coverage_ratio: float = Field(ge=0, le=1)
    expected_minute_count: int = Field(ge=0)
    rejected_candidate_count: int = Field(ge=0)
    candidate_rejections: tuple[dict[str, object], ...] = ()
    limitations: tuple[str, ...] = ()


def current_taiwan_market_session(requested_at: datetime) -> MarketSession:
    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("requested_at must be timezone-aware")
    return taiwan_market_session(requested_at)


def build_taiwan_current_requirement(
    *,
    dataset_id: str,
    capability_id: str,
    scope_key: str,
    requested_at: datetime,
    policy: RealtimePolicy,
    acquiring: bool,
    require_trade_value: bool = False,
) -> DataRequirementV2:
    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("requested_at must be timezone-aware")
    if dataset_id == TW_CURRENT_INDEX_DATASET_ID:
        normalized_scope = str(scope_key or "").strip().upper()
        if normalized_scope not in {"TAIEX", "TPEX"}:
            raise ValueError("current Taiwan index requires TAIEX or TPEX")
    elif dataset_id == TW_CURRENT_BREADTH_DATASET_ID:
        normalized_scope = str(scope_key or "").strip().upper()
        if normalized_scope not in {"TWSE", "TPEX"}:
            raise ValueError("current Taiwan breadth requires TWSE or TPEX")
    else:
        raise ValueError("unsupported Taiwan current dataset")
    presentation = taiwan_presentation_session(requested_at)
    trade_date = presentation["trade_date"]
    required_fields = (
        (
            "close_value",
            "price_change",
            "trade_date",
            "lineage.event_at",
        )
        if dataset_id == TW_CURRENT_INDEX_DATASET_ID
        else ()
    )
    if require_trade_value:
        required_fields = (*required_fields, "cumulative_trade_value")
    max_external_calls = (
        20 if dataset_id == TW_CURRENT_BREADTH_DATASET_ID else 2
    )
    return DataRequirementV2(
        target=DatasetTarget(
            market=Market.TW,
            dataset_id=dataset_id,
            scope_key=normalized_scope,
        ),
        request=DatasetCapabilityRequest(
            capability_id=capability_id,
            from_date=trade_date,
            to_date=trade_date,
            minimum_coverage_ratio=0.0,
        ),
        purpose=DataPurpose.REPAIR if acquiring else DataPurpose.VIEWER,
        realtime_policy=policy,
        session=current_taiwan_market_session(requested_at),
        requested_at=requested_at,
        freshness=FreshnessRequirement(max_age_seconds=60),
        quality=QualityRequirement(
            minimum_authority=AuthorityClass.VENDOR,
            allow_partial=True,
            require_canonical_lineage=True,
            required_fields=required_fields,
        ),
        bounds=RequestBounds(
            max_provider_attempts=2 if acquiring else 0,
            max_external_calls=max_external_calls if acquiring else 0,
            max_subscriptions=0,
            timeout_seconds=(TW_CURRENT_BREADTH_WINDOW_SECONDS
                             if acquiring and dataset_id == TW_CURRENT_BREADTH_DATASET_ID
                             else 40 if acquiring else 30),
            max_candidates=len(TW_CURRENT_INDEX_DESCRIPTORS) if dataset_id == TW_CURRENT_INDEX_DATASET_ID else 3,
            max_rows=10,
        ),
    )


def read_taiwan_current_index(
    db: Session,
    *,
    index_id: str,
    requested_at: datetime | None = None,
    require_trade_value: bool = False,
) -> MarketDataResultV1:
    now = requested_at or datetime.now(TAIWAN_TZ)
    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_INDEX_DATASET_ID,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        scope_key=index_id,
        requested_at=now,
        policy=RealtimePolicy.CACHE_ONLY,
        acquiring=False,
        require_trade_value=require_trade_value,
    )
    result = MarketDataGateway().resolve_market_index(
        requirement,
        reader=TaiwanCurrentMarketRepository(db),
        # Current-session resilience may prefer a fresher, higher-priority
        # vendor stream. Completed official index readers retain the Gateway
        # default (official-first) selection contract.
        official_first=False,
    )
    observed = result.resolved.market_index
    if (require_trade_value or observed is None or observed.previous_close_reference is not None
            or observed.provider_reported_previous_close is None):
        return result
    prior_date = previous_taiwan_trading_day(observed.trade_date, include_value=False)
    prior = read_taiwan_official_index(db, index_id=index_id, trade_date=prior_date,
                                      requested_at=now).resolved.market_index
    if (prior is None or prior.trade_date != prior_date or not prior.official or prior.provisional
            or prior.close_value != observed.provider_reported_previous_close
            or not prior.lineage.raw_receipt_id or not prior.lineage.content_hash):
        return result
    reference = IndexPreviousCloseReference(index_id=index_id, reference_trade_date=prior_date,
        observation_trade_date=prior.trade_date, value=prior.close_value,
        basis="official_corroboration", lineage=prior.lineage)
    verified = observed.model_copy(update={"previous_close_reference": reference})
    return result.model_copy(update={"resolved": result.resolved.model_copy(update={"market_index": verified})})


_INDEX_AUTHORITY_ORDER = {
    AuthorityClass.EXCHANGE: 0,
    AuthorityClass.BROKER: 1,
    AuthorityClass.VENDOR: 2,
    AuthorityClass.DERIVED: 3,
    AuthorityClass.CACHE: 4,
}


def _expected_index_minutes(*, trade_date: date, requested_at: datetime) -> int:
    local_now = requested_at.astimezone(TAIWAN_TZ)
    if trade_date != local_now.date():
        return 271
    session_start = datetime.combine(trade_date, time(9, 0), tzinfo=TAIWAN_TZ)
    session_end = datetime.combine(trade_date, time(13, 30), tzinfo=TAIWAN_TZ)
    effective_end = min(max(local_now, session_start), session_end)
    return int((effective_end - session_start).total_seconds() // 60) + 1


def read_taiwan_index_intraday_series(
    db: Session,
    *,
    index_id: str,
    requested_at: datetime | None = None,
) -> TaiwanIndexIntradaySeries:
    """Resolve one deterministic minute series from canonical current events."""

    now = requested_at or datetime.now(TAIWAN_TZ)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("requested_at must be timezone-aware")
    normalized_index_id = str(index_id or "").strip().upper()
    if normalized_index_id not in {"TAIEX", "TPEX"}:
        raise ValueError("Taiwan index series requires TAIEX or TPEX")
    trade_date = taiwan_presentation_session(now)["trade_date"]
    batch = TaiwanCurrentMarketRepository(db).read_market_index_series_rows(
        index_id=normalized_index_id,
        trade_date=trade_date,
    )
    by_minute_source: dict[
        datetime,
        dict[tuple[str, str], list[TaiwanIndexSeriesRow]],
    ] = defaultdict(lambda: defaultdict(list))
    for row in batch.rows:
        local_event_at = row.event_at.astimezone(TAIWAN_TZ)
        local_clock = local_event_at.timetz().replace(tzinfo=None)
        if not time(9, 0) <= local_clock <= time(13, 30):
            continue
        minute_at = local_event_at.replace(second=0, microsecond=0)
        by_minute_source[minute_at][(row.provider, row.source)].append(row)

    points: list[TaiwanIndexIntradayPoint] = []
    for minute_at, source_groups in sorted(by_minute_source.items()):
        candidates = [
            sorted(rows, key=lambda item: (item.event_at, item.storage_row_id))
            for rows in source_groups.values()
        ]
        selected = min(
            candidates,
            key=lambda rows: (
                _INDEX_AUTHORITY_ORDER.get(rows[-1].authority, 99),
                rows[-1].provider_priority,
                rows[-1].provider,
                rows[-1].source,
            ),
        )
        first = selected[0]
        last = selected[-1]
        values = [row.close_value for row in selected]
        points.append(
            TaiwanIndexIntradayPoint(
                minute_at=minute_at,
                event_at=last.event_at,
                open_value=first.close_value,
                high_value=max(values),
                low_value=min(values),
                close_value=last.close_value,
                provider=last.provider,
                source=last.source,
                authority=last.authority,
                raw_result_id=last.raw_result_id,
                source_observation_count=len(selected),
                session=last.session,
                finalization=last.finalization,
                official=last.official,
                provisional=last.provisional,
            )
        )

    expected_minute_count = _expected_index_minutes(
        trade_date=trade_date,
        requested_at=now,
    )
    coverage_ratio = min(
        len(points) / expected_minute_count if expected_minute_count else 0.0,
        1.0,
    )
    limitations = list(batch.limitations)
    if points and coverage_ratio < 0.95:
        limitations.append("TW_INDEX_INTRADAY_COVERAGE_PARTIAL")
    status: Literal["available", "partial", "missing"] = (
        "missing"
        if not points
        else "available"
        if coverage_ratio >= 0.95
        else "partial"
    )
    first_row = next(
        (
            row
            for row in batch.rows
            if points and row.event_at.astimezone(TAIWAN_TZ).replace(second=0, microsecond=0)
            == points[0].minute_at
            and row.provider == points[0].provider
            and row.source == points[0].source
        ),
        None,
    )
    previous_close = (
        first_row.close_value - first_row.price_change
        if first_row is not None
        and first_row.close_value - first_row.price_change > 0
        else None
    )
    return TaiwanIndexIntradaySeries(
        status=status,
        index_id=normalized_index_id,
        trade_date=trade_date,
        points=tuple(points),
        previous_close=previous_close,
        coverage_ratio=coverage_ratio,
        expected_minute_count=expected_minute_count,
        rejected_candidate_count=len(batch.rejections),
        candidate_rejections=tuple(
            item.model_dump(mode="json") for item in batch.rejections
        ),
        limitations=tuple(dict.fromkeys(limitations)),
    )


def project_taiwan_index_intraday_series(
    series: TaiwanIndexIntradaySeries,
) -> dict[str, object]:
    components: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for point in series.points:
        key = (point.provider, point.source)
        if key in seen:
            continue
        seen.add(key)
        components.append(
            {
                "provider": point.provider,
                "source": point.source,
                "authority": point.authority.value,
            }
        )
    return {
        "stock_id": series.index_id,
        "source": "canonical_taiwan_current_index_series",
        "provider": "resolved_multi_source",
        "source_components": components,
        "source_interval": "event",
        "interval": "1m",
        "trade_date": series.trade_date,
        "coverage_status": series.status,
        "is_partial": series.status != "available",
        "previous_close": (
            float(series.previous_close)
            if series.previous_close is not None
            else None
        ),
        "source_point_count": sum(
            point.source_observation_count for point in series.points
        ),
        "points": [
            {
                "time": point.minute_at,
                "price": float(point.close_value),
                "open": float(point.open_value),
                "high": float(point.high_value),
                "low": float(point.low_value),
                "close": float(point.close_value),
                "volume": None,
                "provider": point.provider,
                "source": point.source,
                "raw_result_id": point.raw_result_id,
                "event_at": point.event_at,
                "session": point.session.value,
                "finalization": point.finalization.value,
                "official": point.official,
                "provisional": point.provisional,
            }
            for point in series.points
        ],
        "series_coverage": {
            "status": series.status,
            "coverage_ratio": series.coverage_ratio,
            "expected_minute_count": series.expected_minute_count,
            "resolved_minute_count": len(series.points),
            "rejected_candidate_count": series.rejected_candidate_count,
            "candidate_rejections": list(series.candidate_rejections),
            "limitations": list(series.limitations),
        },
        "warnings": list(series.limitations),
    }


def read_taiwan_index_previous_close_seed(
    db: Session,
    *,
    index_id: str,
    event_at: datetime,
    requested_at: datetime,
) -> TaiwanIndexPreviousCloseSeed | None:
    """Resolve an exact-date, non-circular previous close for a live index tick."""

    if event_at.tzinfo is None or event_at.utcoffset() is None:
        raise ValueError("event_at must be timezone-aware")
    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
        raise ValueError("requested_at must be timezone-aware")
    normalized_index_id = str(index_id or "").strip().upper()
    event_trade_date = event_at.astimezone(TAIWAN_TZ).date()
    reference_trade_date = previous_taiwan_trading_day(
        event_trade_date,
        include_value=False,
    )
    official = read_taiwan_official_index(
        db,
        index_id=normalized_index_id,
        trade_date=reference_trade_date,
        requested_at=requested_at,
    ).resolved.market_index
    if (
        official is not None
        and official.trade_date == reference_trade_date
        and official.official
        and not official.provisional
        and official.close_value > 0
    ):
        return TaiwanIndexPreviousCloseSeed(
            index_id=normalized_index_id,
            event_trade_date=event_trade_date,
            reference_trade_date=reference_trade_date,
            previous_close=official.close_value,
            reference=(IndexPreviousCloseReference(index_id=normalized_index_id,
                reference_trade_date=reference_trade_date, observation_trade_date=official.trade_date,
                value=official.close_value, basis="official_completed_session", lineage=official.lineage)
                if official.lineage.raw_receipt_id and official.lineage.content_hash else None),
            provider=official.lineage.provider,
            source=official.lineage.source,
            basis="official_completed_session",
        )

    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_INDEX_DATASET_ID,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        scope_key=normalized_index_id,
        requested_at=requested_at,
        policy=RealtimePolicy.CACHE_ONLY,
        acquiring=False,
    )
    batch = TaiwanCurrentMarketRepository(db).read_market_index_candidates(
        requirement
    )
    fugle_provider = FUGLE_CURRENT_INDEX_DESCRIPTOR.provider_key
    for candidate in batch.candidates:
        observation = candidate.observation
        observed_at = observation.lineage.event_at
        previous_close = observation.close_value - observation.price_change
        if (
            observation.trade_date != event_trade_date
            or observation.lineage.provider == fugle_provider
            or observed_at is None
            or any(
                lineage_at is not None and lineage_at > requested_at
                for lineage_at in (
                    observed_at,
                    observation.lineage.received_at,
                    observation.lineage.fetched_at,
                )
            )
            or previous_close <= 0
        ):
            continue
        return TaiwanIndexPreviousCloseSeed(
            index_id=normalized_index_id,
            event_trade_date=event_trade_date,
            reference_trade_date=reference_trade_date,
            previous_close=previous_close,
            reference=(IndexPreviousCloseReference(index_id=normalized_index_id,
                reference_trade_date=reference_trade_date, observation_trade_date=observation.trade_date,
                value=previous_close, basis="same_session_non_fugle", lineage=observation.lineage)
                if observation.lineage.raw_receipt_id and observation.lineage.content_hash else None),
            provider=observation.lineage.provider,
            source=observation.lineage.source,
            basis="same_session_non_fugle",
        )
    return None


def refresh_taiwan_current_index(
    db: Session,
    *,
    index_id: str,
    requested_at: datetime | None = None,
    policy: RealtimePolicy = RealtimePolicy.PREFER_LIVE,
    descriptors: Iterable[
        ProviderCapabilityDescriptorV2
    ] = TW_CURRENT_INDEX_DESCRIPTORS,
    acquisition: TaiwanCurrentIndexAcquisitionExecutor,
    require_trade_value: bool = False,
    completion_clock=None,
    transaction_port: MarketIndexTransactionPort | None = None,
) -> MarketDataResultV1:
    if policy not in {RealtimePolicy.PREFER_LIVE, RealtimePolicy.REQUIRE_LIVE}:
        raise ValueError("current index refresh requires prefer_live or require_live")
    now = requested_at or datetime.now(TAIWAN_TZ)
    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_INDEX_DATASET_ID,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        scope_key=index_id,
        requested_at=now,
        policy=policy,
        acquiring=True,
        require_trade_value=require_trade_value,
    )
    return MarketDataGateway().resolve_market_index(
        requirement,
        reader=TaiwanCurrentMarketRepository(db),
        descriptors=tuple(descriptors),
        acquisition_port=acquisition,
        transaction_port=transaction_port if transaction_port is not None else TaiwanCurrentMarketTransaction(db),
        official_first=False,
        route_resolution_gate=True,
        completion_clock=completion_clock,
    )


def read_taiwan_current_breadth(
    db: Session,
    *,
    venue: str,
    requested_at: datetime | None = None,
) -> MarketDataResultV1:
    now = requested_at or datetime.now(TAIWAN_TZ)
    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
        capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
        scope_key=venue,
        requested_at=now,
        policy=RealtimePolicy.CACHE_ONLY,
        acquiring=False,
    )
    return MarketDataGateway().resolve_market_breadth(
        requirement,
        reader=TaiwanCurrentMarketRepository(db),
    )


def refresh_taiwan_current_breadth(
    db: Session,
    *,
    venue: str,
    requested_at: datetime | None = None,
    policy: RealtimePolicy = RealtimePolicy.PREFER_LIVE,
    descriptors: Iterable[
        ProviderCapabilityDescriptorV2
    ] = TW_CURRENT_BREADTH_DESCRIPTORS,
    acquisition: TaiwanCurrentBreadthAcquisitionExecutor,
    transaction_port: MarketBreadthTransactionPort | None = None,
    completion_clock=None,
) -> MarketDataResultV1:
    if policy not in {RealtimePolicy.PREFER_LIVE, RealtimePolicy.REQUIRE_LIVE}:
        raise ValueError("current breadth refresh requires prefer_live or require_live")
    now = requested_at or datetime.now(TAIWAN_TZ)
    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
        capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
        scope_key=venue,
        requested_at=now,
        policy=policy,
        acquiring=True,
    )
    return MarketDataGateway().resolve_market_breadth(
        requirement,
        reader=TaiwanCurrentMarketRepository(db),
        descriptors=tuple(descriptors),
        acquisition_port=acquisition,
        transaction_port=transaction_port if transaction_port is not None else TaiwanCurrentMarketTransaction(db),
        route_resolution_gate=True,
        completion_clock=completion_clock,
    )


def project_taiwan_current_index(result: MarketDataResultV1) -> dict[str, object]:
    limitations = list(
        dict.fromkeys((*result.limitations, *result.resolved.health.limitations))
    )
    observation = result.resolved.market_index
    if observation is None:
        return {
            "status": "missing",
            "index_id": result.requirement.target.scope_key,
            "provider": None,
            "source": "unavailable",
            "close": None,
            "change": None,
            "previous_close": None,
            "as_of": None,
            "trade_date": None,
            "provisional": True,
            "decision_usable": False,
            "resolved_health": result.resolved.health.model_dump(mode="json"),
            "limitations": limitations,
        }
    previous_close = observation.close_value - observation.price_change
    reference = observation.previous_close_reference
    return {
        "status": observation.state.value,
        "index_id": observation.index_id,
        "provider": observation.lineage.provider,
        "source": observation.lineage.source,
        "close": float(observation.close_value),
        "change": float(observation.price_change),
        "previous_close": float(previous_close) if previous_close > 0 else None,
        "previous_close_trade_date": reference.reference_trade_date if reference else None,
        "previous_close_source": reference.lineage.source if reference else None,
        "previous_close_provider": reference.lineage.provider if reference else None,
        "previous_close_authority": reference.lineage.authority.value if reference else None,
        "previous_close_finalization": ("final" if reference.basis != "same_session_non_fugle"
                                        else "provisional") if reference else None,
        "provider_reported_previous_close": observation.provider_reported_previous_close,
        "previous_close_reference": reference.model_dump(mode="json") if reference else None,
        "as_of": observation.lineage.event_at,
        "trade_date": observation.trade_date,
        "session": observation.session.value,
        "provisional": observation.provisional,
        "official": observation.official,
        "raw_result_id": observation.lineage.raw_receipt_id,
        "lineage": observation.lineage.model_dump(mode="json"),
        "decision_usable": result.resolved.health.research_usable,
        "resolved_health": result.resolved.health.model_dump(mode="json"),
        "candidate_rejections": [
            item.model_dump(mode="json") for item in result.candidate_rejections
        ],
        "limitations": limitations,
    }


def project_taiwan_current_trade_value(result: MarketDataResultV1) -> dict[str, object]:
    """Projection of the amount role; never borrow the price selection clock."""
    index = result.resolved.market_index
    amount = index.cumulative_trade_value if index is not None else None
    return _project_trade_value_observation(amount, result.resolved.health)


def _project_trade_value_observation(amount, health) -> dict[str, object]:
    if amount is None or not health.facts_usable:
        return {"status": "missing", "trade_value": None,
                "resolved_health": health.model_dump(mode="json")}
    return {**project_taiwan_index_turnover(amount), "resolved_health": health.model_dump(mode="json")}


def project_taiwan_index_turnover(amount) -> dict[str, object]:
    return {"status": "available", "market": amount.venue, "trade_date": amount.trade_date.isoformat(),
        "as_of": amount.lineage.event_at.isoformat(), "trade_value": int(amount.value),
        "currency": amount.currency, "trade_value_unit": amount.currency, "scope": amount.scope,
        "trade_value_semantics": amount.semantics, "trade_value_is_estimate": amount.is_estimate,
        "official_flag": amount.official, "is_session_close": amount.is_session_close,
        "provider": amount.lineage.provider, "source": amount.lineage.source,
        "raw_result_id": amount.lineage.raw_receipt_id, "lineage": amount.lineage.model_dump(mode="json")}


def _project_auction_breadth(result: MarketDataResultV1) -> dict[str, object]:
    observation = result.resolved.breadth
    auction = observation.auction if observation else None
    requested_at = result.resolution_at or result.requirement.requested_at
    session = taiwan_market_session(requested_at)
    applicable = session in {MarketSession.PRE_OPEN, MarketSession.OPENING_AUCTION, MarketSession.CLOSING_AUCTION}
    if auction is None:
        return {
            "status": "missing" if applicable else "not_applicable",
            "price_semantics": "auction_indicative",
            "decision_usable": False,
            "is_provisional": True,
            "freshness": {"is_current": False, "is_live": False},
        }
    age = (requested_at - auction.lineage.event_at).total_seconds()
    current = bool(
        applicable and session == auction.session
        and auction.trade_date == requested_at.astimezone(TAIWAN_TZ).date()
        and 0 <= age <= result.requirement.freshness.max_age_seconds
        and not (observation.acquisition_diagnostics and observation.acquisition_diagnostics.fallback_used)
    )
    return {
        "version": auction.contract_version,
        "status": "not_applicable" if not applicable else "stale" if not current
        else "provisional" if auction.classified_count else "unavailable",
        "market": auction.venue,
        "market_session": auction.session.value,
        "trade_date": auction.trade_date,
        "as_of": auction.lineage.event_at,
        "advance_count": auction.advance_count,
        "decline_count": auction.decline_count,
        "unchanged_count": auction.unchanged_count,
        "coverage_count": auction.classified_count,
        "universe_count": auction.universe_count,
        "unknown_count": auction.unknown_count,
        "price_semantics": auction.price_semantics,
        "is_provisional": True,
        "decision_usable": False,
        "source": auction.lineage.source,
        "provider": auction.lineage.provider,
        "lineage": auction.lineage.model_dump(mode="json"),
        "freshness": {
            "status": "current" if current else "stale",
            "is_current": current, "is_live": False, "age_seconds": age,
        },
    }


def project_taiwan_current_breadth(result: MarketDataResultV1) -> dict[str, object]:
    requested_at = result.resolution_at or result.requirement.requested_at
    observation = result.resolved.breadth
    if observation is None:
        return {
            "status": "missing",
            "market": result.requirement.target.scope_key,
            "source": "unavailable",
            "auction_breadth": _project_auction_breadth(result),
            "decision_usable": False,
            "provisional": True,
            "resolved_health": result.resolved.health.model_dump(mode="json"),
            "limitations": list(result.limitations),
        }
    coverage_ratio = (
        observation.classified_count / observation.universe_count
        if observation.universe_count > 0
        else 0.0
    )
    received_unclassified_count = observation.unknown_count
    not_received_count = observation.missing_count
    aggregate_unknown_count = (
        received_unclassified_count + not_received_count
    )
    partition_total = observation.classified_count + aggregate_unknown_count
    reconciliation_status = (
        "balanced"
        if partition_total == observation.universe_count
        else "inconsistent"
    )
    presentation = taiwan_presentation_session(requested_at)
    completed_session = bool(
        presentation["state"] in {"completed", "previous_session"}
        and observation.trade_date == presentation["trade_date"]
        and observation.session in {
            MarketSession.CLOSING_AUCTION, MarketSession.CLOSE_RESOLUTION,
            MarketSession.POST_CLOSE,
        }
    )
    session_final = bool(
        completed_session and not observation.provisional
        and reconciliation_status == "balanced"
    )
    return {
        **project_breadth_coverage({
            "advance_count": observation.advance_count,
            "decline_count": observation.decline_count,
            "unchanged_count": observation.unchanged_count,
            "universe_count": observation.universe_count,
            "missing_count": observation.missing_count,
            "received_unclassified_count": observation.unknown_count,
            "coverage_reason_counts": observation.coverage_reason_counts,
        }),
        "version": observation.contract_version,
        "status": observation.state.value,
        "market": observation.venue,
        "market_session": "post_close" if completed_session else observation.session.value,
        "observation_market_session": observation.session.value,
        "session_semantics": "latest_completed_session" if completed_session else "current_session",
        "finalization": "session_final" if session_final else "provisional",
        "price_semantics": observation.price_semantics,
        "scope": observation.scope,
        "trade_date": observation.trade_date,
        "as_of": observation.lineage.event_at,
        "snapshot_as_of": observation.lineage.event_at,
        "observation_received_at": observation.lineage.received_at,
        "observation_received_freshness": (
            "latest_completed_session" if completed_session
            else "stale" if observation.state.value == "stale"
            or observation.trade_date != requested_at.astimezone(TAIWAN_TZ).date()
            else "missing" if observation.lineage.received_at is None
            else "current" if 0 <= (requested_at - observation.lineage.received_at).total_seconds() <= 90
            else "delayed" if 0 <= (requested_at - observation.lineage.received_at).total_seconds() <= 600
            else "stale"
        ),
        "last_trade_recency": (
            "not_applicable" if observation.valid_no_trade_count == observation.universe_count and observation.universe_count
            else "missing" if not observation.price_states
            else "current" if max((requested_at - state.price_as_of).total_seconds()
                                  for state in observation.price_states.values()) <= 90
            else "delayed" if max((requested_at - state.price_as_of).total_seconds()
                                  for state in observation.price_states.values()) <= 600
            else "stale"
        ),
        "advance_count": observation.advance_count,
        "decline_count": observation.decline_count,
        "unchanged_count": observation.unchanged_count,
        "classified_count": observation.classified_count,
        "received_unclassified_count": received_unclassified_count,
        "not_received_count": not_received_count,
        "unknown_count": aggregate_unknown_count,
        "missing_count": not_received_count,
        "coverage_reason_counts": dict(observation.coverage_reason_counts),
        "classification_diagnostics": dict(observation.classification_diagnostics),
        "trade_value_semantics": observation.trade_value_semantics,
        "trade_value_is_estimate": observation.trade_value_is_estimate,
        "official_flag": observation.official and observation.trade_value_is_estimate is False,
        "lineage": observation.lineage.model_dump(mode="json"),
        "limits": observation.limits.model_dump(mode="json") if observation.limits else None,
        "limit_up_count": observation.limits.up.observed_count if observation.limits and observation.universe_count and observation.limits.up.unknown_count == 0 else None,
        "limit_down_count": observation.limits.down.observed_count if observation.limits and observation.universe_count and observation.limits.down.unknown_count == 0 else None,
        "auction_breadth": _project_auction_breadth(result),
        "acquisition_diagnostics": (
            observation.acquisition_diagnostics.model_dump(mode="json")
            if observation.acquisition_diagnostics else None
        ),
        "reconciliation_status": reconciliation_status,
        "reconciliation_formula": (
            "classified_count + received_unclassified_count + "
            "not_received_count = universe_count"
        ),
        "partition_total": partition_total,
        "universe_count": observation.universe_count,
        "total_count": observation.universe_count,
        "coverage_count": observation.classified_count,
        "coverage_ratio": coverage_ratio,
        "trade_value": (
            int(observation.trade_value)
            if observation.trade_value is not None
            else None
        ),
        "source": observation.lineage.source,
        "provider": observation.lineage.provider,
        "raw_result_id": observation.lineage.raw_receipt_id,
        "is_provisional": observation.provisional,
        "provisional": observation.provisional,
        "decision_usable": (
            session_final and observation.directional_unavailable_count == 0
            if completed_session else result.resolved.health.research_usable
        ),
        "resolved_health": result.resolved.health.model_dump(mode="json"),
        "candidate_rejections": [
            item.model_dump(mode="json") for item in result.candidate_rejections
        ],
        "limitations": list(result.limitations),
        "warnings": [reason for reason in result.limitations
            if not (reason == "PRE_RESOLUTION_SATISFIED" and not result.acquisition.attempted
                    and reason in result.acquisition.limitations)],
    }


def _resolve_replay_role(requirement, candidates, *, role, limitations=()):
    # Preserve the Resolver's authority and provider precedence. Within the
    # same quality and priority, the latest qualified event/revision wins.
    def order(candidate):
        observation = candidate.observation
        return observation.lineage.event_at, observation.lineage.fetched_at

    ordered = sorted(candidates, key=order, reverse=True)
    resolve = resolve_market_breadth if role == "breadth" else resolve_market_index
    kwargs = {} if role == "breadth" else {"official_first": False}
    kwargs.update(policy=RealtimePolicy.CACHE_ONLY, requirement=requirement,
        now=requirement.requested_at, max_age=timedelta(seconds=requirement.freshness.max_age_seconds))
    # Breadth prefers a fully observed directional partition. Quote and
    # turnover each retain normal Resolver priority even if unrelated fields
    # (e.g. index volume) make the whole source observation partial.
    complete = [candidate for candidate in ordered if role == "breadth"
        and candidate.observation.universe_count > 0
        and candidate.observation.classified_count == candidate.observation.universe_count]
    resolved = resolve(complete or ordered, **kwargs)
    if complete and len(complete) < len(ordered) and not resolved.health.facts_usable:
        resolved = resolve(ordered, **kwargs)
    return MarketDataResultV1(requirement=requirement, resolved=resolved,
        result_kind="market_breadth" if role == "breadth" else "market_index",
        limitations=limitations)


def _project_replay_amount(requirement, candidates):
    def revision(candidate):
        lineage = candidate.observation.lineage
        return lineage.event_at, lineage.fetched_at, int(lineage.raw_receipt_id.partition(":")[2])
    known_at = max(max(c.observation.lineage.received_at, c.observation.lineage.fetched_at,
        c.observation.lineage.event_at) for c in candidates)
    req = requirement.model_copy(update={"requested_at": known_at,
        "quality": requirement.quality.model_copy(update={
            "required_fields": ("value", "currency", "trade_date", "lineage.event_at")})})
    selected, health = resolve_market_trade_value(sorted(candidates, key=revision, reverse=True), requirement=req)
    return _project_trade_value_observation(selected, health)


def read_taiwan_market_minute_replay_amount(db: Session, *, index_id: str, minute: datetime, as_of: datetime) -> dict:
    """Inspect an indexed price-minute slice for an independently timestamped, replayable amount."""
    requirement = build_taiwan_current_requirement(dataset_id=TW_CURRENT_INDEX_DATASET_ID,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID, scope_key=index_id, requested_at=minute,
        policy=RealtimePolicy.CACHE_ONLY, acquiring=False)
    candidates = []
    for _, _, batch, _ in TaiwanCurrentMarketRepository(db).iter_minute_replay_batches(
            requirement, trade_date=minute.date(), as_of=as_of, event_minute=minute):
        for candidate in batch.candidates:
            amount = candidate.observation.cumulative_trade_value
            if (amount is not None and amount.lineage.event_at is not None
                    and amount.lineage.event_at.replace(second=0, microsecond=0) == minute):
                candidates.append(replace(candidate, observation=amount))
    return _project_replay_amount(requirement, candidates) if candidates else {}


def build_taiwan_market_minute_replay(
    db: Session, *, trade_date: date, as_of: datetime,
) -> dict:
    """Prepare an exact-date projection outside the minute writer transaction."""
    from app.market.indices import _breadth_status_contract
    from app.market.official_breadth_platform import read_taiwan_official_breadth, project_taiwan_official_breadth

    if as_of.utcoffset() is None or trade_date > as_of.astimezone(TAIWAN_TZ).date():
        raise ValueError("market minute replay needs an aware cutoff on or after the trade date")
    repository = TaiwanCurrentMarketRepository(db)
    items = {}
    amount_companions = defaultdict(list)
    counts = Counter()
    rejected = Counter()
    for index_id, venue in (("TAIEX", "TWSE"), ("TPEX", "TPEX")):
        def item_at(minute):
            return items.setdefault((minute, venue), {"market": venue, "index_id": index_id,
                "time": trade_date, "current_data_core": {}})

        for role, scope, dataset, capability in (
            ("quote", index_id, TW_CURRENT_INDEX_DATASET_ID, TW_CURRENT_INDEX_CAPABILITY_ID),
            ("breadth", venue, TW_CURRENT_BREADTH_DATASET_ID, TW_CURRENT_BREADTH_CAPABILITY_ID),
        ):
            requirement = build_taiwan_current_requirement(dataset_id=dataset,
                capability_id=capability, scope_key=scope, requested_at=datetime.combine(
                    trade_date, time(12), tzinfo=TAIWAN_TZ), policy=RealtimePolicy.CACHE_ONLY, acquiring=False)
            amounts = defaultdict(list)
            successors = {}
            for minute, req, batch, total in repository.iter_minute_replay_batches(
                    requirement, trade_date=trade_date, as_of=as_of):
                counts[role] += total
                rejected.update(entry.reason_code for entry in batch.rejections)
                if minute.date() != trade_date:
                    rejected["EVENT_DATE_MISMATCH"] += total
                    continue
                for candidate in batch.candidates if role == "quote" else ():
                    lineage = candidate.observation.lineage
                    successors[lineage.provider, lineage.source, lineage.event_at] = lineage
                    amount = candidate.observation.cumulative_trade_value
                    if amount is None:
                        continue
                    event = amount.lineage.event_at.astimezone(TAIWAN_TZ)
                    if event > as_of or event.date() != trade_date or amount.venue != venue:
                        rejected["AMOUNT_CLOCK_OR_SCOPE_MISMATCH"] += 1
                        continue
                    amounts[event.replace(second=0, microsecond=0)].append(replace(candidate, observation=amount))
                if not batch.candidates:
                    continue
                result = _resolve_replay_role(req, batch.candidates, role=role, limitations=batch.limitations)
                if not result.resolved.health.facts_usable:
                    rejected[result.resolved.health.selection_reason] += 1
                    continue
                item = item_at(minute)
                if role == "quote":
                    quote = project_taiwan_current_index(result)
                    item.update(close=quote["close"], as_of=quote["as_of"], source=quote["source"])
                    item["current_data_core"]["index"] = quote
                else:
                    breadth = project_taiwan_current_breadth(result)
                    item["breadth"] = breadth
                    item["current_data_core"]["breadth"] = breadth
                    item["breadth_status"] = _breadth_status_contract(item)
                    # A second same-minute breadth receipt may own a qualified
                    # amount even when its direction counts are superseded.
                    # Preserve the original breadth domain and its lineage.
                    for candidate in batch.candidates:
                        observation = candidate.observation
                        if (observation.trade_value is None or
                                observation.lineage.raw_receipt_id == breadth.get("raw_result_id")):
                            continue
                        companion = _resolve_replay_role(req, [candidate], role=role)
                        if companion.resolved.health.facts_usable:
                            projection = project_taiwan_current_breadth(companion)
                            sibling = {"market": venue, "index_id": index_id, "time": trade_date,
                                "breadth": projection, "current_data_core": {"breadth": projection}}
                            sibling["breadth_status"] = _breadth_status_contract(sibling)
                            amount_companions[minute, venue].append(sibling)
            if role == "quote":
                for candidate, reason in repository.iter_superseded_index_amounts(
                        scope=index_id, trade_date=trade_date, as_of=as_of, successors=successors):
                    if reason:
                        rejected[reason] += 1
                        continue
                    counts["superseded_amount"] += 1
                    event = candidate.observation.lineage.event_at.astimezone(TAIWAN_TZ)
                    amounts[event.replace(second=0, microsecond=0)].append(candidate)
            for minute, candidates in amounts.items():
                amount = _project_replay_amount(requirement, candidates)
                if amount.get("trade_value") is None:
                    rejected[amount["resolved_health"]["selection_reason"]] += 1
                    continue
                item_at(minute)["trade_value_observation"] = amount
        if as_of >= datetime.combine(trade_date, TAIWAN_SESSION_CLOSE_TIME, tzinfo=TAIWAN_TZ):
            published = project_taiwan_official_breadth(read_taiwan_official_breadth(
                db, venue=venue, trade_date=trade_date, requested_at=as_of, allow_universe_fallback=False))
            if published.get("official") and published.get("published_limits"):
                event = published["as_of"].astimezone(TAIWAN_TZ)
                if event.date() == trade_date and event <= as_of:
                    minute = event.replace(second=0, microsecond=0)
                    item = item_at(minute)
                    if item.get("breadth"):
                        previous = item["breadth"]
                        amount_companions[minute, venue].append({"market": venue, "index_id": index_id,
                            "time": trade_date, "breadth": previous, "breadth_status": item["breadth_status"]})
                    item["breadth"] = published
                    item["current_data_core"]["breadth"] = published
                    item["breadth_status"] = _breadth_status_contract(item)
                    counts["official_breadth"] += 1
    return {"trade_date": trade_date.isoformat(), "as_of": as_of.isoformat(),
        "source_rows": dict(counts), "rejections": dict(rejected), "minute_keys": len(items),
        "payload": {"as_of": as_of, "indices": [
            item for key in sorted(items) for item in (items[key], *amount_companions[key])]}}


def read_taiwan_completed_auction_breadth(db: Session, *, venue: str, requested_at: datetime) -> list[dict]:
    """Historical indicative evidence; current applicability remains independent."""
    observations = TaiwanCurrentMarketRepository(db).read_completed_auction_observations(
        venue=venue, requested_at=requested_at,
    )
    return [{
        **observation.model_dump(mode="json"),
        "status": "historical", "coverage_count": observation.classified_count,
        "market_session": observation.session.value,
        "as_of": observation.lineage.event_at.isoformat(),
        "received_at": observation.lineage.received_at.isoformat(),
        "is_provisional": True, "decision_usable": False,
        "freshness": {"status": "historical", "is_current": False, "is_live": False},
    } for observation in observations]


def read_taiwan_breadth_lanes(db: Session, *, venue: str, requested_at: datetime) -> dict:
    """Select the session's breadth scope; unlike universes remain separate."""
    from app.market.official_breadth_platform import (
        read_taiwan_official_breadth, project_taiwan_official_breadth,
    )

    local_now = requested_at.astimezone(TAIWAN_TZ)
    if (is_taiwan_trading_day(local_now.date())
        and TAIWAN_SESSION_OPEN_TIME <= local_now.time() < TAIWAN_SESSION_CLOSE_TIME):
        return {"status": "not_applicable", "selected_lane": "current_registered",
                "reason": "CURRENT_SESSION_REQUIREMENT", "official_daily": None,
                "cache_only": True}
    trade_date = latest_released_trading_day(
        release_time=TAIWAN_SESSION_CLOSE_TIME, now=local_now,
    )
    official = project_taiwan_official_breadth(read_taiwan_official_breadth(
        db, venue=venue, trade_date=trade_date, requested_at=requested_at,
        allow_universe_fallback=False,
    ))
    qualified = bool(official.get("official") and official.get("published_limits"))
    return {"status": "selected" if qualified else "pending", "selected_lane": "official_daily",
            "reason": "QUALIFIED_OFFICIAL_AGGREGATE" if qualified else "OFFICIAL_AGGREGATE_PENDING",
            "trade_date": trade_date, "official_daily": official,
            "comparison": "scope_only", "cache_only": True}


__all__ = [
    "TaiwanIndexIntradayPoint",
    "TaiwanIndexIntradaySeries",
    "TaiwanIndexPreviousCloseSeed",
    "build_taiwan_current_requirement",
    "current_taiwan_market_session",
    "project_taiwan_current_breadth",
    "project_taiwan_current_index",
    "project_taiwan_index_intraday_series",
    "read_taiwan_current_breadth",
    "read_taiwan_current_index",
    "read_taiwan_index_intraday_series",
    "read_taiwan_index_previous_close_seed",
    "refresh_taiwan_current_breadth",
    "refresh_taiwan_current_index",
]
