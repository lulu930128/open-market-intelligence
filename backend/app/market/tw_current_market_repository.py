"""Cache-only canonical repository for Taiwan current-session aggregates."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import groupby
import json
import logging

from pydantic import ValidationError
from sqlalchemy import and_, func, inspect, or_, tuple_
from sqlalchemy.orm import Session, load_only, defer

from app.db.models import (
    RawFetchResult,
    SourceRegistry,
    TaiwanCurrentBreadthSnapshot,
    TaiwanCurrentIndexSnapshot,
    TaiwanIntradayStockState,
)
from app.market.trading_calendar import TAIWAN_TZ, TAIWAN_SESSION_OPEN_TIME, TAIWAN_SESSION_CLOSE_TIME, is_taiwan_trading_day, taiwan_evidence_session
from app.market.tw_current_market_capabilities import (
    FUGLE_HTTP_CURRENT_INDEX_DESCRIPTOR,
    FUGLE_INDEX_PREVIOUS_CLOSE_LINEAGE_LIMITATION,
    TW_CURRENT_BREADTH_CAPABILITY_ID,
    TW_CURRENT_BREADTH_DATASET_ID,
    TW_CURRENT_INDEX_CAPABILITY_ID,
    TW_CURRENT_INDEX_DATASET_ID,
    TW_CURRENT_INDEX_MAX_ABS_CHANGE_RATIO,
    current_source_binding,
    expected_index_symbol,
)
from app.market.tw_dataset_lifecycle import evaluate_taiwan_candidate_dataset_health
from app.market_data.candidate_repository import CandidateRowRejection
from app.market_data.contracts import (
    AuctionObservation,
    AuctionType,
    InstrumentKey,
    AuctionBreadthObservation,
    BreadthPriceState,
    BreadthAcquisitionDiagnostics,
    AuthorityClass,
    BarFinalization,
    EvidenceFreshness,
    Market,
    MarketBreadthObservation,
    MarketIndexObservation,
    IndexPreviousCloseReference,
    MarketIndexOpeningObservation,
    MarketSession,
    ObservationState,
    Quantity,
    QuantityUnit,
    SourceLineage,
)
from app.market_data.gateway import (
    MarketBreadthCandidateBatch,
    MarketIndexCandidateBatch,
)
from app.market_data.integration_contracts import (
    DataRequirementV2,
    DatasetCapabilityRequest,
    DatasetTarget,
)
from app.market_data.resolution import ResolutionCandidate


TAIPEI_TZ = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TaiwanStockAuctionCompanionRead:
    observation: AuctionObservation
    provider_priority: int
    storage_row_id: int
    raw_result_id: int
    limitations: tuple[str, ...] = ()


def inspect_breadth_acquisition_receipt(db: Session, *, raw_result_id: int) -> dict | None:
    """Explicit internal, cache-only inspect seam, including failed attempts.

RawResult owns durable evidence. No new table, provider IO or market readiness
policy. Selecting by receipt identity avoids mistaking last-good data for a failed
attempt; unknown/legacy receipt versions have no M0.5 evidence.
    """
    from app.market.tw_breadth_acquisition_contract import BreadthAcquisitionEvidence

    with db.no_autoflush:
        raw = db.query(RawFetchResult).filter(RawFetchResult.id == raw_result_id).one_or_none()
        if raw is None:
            return None
        try:
            payload = json.loads(raw.raw_text or "{}")
            evidence = payload.get("acquisition_diagnostics")
            # Failed attempts use CurrentMarketProviderPayload.diagnostics envelope.
            if isinstance(evidence, dict) and "acquisition_diagnostics" in evidence:
                evidence = evidence["acquisition_diagnostics"]
            if not isinstance(evidence, dict) or evidence.get("version") != "tw.mis.breadth.acquisition.v1":
                return None
            parsed = BreadthAcquisitionEvidence.model_validate(evidence)
        except (TypeError, ValueError):
            logger.warning("Invalid breadth acquisition evidence for raw_result_id=%s", raw_result_id)
            return None
        return parsed.model_copy(update={"raw_result_id": raw.id,
            "raw_receipt_id": f"raw_fetch_result:{raw.id}", "content_hash": raw.content_hash}).model_dump(mode="json")
CURRENT_INDEX_MAX_ABS_CHANGE_RATIO = TW_CURRENT_INDEX_MAX_ABS_CHANGE_RATIO

_RAW_FETCH_LINEAGE_COLUMNS = (
    RawFetchResult.id,
    RawFetchResult.source_id,
    RawFetchResult.content_hash,
    RawFetchResult.parser_version,
)
def _breadth_trade_value_metadata(limitations_json: str | None) -> dict:
    """Optional canonical companion; older rows retain unknown value authority."""
    try:
        entries = json.loads(limitations_json or "[]")
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, str) and entry.startswith("TW_BREADTH_TRADE_VALUE:"):
                value = json.loads(entry.partition(":")[2])
                if isinstance(value, dict):
                    return {key: value.get(key) for key in ("trade_value_semantics", "trade_value_is_estimate")}
    except (TypeError, ValueError):
        pass
    return {}


def _breadth_limitations(value: str | None, observation: MarketBreadthObservation) -> list[str]:
    """Verified typed companions are evidence. Preserve warnings and malformed metadata."""
    try:
        entries = json.loads(value or "[]")
    except (TypeError, ValueError):
        return ["CURRENT_BREADTH_LIMITATIONS_MALFORMED"]
    if not isinstance(entries, list):
        return ["CURRENT_BREADTH_LIMITATIONS_MALFORMED"]
    companions = {
        "TW_BREADTH_COVERAGE_REASONS": observation.coverage_reason_counts,
        "TW_BREADTH_TRADE_VALUE": {
            "trade_value_semantics": observation.trade_value_semantics,
            "trade_value_is_estimate": observation.trade_value_is_estimate,
        },
    }
    limitations = []
    for entry in entries:
        if not isinstance(entry, str):
            limitations.append("CURRENT_BREADTH_LIMITATIONS_MALFORMED")
            continue
        name, separator, encoded = entry.partition(":")
        if name in companions and separator:
            try:
                if json.loads(encoded) == companions[name]:
                    continue
            except (TypeError, ValueError):
                pass
            limitations.append("CURRENT_BREADTH_COMPANION_MALFORMED")
        else:
            limitations.append(entry)
    return limitations


def _breadth_coverage_reason_counts(
    limitations_json: str | None,
    *,
    universe_count: int,
    advance_count: int,
    decline_count: int,
    unchanged_count: int,
    received_unclassified_count: int,
    not_received_count: int,
) -> dict[str, int]:
    prefix = "TW_BREADTH_COVERAGE_REASONS:"
    try:
        limitations = json.loads(limitations_json or "[]")
    except (TypeError, json.JSONDecodeError):
        limitations = []
    for item in limitations if isinstance(limitations, list) else []:
        if not isinstance(item, str) or not item.startswith(prefix):
            continue
        try:
            explicit = json.loads(item[len(prefix) :])
            if not isinstance(explicit, dict):
                continue
            counts = {str(key): int(value) for key, value in explicit.items()}
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if sum(counts.values()) == universe_count:
            return counts
    return {
        "advance": advance_count,
        "decline": decline_count,
        "unchanged": unchanged_count,
        "valid_no_trade": 0,
        "suspended_or_not_tradable": 0,
        "provider_missing": not_received_count,
        "mapping_error": 0,
        "unknown": received_unclassified_count,
    }


@dataclass(frozen=True, slots=True)
class TaiwanIndexSeriesRow:
    storage_row_id: int
    source_id: int
    provider: str
    source: str
    authority: AuthorityClass
    provider_priority: int
    raw_result_id: int
    content_hash: str
    trade_date: date
    event_at: datetime
    received_at: datetime
    fetched_at: datetime
    session: MarketSession
    close_value: Decimal
    price_change: Decimal
    finalization: BarFinalization
    official: bool
    provisional: bool
    opening: MarketIndexOpeningObservation | None = None


@dataclass(frozen=True, slots=True)
class TaiwanIndexSeriesBatch:
    rows: tuple[TaiwanIndexSeriesRow, ...] = ()
    rejections: tuple[CandidateRowRejection, ...] = ()
    limitations: tuple[str, ...] = ()


def _aware(value: datetime, *, tz=timezone.utc) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=tz)
    return value.astimezone(tz)


def _freshness(requirement: DataRequirementV2, event_at: datetime) -> EvidenceFreshness:
    age = (requirement.requested_at - _aware(event_at, tz=TAIPEI_TZ)).total_seconds()
    return (
        EvidenceFreshness.LIVE
        if -300 <= age <= requirement.freshness.max_age_seconds
        else EvidenceFreshness.STALE
    )


def read_qualified_index_opening(
    db: Session, *, raw: RawFetchResult, provider: str, index_id: str, trade_date: date,
) -> MarketIndexOpeningObservation | None:
    """Rehydrate explicit opening evidence from one immutable, qualified receipt."""
    source = db.get(SourceRegistry, raw.source_id)
    if source is None or source.source_name != "fugle_http_index_quote":
        return None
    binding = current_source_binding(provider=provider, source=source.source_name,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID)
    if (binding is None or raw.parser_version != binding.parser_version
            or raw.status_code != 200 or raw.error_message or not raw.raw_text
            or sha256(raw.raw_text.encode("utf-8")).hexdigest() != raw.content_hash):
        return None
    from app.market.providers.fugle_http import index_opening_observation
    try:
        observation = index_opening_observation(json.loads(raw.raw_text), scope=index_id,
            lineage=SourceLineage(provider=provider, source=source.source_name,
                authority=binding.descriptor.authority, raw_contract_version=raw.parser_version,
                fetched_at=_aware(raw.fetched_at), content_hash=raw.content_hash,
                raw_receipt_id=f"raw_fetch_result:{raw.id}"))
        return observation if observation.trade_date == trade_date else None
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


_summary_reads = ContextVar("tw_current_summary_reads", default=None)


@contextmanager
def summary_read_scope():
    """One summary or quote bundle. Never reuse schema or rows across GETs."""
    token = _summary_reads.set({})
    try:
        yield
    finally:
        _summary_reads.reset(token)


def current_market_schema(db):
    cache = _summary_reads.get()
    connection = db.connection()
    if cache is None:
        return inspect(connection)
    key = ("schema", connection)
    if key not in cache:
        cache[key] = inspect(connection)
    return cache[key]


class TaiwanCurrentMarketRepository:
    def __init__(self, db: Session) -> None:
        self._db = db

    @staticmethod
    def _target(
        requirement: DataRequirementV2,
        *,
        dataset_id: str,
        capability_id: str,
    ) -> DatasetTarget:
        if not isinstance(requirement.target, DatasetTarget):
            raise ValueError("current market repository requires dataset target")
        if requirement.target.market is not Market.TW:
            raise ValueError("current market repository requires market=TW")
        if requirement.target.dataset_id != dataset_id:
            raise ValueError("current market repository dataset mismatch")
        if not isinstance(requirement.request, DatasetCapabilityRequest):
            raise ValueError("current market repository requires dataset capability")
        if requirement.request.capability_id != capability_id:
            raise ValueError("current market repository capability mismatch")
        return requirement.target

    @staticmethod
    def _identity_valid(
        *,
        provider: str,
        source_name: str,
        authority: str,
        parser_version: str,
        source_id: int,
        raw_result_id: int,
        source: SourceRegistry,
        raw: RawFetchResult,
        capability_id: str,
    ) -> bool:
        binding = current_source_binding(
            provider=provider,
            source=source_name,
            capability_id=capability_id,
        )
        return bool(
            binding is not None
            and binding.descriptor.authority.value == authority
            and binding.parser_version == parser_version
            and source.id == source_id
            and source.source_name == source_name
            and raw.id == raw_result_id
            and raw.source_id == source.id
            and raw.parser_version == parser_version
            and raw.content_hash
        )

    @staticmethod
    def _raw_scope_identity_valid(
        *,
        binding,
        scope_key: str,
        raw: RawFetchResult,
    ) -> bool:
        expected_symbol = expected_index_symbol(binding, index_id=scope_key)
        if expected_symbol is None:
            return True
        try:
            payload = json.loads(raw.raw_text or "")
            actual_symbol = str((payload.get("data") or payload)["symbol"]).strip().upper()
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return False
        return actual_symbol == expected_symbol

    def read_market_index_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> MarketIndexCandidateBatch:
        target = self._target(
            requirement,
            dataset_id=TW_CURRENT_INDEX_DATASET_ID,
            capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        )
        if not current_market_schema(self._db).has_table(
            TaiwanCurrentIndexSnapshot.__tablename__
        ):
            return MarketIndexCandidateBatch(
                dataset_health=evaluate_taiwan_candidate_dataset_health(
                    requirement,
                    dataset_id=TW_CURRENT_INDEX_DATASET_ID,
                    eligible=is_taiwan_trading_day(
                        requirement.requested_at.astimezone(TAIPEI_TZ).date()
                    ),
                ),
                limitations=("TW_CURRENT_INDEX_SCHEMA_UNAVAILABLE",),
            )
        recent_cutoff = requirement.request.from_date - timedelta(days=7)
        # Price and turnover have different requirements, but use the same
        # persisted rows. Re-run validation and resolution for each capability.
        cache = _summary_reads.get()
        key = (self._db, target.scope_key, recent_cutoff, requirement.requested_at,
               requirement.bounds.max_candidates)
        if cache is not None and key in cache:
            return self._index_batch_from_rows(requirement, cache[key])
        provider_query = self._db.query(TaiwanCurrentIndexSnapshot.provider, TaiwanCurrentIndexSnapshot.source).filter(
            TaiwanCurrentIndexSnapshot.index_id == target.scope_key
        )
        providers = (
            provider_query.filter(
                TaiwanCurrentIndexSnapshot.trade_date >= recent_cutoff
            )
            .distinct()
            .order_by(TaiwanCurrentIndexSnapshot.provider.asc())
            .limit(requirement.bounds.max_candidates * 4)
            .all()
        )
        if not providers:
            providers = (
                provider_query.distinct()
                .order_by(TaiwanCurrentIndexSnapshot.provider.asc())
                .limit(requirement.bounds.max_candidates * 4)
                .all()
            )
        rows = []
        for provider, source_name in providers:
            latest_query = (
                self._db.query(
                    TaiwanCurrentIndexSnapshot,
                    RawFetchResult,
                    SourceRegistry,
                )
                .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS))
                .join(
                    RawFetchResult,
                    RawFetchResult.id == TaiwanCurrentIndexSnapshot.raw_result_id,
                )
                .join(
                    SourceRegistry,
                    SourceRegistry.id == TaiwanCurrentIndexSnapshot.source_id,
                )
                .filter(TaiwanCurrentIndexSnapshot.index_id == target.scope_key)
                .filter(TaiwanCurrentIndexSnapshot.provider == provider)
                .filter(TaiwanCurrentIndexSnapshot.source == source_name)
                .filter(TaiwanCurrentIndexSnapshot.event_at <= requirement.requested_at.astimezone(TAIPEI_TZ))
                .filter(TaiwanCurrentIndexSnapshot.received_at <= requirement.requested_at.astimezone(timezone.utc))
                .filter(RawFetchResult.fetched_at <= requirement.requested_at.astimezone(timezone.utc))
            )
            latest = (
                latest_query.filter(
                    TaiwanCurrentIndexSnapshot.trade_date >= recent_cutoff
                )
                .order_by(
                    TaiwanCurrentIndexSnapshot.event_at.desc(),
                    TaiwanCurrentIndexSnapshot.id.desc(),
                )
                .first()
            )
            if latest is None:
                latest = latest_query.order_by(
                    TaiwanCurrentIndexSnapshot.event_at.desc(),
                    TaiwanCurrentIndexSnapshot.id.desc(),
                ).first()
            if latest is not None:
                rows.append(latest)
        if cache is not None:
            cache[key] = rows
        return self._index_batch_from_rows(requirement, rows)

    def _index_batch_from_rows(self, requirement, rows, *, exact_minute=False):
        target = requirement.target
        seen: set[tuple[str, str]] = set()
        candidates: list[ResolutionCandidate[MarketIndexObservation]] = []
        rejections: list[CandidateRowRejection] = []
        event_times: list[datetime] = []
        freshness_values: list[EvidenceFreshness] = []
        for row, raw, source in rows:
            if not exact_minute and (row.provider, row.source) in seen:
                continue
            seen.add((row.provider, row.source))
            binding = current_source_binding(
                provider=row.provider,
                source=row.source,
                capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
            )
            if binding is None or not self._identity_valid(
                provider=row.provider,
                source_name=row.source,
                authority=row.authority,
                parser_version=row.raw_contract_version,
                source_id=row.source_id,
                raw_result_id=row.raw_result_id,
                source=source,
                raw=raw,
                capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_INDEX_LINEAGE_IDENTITY_MISMATCH",
                    )
                )
                continue
            if not self._raw_scope_identity_valid(
                binding=binding,
                scope_key=target.scope_key,
                raw=raw,
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_INDEX_RAW_SCOPE_IDENTITY_MISMATCH",
                    )
                )
                continue
            close_value = Decimal(str(row.close_value))
            price_change = Decimal(str(row.price_change))
            previous_close = close_value - price_change
            if (
                previous_close <= 0
                or abs(price_change) / previous_close
                > CURRENT_INDEX_MAX_ABS_CHANGE_RATIO
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_INDEX_CHANGE_IMPLAUSIBLE",
                    )
                )
                continue
            try:
                observation = MarketIndexObservation(
                    market=Market.TW,
                    index_id=row.index_id,
                    venue=row.venue,
                    lineage=SourceLineage(
                        provider=row.provider,
                        source=row.source,
                        authority=AuthorityClass(row.authority),
                        raw_contract_version=row.raw_contract_version,
                        event_at=_aware(row.event_at, tz=TAIPEI_TZ),
                        received_at=_aware(row.received_at),
                        fetched_at=_aware(row.fetched_at),
                        cache_hit=True,
                        observation_id=f"taiwan_current_index_snapshot:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw.id}",
                        content_hash=raw.content_hash,
                    ),
                    session=MarketSession(row.session),
                    trade_date=row.trade_date,
                    close_value=close_value,
                    price_change=price_change,
                    trade_volume=(
                        Quantity(
                            value=Decimal(row.trade_volume),
                            unit=QuantityUnit(row.trade_volume_unit),
                        )
                        if row.trade_volume is not None and row.trade_volume_unit
                        else None
                    ),
                    trade_value=(
                        Decimal(row.trade_value) if row.trade_value is not None else None
                    ),
                    currency=row.currency,
                    transaction_count=row.transaction_count,
                    state=ObservationState(row.observation_state),
                    value_semantics=row.value_semantics,
                    finalization=BarFinalization(row.finalization),
                    official=row.official,
                    provisional=row.provisional,
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="INVALID_CANONICAL_CURRENT_INDEX",
                    )
                )
                continue
            if row.source == "fugle_http_index_quote":
                from app.market.providers.fugle_http import index_trade_value_observation
                from app.market.providers.fugle_realtime import _decimal as fugle_decimal
                try:
                    payload = json.loads(raw.raw_text or "{}")
                    amount = index_trade_value_observation(payload,
                        scope=target.scope_key, lineage=observation.lineage)
                    reported = fugle_decimal(payload.get("previousClose"), positive=True)
                    observation = MarketIndexObservation.model_validate({**observation.model_dump(),
                        "cumulative_trade_value": amount,
                        "provider_reported_previous_close": reported if reported == previous_close else None})
                except (KeyError, TypeError, ValueError):
                    if not exact_minute:
                        continue
                    # An invalid amount companion does not invalidate a separately
                    # qualified price. Preserve the rejected role in the receipt.
                    rejections.append(CandidateRowRejection(provider=row.provider,
                        source=row.source, storage_row_id=row.id, raw_result_id=raw.id,
                        event_date=row.trade_date, reason_code="INVALID_INDEX_TRADE_VALUE_COMPANION"))
            limitations = binding.persistent_limitations
            if row.previous_close_reference_json and FUGLE_INDEX_PREVIOUS_CLOSE_LINEAGE_LIMITATION in limitations:
                try:
                    reference = IndexPreviousCloseReference.model_validate_json(row.previous_close_reference_json)
                    observation = MarketIndexObservation.model_validate(
                        {**observation.model_dump(), "previous_close_reference": reference})
                except (ValueError, TypeError):
                    rejections.append(CandidateRowRejection(provider=row.provider, source=row.source,
                        storage_row_id=row.id, raw_result_id=raw.id, event_date=row.trade_date,
                        reason_code="INVALID_PREVIOUS_CLOSE_REFERENCE"))
                else:
                    limitations = tuple(code for code in limitations if code != FUGLE_INDEX_PREVIOUS_CLOSE_LINEAGE_LIMITATION)
            amount_role = "cumulative_trade_value" in requirement.quality.required_fields
            closing_amount = False
            if amount_role:
                amount = observation.cumulative_trade_value
                if amount is None or amount.lineage.event_at > requirement.requested_at:
                    continue
                amount_age = (requirement.requested_at - amount.lineage.event_at).total_seconds()
                event = amount.lineage.event_at.astimezone(TAIPEI_TZ)
                closing_amount = (
                    row.source == "fugle_http_index_quote" and payload.get("isClose") is True
                    and requirement.session == MarketSession.POST_CLOSE
                    and observation.trade_date == event.date() == requirement.requested_at.astimezone(TAIPEI_TZ).date()
                    and event.time() == TAIWAN_SESSION_CLOSE_TIME
                )
                if amount_age < 0 or (amount_age > requirement.freshness.max_age_seconds and not closing_amount):
                    continue
            freshness = _freshness(requirement, observation.lineage.event_at)
            if closing_amount:
                freshness = EvidenceFreshness.FRESH
            event_times.append(observation.lineage.event_at)
            freshness_values.append(freshness)
            candidates.append(
                ResolutionCandidate(
                    observation=observation,
                    freshness=freshness,
                    provider_priority=binding.descriptor.priority,
                    session=observation.session,
                    limitations=limitations,
                )
            )
        candidates.sort(key=lambda item: item.provider_priority)
        return MarketIndexCandidateBatch(
            candidates=tuple(candidates if exact_minute else candidates[:requirement.bounds.max_candidates]),
            dataset_health=evaluate_taiwan_candidate_dataset_health(
                requirement,
                dataset_id=TW_CURRENT_INDEX_DATASET_ID,
                eligible=is_taiwan_trading_day(
                    requirement.requested_at.astimezone(TAIPEI_TZ).date()
                ),
                event_times=event_times,
                freshness_values=freshness_values,
                partial=bool(rejections),
            ),
            rejections=tuple(rejections),
            limitations=(
                () if candidates else ("TW_CURRENT_INDEX_CANONICAL_CACHE_MISSING",)
            ),
        )

    def read_stock_auction_companion(
        self, *, instrument: InstrumentKey, auction_type: AuctionType,
        requested_at: datetime, trade_date: date | None = None,
    ) -> TaiwanStockAuctionCompanionRead | None:
        """Decode an exact saved breadth companion without promoting a trade.

        Receipt, snapshot and per-stock clocks must all be visible. The bounded
        historical read uses original companion bytes, never the overwritten
        intraday state or another receipt's mutable provider cache.
        """
        if instrument.market is not Market.TW or instrument.venue not in {"TWSE", "TPEX"}:
            return None
        session = {
            AuctionType.OPENING: MarketSession.OPENING_AUCTION,
            AuctionType.CLOSING: MarketSession.CLOSING_AUCTION,
            AuctionType.INTRADAY: MarketSession.CONTINUOUS,
        }.get(auction_type)
        if session is None:
            return None
        table = TaiwanCurrentBreadthSnapshot
        if not current_market_schema(self._db).has_table(table.__tablename__):
            return None
        day = trade_date or requested_at.astimezone(TAIWAN_TZ).date()
        visible_at = requested_at.astimezone(timezone.utc)
        rows = (self._db.query(table, RawFetchResult, SourceRegistry)
            .join(RawFetchResult, RawFetchResult.id == table.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == table.source_id)
            .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS, RawFetchResult.raw_text,
                RawFetchResult.fetched_at, RawFetchResult.status_code, RawFetchResult.error_message), load_only(
                table.id, table.provider, table.source, table.authority, table.raw_contract_version,
                table.source_id, table.raw_result_id, table.received_at, table.fetched_at))
            .filter(table.venue == instrument.venue, table.trade_date == day,
                    table.session == session.value, table.event_at <= requested_at,
                    table.received_at <= visible_at, table.fetched_at <= visible_at,
                    RawFetchResult.fetched_at <= visible_at)
            .order_by(table.event_at.desc(), table.id.desc()).limit(8).all())
        for row, raw, source in rows:
            if not self._identity_valid(provider=row.provider, source_name=row.source,
                authority=row.authority, parser_version=row.raw_contract_version,
                source_id=row.source_id, raw_result_id=row.raw_result_id,
                source=source, raw=raw, capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID):
                continue
            if (row.provider != "twse_mis" or raw.status_code != 200 or raw.error_message
                or sha256((raw.raw_text or "").encode("utf-8")).hexdigest() != raw.content_hash):
                continue
            try:
                payload = json.loads(raw.raw_text or "")
                companions = payload.get("component_stock_rows")
                if not isinstance(companions, list) or len(companions) > 2000:
                    continue
                matches = [item for item in companions if isinstance(item, dict)
                           and item.get("code") == instrument.symbol and item.get("market") == instrument.venue]
                if len(matches) != 1:
                    continue
                item = matches[0]
                if item.get("indicative_match_available") is not True or item.get("indicative_price_source") != "pz":
                    continue
                event_at = datetime.fromisoformat(item["as_of"])
                received_at = datetime.fromisoformat(item["observation_received_at"])
                if (event_at.tzinfo is None or received_at.tzinfo is None
                    or event_at.astimezone(TAIWAN_TZ).date() != day
                    or item.get("trade_date") != day.isoformat()
                    or taiwan_evidence_session(event_at) is not session
                    or not event_at <= received_at <= _aware(raw.fetched_at) <= requested_at):
                    continue
                price = Decimal(str(item["indicative_match_price"]))
                if not price.is_finite() or price <= 0:
                    continue
                volume = item.get("indicative_match_volume_lots")
                lots = Decimal(str(volume)) if volume is not None else None
                quantity = Quantity(value=lots * 1000, unit=QuantityUnit.SHARE,
                    original_value=lots, original_unit=QuantityUnit.BOARD_LOT,
                    scale=Decimal(1000)) if lots is not None else None
                observation = AuctionObservation(
                    instrument=instrument, auction_type=auction_type, indicative_price=price,
                    indicative_quantity=quantity,
                    lineage=SourceLineage(provider=row.provider, source=row.source,
                        authority=AuthorityClass(row.authority), raw_contract_version=row.raw_contract_version,
                        event_at=event_at, received_at=received_at, fetched_at=_aware(raw.fetched_at),
                        cache_hit=True, raw_receipt_id=f"raw_fetch_result:{raw.id}", content_hash=raw.content_hash,
                        observation_id=f"taiwan_current_breadth_snapshot:{row.id}:auction:{instrument.symbol}"),
                )
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            binding = current_source_binding(provider=row.provider, source=row.source,
                                             capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID)
            limitations = ("TW_REALTIME_PROVIDER_FAILED_AFTER_RECEIPT",) if (
                source.last_error_at is not None and _aware(source.last_error_at) >= _aware(raw.fetched_at)
            ) else ()
            return TaiwanStockAuctionCompanionRead(observation=observation,
                provider_priority=binding.descriptor.priority, storage_row_id=row.id,
                raw_result_id=raw.id, limitations=limitations)
        return None

    def read_completed_auction_observations(self, *, venue: str, requested_at: datetime) -> tuple[AuctionBreadthObservation, ...]:
        """Latest saved observation per completed auction, within the requested day."""
        day = requested_at.astimezone(TAIWAN_TZ).date()
        table = TaiwanCurrentBreadthSnapshot
        schema = current_market_schema(self._db)
        if not schema.has_table(table.__tablename__) or "auction_observation_json" not in {c["name"] for c in schema.get_columns(table.__tablename__)}:
            return ()
        # Two bounded phase windows; do not scan regular-session snapshots.
        found = []
        for phases, complete_time in ((("pre_open", "opening_auction"), TAIWAN_SESSION_OPEN_TIME), (("closing_auction",), TAIWAN_SESSION_CLOSE_TIME)):
            if requested_at.astimezone(TAIWAN_TZ).time().replace(tzinfo=None) < complete_time:
                continue
            rows = (self._db.query(table, RawFetchResult, SourceRegistry)
                .join(RawFetchResult, RawFetchResult.id == table.raw_result_id)
                .join(SourceRegistry, SourceRegistry.id == table.source_id)
                .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS), load_only(
                    table.id, table.provider, table.source, table.authority, table.raw_contract_version,
                    table.source_id, table.raw_result_id, table.auction_observation_json))
                .filter(table.venue == venue, table.trade_date == day,
                        table.auction_observation_json.isnot(None),
                        func.json_valid(table.auction_observation_json) == 1,
                        func.json_extract(table.auction_observation_json, "$.session").in_(phases),
                        table.event_at <= requested_at, table.received_at <= requested_at.astimezone(timezone.utc),
                        RawFetchResult.fetched_at <= requested_at.astimezone(timezone.utc))
                .order_by(table.event_at.desc(), table.id.desc()).limit(8).all())
            for row, raw, source in rows:
                if not self._identity_valid(provider=row.provider, source_name=row.source,
                    authority=row.authority, parser_version=row.raw_contract_version,
                    source_id=row.source_id, raw_result_id=row.raw_result_id,
                    source=source, raw=raw, capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID):
                    continue
                try:
                    auction = AuctionBreadthObservation.model_validate_json(row.auction_observation_json)
                    lineage = auction.lineage
                    valid = (auction.venue == venue and auction.trade_date == day
                        and lineage.provider == row.provider and lineage.source == row.source
                        and lineage.content_hash == raw.content_hash
                        and lineage.raw_receipt_id == f"raw_fetch_result:{raw.id}"
                        and lineage.event_at is not None and lineage.event_at <= requested_at
                        and lineage.event_at.astimezone(TAIWAN_TZ).date() == day
                        and lineage.received_at is not None and lineage.received_at <= requested_at
                        and lineage.fetched_at is not None and lineage.fetched_at <= requested_at)
                except (ValueError, TypeError):
                    continue
                if valid:
                    found.append(auction)
                    break
        return tuple(found)

    def read_market_breadth_candidates(
        self,
        requirement: DataRequirementV2,
    ) -> MarketBreadthCandidateBatch:
        target = self._target(
            requirement,
            dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
            capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
        )
        schema = current_market_schema(self._db)
        table = TaiwanCurrentBreadthSnapshot.__tablename__
        if not schema.has_table(table) or not {
            "auction_observation_json", "acquisition_diagnostics_json",
        }.issubset({column["name"] for column in schema.get_columns(table)}):
            return MarketBreadthCandidateBatch(
                dataset_health=evaluate_taiwan_candidate_dataset_health(
                    requirement,
                    dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
                    eligible=is_taiwan_trading_day(
                        requirement.requested_at.astimezone(TAIPEI_TZ).date()
                    ),
                ),
                limitations=("TW_CURRENT_BREADTH_SCHEMA_UNAVAILABLE",),
            )
        stored_columns = {column["name"] for column in schema.get_columns(table)}
        extension_columns = ("limits_json", "classification_diagnostics_json", "price_states_json")
        # Additive migration window: existing breadth remains readable, while
        # absent companions remain unknown. Remove after supported DBs adopt 0082.
        deferred_extensions = [defer(getattr(TaiwanCurrentBreadthSnapshot, name))
                               for name in extension_columns if name not in stored_columns]
        recent_cutoff = requirement.request.from_date - timedelta(days=7)
        row_query = (
            self._db.query(
                TaiwanCurrentBreadthSnapshot,
                RawFetchResult,
                SourceRegistry,
            )
            .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS), *deferred_extensions)
            .join(RawFetchResult, RawFetchResult.id == TaiwanCurrentBreadthSnapshot.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == TaiwanCurrentBreadthSnapshot.source_id)
            .filter(TaiwanCurrentBreadthSnapshot.venue == target.scope_key)
            # Apply PIT visibility before LIMIT/deduplication. A later receipt
            # must not replace the observation that was visible to this request.
            .filter(TaiwanCurrentBreadthSnapshot.event_at <= requirement.requested_at.astimezone(TAIPEI_TZ))
            .filter(TaiwanCurrentBreadthSnapshot.received_at <= requirement.requested_at.astimezone(timezone.utc))
            .filter(TaiwanCurrentBreadthSnapshot.fetched_at <= requirement.requested_at.astimezone(timezone.utc))
            .filter(RawFetchResult.fetched_at <= requirement.requested_at.astimezone(timezone.utc))
        )
        # Apply the existing candidate cap first, then select the first row
        # per provider just as _breadth_batch_from_rows does before validation.
        # Avoid decoding discarded full-universe JSON and diagnostic payloads.
        def first_per_provider(visible):
            b = TaiwanCurrentBreadthSnapshot
            window = (visible.with_entities(b.provider, b.event_at, b.id)
                      .order_by(b.provider, b.event_at.desc(), b.id.desc())
                      .limit(requirement.bounds.max_candidates * 4).subquery())
            ranked = self._db.query(window.c.id, func.row_number().over(
                partition_by=window.c.provider, order_by=(window.c.event_at.desc(), window.c.id.desc())
            ).label("ordinal")).subquery()
            return row_query.join(ranked, b.id == ranked.c.id).filter(
                ranked.c.ordinal == 1).order_by(b.provider).all()

        rows = first_per_provider(row_query.filter(TaiwanCurrentBreadthSnapshot.trade_date >= recent_cutoff))
        if not rows:
            rows = first_per_provider(row_query)
        return self._breadth_batch_from_rows(requirement, rows, stored_columns)

    def _breadth_batch_from_rows(self, requirement, rows, stored_columns, *, exact_minute=False):
        seen: set[str] = set()
        candidates: list[ResolutionCandidate[MarketBreadthObservation]] = []
        rejections: list[CandidateRowRejection] = []
        limitations: list[str] = []
        event_times: list[datetime] = []
        freshness_values: list[EvidenceFreshness] = []
        partial = False
        for row, raw, source in rows:
            if not exact_minute and row.provider in seen:
                continue
            seen.add(row.provider)
            binding = current_source_binding(
                provider=row.provider,
                source=row.source,
                capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
            )
            if binding is None or not self._identity_valid(
                provider=row.provider,
                source_name=row.source,
                authority=row.authority,
                parser_version=row.raw_contract_version,
                source_id=row.source_id,
                raw_result_id=row.raw_result_id,
                source=source,
                raw=raw,
                capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID,
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_BREADTH_LINEAGE_IDENTITY_MISMATCH",
                    )
                )
                continue
            try:
                observation = MarketBreadthObservation(
                    market=Market.TW,
                    venue=row.venue,
                    lineage=SourceLineage(
                        provider=row.provider,
                        source=row.source,
                        authority=AuthorityClass(row.authority),
                        raw_contract_version=row.raw_contract_version,
                        event_at=_aware(row.event_at, tz=TAIPEI_TZ),
                        received_at=_aware(row.received_at),
                        fetched_at=_aware(row.fetched_at),
                        cache_hit=True,
                        observation_id=f"taiwan_current_breadth_snapshot:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw.id}",
                        content_hash=raw.content_hash,
                    ),
                    session=MarketSession(row.session),
                    trade_date=row.trade_date,
                    scope=row.scope,
                    universe_source=row.universe_source,
                    universe_count=row.universe_count,
                    advance_count=row.advance_count,
                    decline_count=row.decline_count,
                    unchanged_count=row.unchanged_count,
                    unknown_count=row.received_unclassified_count,
                    missing_count=row.not_received_count,
                    price_states=json.loads(row.price_states_json) if "price_states_json" in stored_columns and row.price_states_json else {},
                    limits=json.loads(row.limits_json) if "limits_json" in stored_columns and row.limits_json else None,
                    classification_diagnostics=json.loads(row.classification_diagnostics_json) if "classification_diagnostics_json" in stored_columns and row.classification_diagnostics_json else {},
                    **_breadth_trade_value_metadata(row.limitations_json),
                    coverage_reason_counts=_breadth_coverage_reason_counts(
                        row.limitations_json,
                        universe_count=row.universe_count,
                        advance_count=row.advance_count,
                        decline_count=row.decline_count,
                        unchanged_count=row.unchanged_count,
                        received_unclassified_count=row.received_unclassified_count,
                        not_received_count=row.not_received_count,
                    ),
                    trade_value=(
                        Decimal(row.trade_value) if row.trade_value is not None else None
                    ),
                    currency=row.currency,
                    state=ObservationState(row.observation_state),
                    price_semantics=row.price_semantics,
                    auction=(
                        AuctionBreadthObservation.model_validate_json(row.auction_observation_json)
                        if row.auction_observation_json else None
                    ),
                    acquisition_diagnostics=(
                        BreadthAcquisitionDiagnostics.model_validate_json(row.acquisition_diagnostics_json)
                        if row.acquisition_diagnostics_json else None
                    ),
                    official=row.official,
                    provisional=row.provisional,
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="INVALID_CANONICAL_CURRENT_BREADTH",
                    )
                )
                continue
            limitations.extend(_breadth_limitations(row.limitations_json, observation))
            freshness = (
                EvidenceFreshness.STALE if observation.state is ObservationState.STALE
                else _freshness(requirement, observation.lineage.event_at)
            )
            event_times.append(observation.lineage.event_at)
            freshness_values.append(freshness)
            partial = partial or observation.state is ObservationState.PARTIAL
            candidates.append(
                ResolutionCandidate(
                    observation=observation,
                    freshness=freshness,
                    provider_priority=binding.descriptor.priority,
                    session=observation.session,
                )
            )
        candidates.sort(key=lambda item: item.provider_priority)
        if not candidates:
            limitations.append("TW_CURRENT_BREADTH_CANONICAL_CACHE_MISSING")
        return MarketBreadthCandidateBatch(
            candidates=tuple(candidates if exact_minute else candidates[:requirement.bounds.max_candidates]),
            dataset_health=evaluate_taiwan_candidate_dataset_health(
                requirement,
                dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
                eligible=is_taiwan_trading_day(
                    requirement.requested_at.astimezone(TAIPEI_TZ).date()
                ),
                event_times=event_times,
                freshness_values=freshness_values,
                partial=partial or bool(rejections),
            ),
            rejections=tuple(rejections),
            limitations=tuple(dict.fromkeys(limitations)),
        )

    def iter_superseded_index_amounts(
        self, *, scope: str, trade_date: date, as_of: datetime, successors: dict,
    ):
        """Recover a receipt's independent turnover when its price row was superseded."""
        from app.market.providers.fugle_http import index_trade_value_observation, _microsecond_time

        binding = current_source_binding(provider=FUGLE_HTTP_CURRENT_INDEX_DESCRIPTOR.provider_key,
            source="fugle_http_index_quote", capability_id=TW_CURRENT_INDEX_CAPABILITY_ID)
        source_id = (self._db.query(SourceRegistry.id)
            .filter_by(source_name=binding.source).scalar())
        if source_id is None:
            return
        fetch_times = [lineage.fetched_at for (provider, name, _), lineage in successors.items()
            if provider == binding.descriptor.provider_key and name == binding.source]
        if not fetch_times:
            return
        start = datetime.combine(trade_date, datetime.min.time(), tzinfo=TAIPEI_TZ)
        stop = min(as_of, max(fetch_times))
        linked = self._db.query(TaiwanCurrentIndexSnapshot.id).filter(
            TaiwanCurrentIndexSnapshot.raw_result_id == RawFetchResult.id).exists()
        rows = (self._db.query(RawFetchResult)
            .filter(RawFetchResult.source_id == source_id, RawFetchResult.parser_version == binding.parser_version,
                RawFetchResult.method == "GET", RawFetchResult.status_code == 200,
                RawFetchResult.error_message.is_(None), RawFetchResult.fetched_at >= start.astimezone(timezone.utc),
                RawFetchResult.fetched_at <= stop.astimezone(timezone.utc), ~linked)
            .order_by(RawFetchResult.id))
        for raw in rows.yield_per(64):
            try:
                data = json.loads(raw.raw_text or "")
                if not isinstance(data, dict):
                    raise ValueError("invalid JSON object")
                if data.get("symbol") != expected_index_symbol(binding, index_id=scope):
                    continue
                if data.get("date") != trade_date.isoformat():
                    continue
                if sha256(raw.raw_text.encode("utf-8")).hexdigest() != raw.content_hash:
                    yield None, "SUPERSEDED_AMOUNT_HASH_MISMATCH"
                    continue
                fetched = _aware(raw.fetched_at)
                price_event = _microsecond_time(data.get("closeTime")) or _microsecond_time(data.get("lastUpdated"))
                successor = successors.get((binding.descriptor.provider_key, binding.source, price_event))
                if (price_event is None or price_event.astimezone(TAIPEI_TZ).date() != trade_date
                        or price_event > fetched or successor is None or successor.fetched_at < fetched):
                    yield None, "SUPERSEDED_AMOUNT_CANONICAL_SUCCESSOR_MISSING"
                    continue
                lineage = SourceLineage(provider=binding.descriptor.provider_key, source=binding.source,
                    authority=binding.descriptor.authority, raw_contract_version=binding.parser_version,
                    observation_id=successor.observation_id, raw_receipt_id=f"raw_fetch_result:{raw.id}",
                    content_hash=raw.content_hash, received_at=fetched, fetched_at=fetched, cache_hit=True)
                amount = index_trade_value_observation(data, scope=scope, lineage=lineage)
                if amount.lineage.event_at > as_of:
                    yield None, "AMOUNT_CLOCK_OR_SCOPE_MISMATCH"
                    continue
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                yield None, "INVALID_SUPERSEDED_INDEX_AMOUNT"
                continue
            yield ResolutionCandidate(observation=amount, freshness=EvidenceFreshness.FRESH,
                provider_priority=binding.descriptor.priority, session=taiwan_evidence_session(amount.lineage.event_at)), None

    def iter_minute_replay_batches(
        self, requirement: DataRequirementV2, *, trade_date: date, as_of: datetime,
        event_minute: datetime | None = None,
    ):
        """Decode all visible canonical events on one exchange date, in clock order."""
        is_index = requirement.target.dataset_id == TW_CURRENT_INDEX_DATASET_ID
        table = TaiwanCurrentIndexSnapshot if is_index else TaiwanCurrentBreadthSnapshot
        scope = table.index_id if is_index else table.venue
        receipt_cutoff = as_of.astimezone(timezone.utc)
        raw_columns = list(_RAW_FETCH_LINEAGE_COLUMNS)
        if is_index:
            raw_columns.append(RawFetchResult.raw_text)
        columns = {column["name"] for column in inspect(self._db.connection()).get_columns(table.__tablename__)}
        query = (self._db.query(table, RawFetchResult, SourceRegistry)
            .join(RawFetchResult, RawFetchResult.id == table.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == table.source_id)
            .options(load_only(*raw_columns))
            .filter(scope == requirement.target.scope_key, table.trade_date == trade_date,
                table.event_at <= as_of.astimezone(TAIPEI_TZ),
                table.received_at <= receipt_cutoff, table.fetched_at <= receipt_cutoff,
                RawFetchResult.fetched_at <= receipt_cutoff)
            .order_by(table.event_at, table.id))
        if event_minute is not None:
            start = event_minute.astimezone(TAIPEI_TZ).replace(second=0, microsecond=0, tzinfo=None)
            query = query.filter(table.event_at >= start, table.event_at < start + timedelta(minutes=1))
        if not is_index:
            for name in ("limits_json", "classification_diagnostics_json", "price_states_json"):
                if name not in columns:
                    query = query.options(defer(getattr(table, name)))
        for minute, group in groupby(query.yield_per(64),
                key=lambda entry: _aware(entry[0].event_at, tz=TAIPEI_TZ).replace(second=0, microsecond=0)):
            rows = list(group)
            # Historical reconstruction uses all receipts visible at as_of.
            # Eligibility is assessed no earlier than actual receipt, never as
            # a claim that a delayed correction was known at the event clock.
            known_at = max(max(_aware(row.received_at), _aware(row.fetched_at),
                _aware(row.event_at, tz=TAIPEI_TZ)) for row, _, _ in rows)
            req = requirement.model_copy(update={"requested_at": known_at})
            batch = (self._index_batch_from_rows(req, rows, exact_minute=True) if is_index
                else self._breadth_batch_from_rows(req, rows, columns, exact_minute=True))
            yield minute, req, batch, len(rows)

    def read_market_index_series_rows(
        self,
        *,
        index_id: str,
        trade_date: date,
        max_rows: int = 5000,
    ) -> TaiwanIndexSeriesBatch:
        """Read lineage-valid current-index events for a derived minute series."""

        normalized_index_id = str(index_id or "").strip().upper()
        if normalized_index_id not in {"TAIEX", "TPEX"}:
            raise ValueError("Taiwan index series requires TAIEX or TPEX")
        page_size = max(min(int(max_rows), 10_000), 1)
        if not inspect(self._db.get_bind()).has_table(
            TaiwanCurrentIndexSnapshot.__tablename__
        ):
            return TaiwanIndexSeriesBatch(
                limitations=("TW_CURRENT_INDEX_SCHEMA_UNAVAILABLE",)
            )
        source_keys = (
            self._db.query(
                TaiwanCurrentIndexSnapshot.provider,
                TaiwanCurrentIndexSnapshot.source,
                TaiwanCurrentIndexSnapshot.source_id,
            )
            .filter(TaiwanCurrentIndexSnapshot.index_id == normalized_index_id)
            .filter(TaiwanCurrentIndexSnapshot.trade_date == trade_date)
            .distinct()
            .order_by(
                TaiwanCurrentIndexSnapshot.provider.asc(),
                TaiwanCurrentIndexSnapshot.source.asc(),
                TaiwanCurrentIndexSnapshot.source_id.asc(),
            )
            .all()
        )
        rows: list[
            tuple[TaiwanCurrentIndexSnapshot, RawFetchResult, SourceRegistry]
        ] = []
        for provider, source_name, source_id in source_keys:
            # Scope validation needs the original symbol. Fetch the body only
            # for sources that inspect it, in the same bounded page query.
            binding = current_source_binding(provider=provider, source=source_name,
                capability_id=TW_CURRENT_INDEX_CAPABILITY_ID)
            raw_columns = list(_RAW_FETCH_LINEAGE_COLUMNS)
            if binding and expected_index_symbol(binding, index_id=normalized_index_id):
                raw_columns.append(RawFetchResult.raw_text)
            if source_name == "fugle_http_index_quote":
                raw_columns.extend((RawFetchResult.status_code, RawFetchResult.error_message,
                    RawFetchResult.fetched_at))
            cursor_event_at: datetime | None = None
            cursor_id: int | None = None
            while True:
                query = (
                    self._db.query(
                        TaiwanCurrentIndexSnapshot,
                        RawFetchResult,
                        SourceRegistry,
                    )
                    .options(load_only(*raw_columns))
                    .join(
                        RawFetchResult,
                        RawFetchResult.id
                        == TaiwanCurrentIndexSnapshot.raw_result_id,
                    )
                    .join(
                        SourceRegistry,
                        SourceRegistry.id == TaiwanCurrentIndexSnapshot.source_id,
                    )
                    .filter(
                        TaiwanCurrentIndexSnapshot.index_id == normalized_index_id
                    )
                    .filter(TaiwanCurrentIndexSnapshot.trade_date == trade_date)
                    .filter(TaiwanCurrentIndexSnapshot.provider == provider)
                    .filter(TaiwanCurrentIndexSnapshot.source == source_name)
                    .filter(TaiwanCurrentIndexSnapshot.source_id == source_id)
                )
                if cursor_event_at is not None and cursor_id is not None:
                    query = query.filter(
                        or_(
                            TaiwanCurrentIndexSnapshot.event_at
                            > cursor_event_at,
                            and_(
                                TaiwanCurrentIndexSnapshot.event_at
                                == cursor_event_at,
                                TaiwanCurrentIndexSnapshot.id > cursor_id,
                            ),
                        )
                    )
                page = (
                    query.order_by(
                        TaiwanCurrentIndexSnapshot.event_at.asc(),
                        TaiwanCurrentIndexSnapshot.id.asc(),
                    )
                    .limit(page_size)
                    .all()
                )
                rows.extend(page)
                if len(page) < page_size:
                    break
                cursor_event_at = page[-1][0].event_at
                cursor_id = page[-1][0].id
        rows.sort(key=lambda item: (item[0].event_at, item[0].id))
        accepted: list[TaiwanIndexSeriesRow] = []
        opening_providers: set[str] = set()
        rejections: list[CandidateRowRejection] = []
        limitations: list[str] = []
        for row, raw, source in rows:
            binding = current_source_binding(
                provider=row.provider,
                source=row.source,
                capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
            )
            if binding is None or not self._identity_valid(
                provider=row.provider,
                source_name=row.source,
                authority=row.authority,
                parser_version=row.raw_contract_version,
                source_id=row.source_id,
                raw_result_id=row.raw_result_id,
                source=source,
                raw=raw,
                capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_INDEX_LINEAGE_IDENTITY_MISMATCH",
                    )
                )
                continue
            if not self._raw_scope_identity_valid(
                binding=binding,
                scope_key=normalized_index_id,
                raw=raw,
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="CURRENT_INDEX_RAW_SCOPE_IDENTITY_MISMATCH",
                    )
                )
                continue
            try:
                close_value = Decimal(str(row.close_value))
                price_change = Decimal(str(row.price_change))
                previous_close = close_value - price_change
                authority = AuthorityClass(row.authority)
                session = MarketSession(row.session)
                if (
                    close_value <= 0
                    or previous_close <= 0
                    or abs(price_change) / previous_close
                    > CURRENT_INDEX_MAX_ABS_CHANGE_RATIO
                ):
                    raise ValueError("implausible current index value")
                opening = None
                if row.source == "fugle_http_index_quote" and row.provider not in opening_providers:
                    opening = read_qualified_index_opening(self._db, raw=raw,
                        provider=row.provider, index_id=normalized_index_id, trade_date=trade_date)
                    if opening is not None:
                        opening_providers.add(row.provider)
                accepted.append(
                    TaiwanIndexSeriesRow(
                        storage_row_id=row.id,
                        source_id=row.source_id,
                        provider=row.provider,
                        source=row.source,
                        authority=authority,
                        provider_priority=binding.descriptor.priority,
                        raw_result_id=row.raw_result_id,
                        content_hash=str(raw.content_hash),
                        trade_date=row.trade_date,
                        event_at=_aware(row.event_at, tz=TAIPEI_TZ),
                        received_at=_aware(row.received_at),
                        fetched_at=_aware(row.fetched_at),
                        session=session,
                        close_value=close_value,
                        price_change=price_change,
                        finalization=BarFinalization(row.finalization),
                        official=bool(row.official),
                        provisional=bool(row.provisional),
                        opening=opening,
                    )
                )
            except (TypeError, ValueError):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=row.raw_result_id,
                        event_date=row.trade_date,
                        reason_code="INVALID_CANONICAL_CURRENT_INDEX_SERIES_ROW",
                    )
                )
        if not accepted:
            limitations.append("TW_INDEX_INTRADAY_CANONICAL_CACHE_MISSING")
        if rejections:
            limitations.append("TW_INDEX_INTRADAY_CANDIDATES_REJECTED")
        return TaiwanIndexSeriesBatch(
            rows=tuple(accepted),
            rejections=tuple(rejections),
            limitations=tuple(dict.fromkeys(limitations)),
        )


__all__ = [
    "TaiwanCurrentMarketRepository",
    "TaiwanIndexSeriesBatch",
    "TaiwanIndexSeriesRow",
]


def _retained_symbol_prices(db, *, venue, symbols, states, expected_date, requested_at):
    """Recover the original acquisition by the canonical stock state's receipt pointer."""
    from app.market.providers.tw_current_market import CurrentMarketProviderPayload, parse_current_breadth_observation

    model = TaiwanIntradayStockState
    if not current_market_schema(db).has_table(model.__tablename__):
        return
    pointers = {}
    for code, state in states.items():
        lineage = state["lineage"]
        if lineage["received_at"] < lineage["fetched_at"] and lineage["source"] == "twse_mis_live_breadth":
            pointers.setdefault(int(lineage["raw_receipt_id"].split(":")[1]), set()).add(code)
    rows = db.query(model.stock_id, model.price_as_of, model.component_raw_result_ids_json).filter(
        model.provider == "twse_mis", model.market == venue, model.trade_date == expected_date,
        model.stock_id.in_(symbols), model.has_actual_trade.is_(True), model.price_semantics == "actual_trade",
        model.price_as_of <= requested_at.astimezone(TAIPEI_TZ),
    )
    for code, event, refs in rows:
        prior = states.get(code)
        if prior and prior["price_as_of"] >= event.replace(tzinfo=TAIPEI_TZ):
            continue
        try:
            values = json.loads(refs or "[]")
        except ValueError:
            continue
        for ref in values if isinstance(values, list) else ():
            if isinstance(ref, str) and ref.startswith("raw_fetch_result:"):
                identity = ref.removeprefix("raw_fetch_result:")
                if identity.isdecimal():
                    pointers.setdefault(int(identity), set()).add(code)
    binding = current_source_binding(provider="twse_mis", source="twse_mis_live_breadth")
    receipts = db.query(RawFetchResult.id, RawFetchResult.raw_text, RawFetchResult.content_hash,
                        RawFetchResult.fetched_at, RawFetchResult.status_code, RawFetchResult.error_message
                        ).join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id).filter(
        SourceRegistry.source_name == binding.source, RawFetchResult.parser_version == binding.parser_version)
    cutoff = requested_at.astimezone(timezone.utc)
    # A later collection can replace the snapshot at the same exchange event.
    # For an earlier as-of request, recover visible wire receipts within the two
    # adjacent snapshot IDs. No historical raw-source table scan is needed.
    snapshot = TaiwanCurrentBreadthSnapshot
    anchor = db.query(snapshot.event_at, snapshot.fetched_at, snapshot.raw_result_id, snapshot.source_id).filter_by(
        venue=venue, trade_date=expected_date, source=binding.source).filter(
        snapshot.event_at <= requested_at.astimezone(TAIPEI_TZ))
    upper = anchor.order_by(snapshot.event_at.desc(), snapshot.id.desc()).first()
    if upper and upper.fetched_at and _aware(upper.fetched_at) > cutoff:
        lower = (anchor.filter(snapshot.event_at < upper.event_at, snapshot.fetched_at <= cutoff)
                 .order_by(snapshot.event_at.desc(), snapshot.id.desc()).first())
        if lower and lower.raw_result_id and upper.raw_result_id:
            ids = db.query(RawFetchResult.id).filter(RawFetchResult.source_id == upper.source_id,
                RawFetchResult.id.between(lower.raw_result_id, upper.raw_result_id),
                RawFetchResult.fetched_at <= cutoff, RawFetchResult.status_code == 200,
                RawFetchResult.error_message.is_(None), RawFetchResult.parser_version == binding.parser_version)
            for (raw_id,) in ids:
                pointers.setdefault(raw_id, set()).update(symbols)
    if not pointers:
        return
    for rid, raw, digest, fetched, status, error in receipts.filter(RawFetchResult.id.in_(pointers)).yield_per(1):
        try:
            if not raw or sha256(raw.encode("utf-8")).hexdigest() != digest:
                continue
            body = json.loads(raw)
            codes = pointers[rid]
            if body.get("acquisition_fallback"):
                for code in codes:
                    if states.get(code, {}).get("lineage", {}).get("raw_receipt_id") == f"raw_fetch_result:{rid}":
                        del states[code]
                # Legacy materializations replaced the snapshot at the same venue
                # event with a later guard receipt. The original arrival time and
                # acquisition identity survive in its payload. Seek between real
                # receipt IDs; only the original body is admissible at the cutoff.
                received = datetime.fromisoformat(body["observation_received_at"]).astimezone(timezone.utc)
                acquisition = (body.get("acquisition_diagnostics") or {}).get("acquisition_id")
                if received > cutoff or not acquisition:
                    continue
                floor = (db.query(TaiwanCurrentBreadthSnapshot.raw_result_id)
                         .filter_by(venue=venue, trade_date=expected_date, source=binding.source)
                         .filter(TaiwanCurrentBreadthSnapshot.fetched_at < received)
                         .order_by(TaiwanCurrentBreadthSnapshot.fetched_at.desc()).first())
                if not floor:
                    continue
                originals = receipts.filter(RawFetchResult.id.between(floor[0], rid), RawFetchResult.fetched_at == received,
                                            RawFetchResult.status_code == 200, RawFetchResult.error_message.is_(None))
                for orig_id, orig_raw, orig_hash, orig_fetched, status, error in originals:
                    original = json.loads(orig_raw)
                    if (not original.get("acquisition_fallback") and original.get("market") == venue
                            and (original.get("acquisition_diagnostics") or {}).get("acquisition_id") == acquisition
                            and sha256(orig_raw.encode("utf-8")).hexdigest() == orig_hash):
                        rid, body, digest, fetched = orig_id, original, orig_hash, orig_fetched
                        break
                else:
                    continue
            if (status != 200 or error or _aware(fetched) > cutoff or body.get("market") != venue
                    or body.get("trade_date") != expected_date.isoformat()):
                continue
            selected = {code: body["price_states"][code] for code in codes
                        if code in (body.get("price_states") or {})}
            observation = parse_current_breadth_observation(binding=binding, venue=venue,
                payload=CurrentMarketProviderPayload(payload={**body, "price_states": selected}, status="available"),
                fetched_at=_aware(fetched), content_hash=digest)
            for code, state in observation.price_states.items():
                lineage = state.lineage
                if (lineage.content_hash != digest or lineage.fetched_at != _aware(fetched)
                        or lineage.provider != binding.descriptor.provider_key or lineage.source != binding.source
                        or not lineage.received_at or lineage.received_at > requested_at
                        or state.trade_date != expected_date or state.price_as_of > requested_at):
                    continue
                if code not in states or state.price_as_of > states[code]["price_as_of"]:
                    value = state.model_dump(mode="python")
                    value["lineage"]["raw_receipt_id"] = f"raw_fetch_result:{rid}"
                    states[code] = value
        except (ValueError, TypeError, AttributeError, KeyError):
            logger.warning("Invalid retained %s breadth price receipt %s", venue, rid)


def _restore_receipt_ohl(db: Session, *, states: dict, venue: str) -> None:
    """Read legacy companions only for an explicit symbol selection and its verified receipt."""
    from app.market.tw_market_breadth_contract import actual_quote_ohl

    by_raw = {}
    for code, state in states.items():
        lineage = state["lineage"]
        if (lineage["source"] == "twse_mis_live_breadth"
                and any(state.get(key) is None for key in ("open_price", "high_price", "low_price"))):
            raw_id = int(lineage["raw_receipt_id"].split(":")[1])
            by_raw.setdefault(raw_id, set()).add(code)
    for raw_id, codes in by_raw.items():
        raw = db.get(RawFetchResult, raw_id)
        if (not raw or raw.status_code != 200 or raw.error_message or not raw.raw_text
                or sha256(raw.raw_text.encode("utf-8")).hexdigest() != raw.content_hash):
            continue
        try:
            payload = json.loads(raw.raw_text)
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("market") != venue:
            continue
        matches = {}
        for row in payload.get("component_stock_rows") or ():
            if not isinstance(row, dict) or row.get("code") not in codes or row.get("market") != venue:
                continue
            code = row["code"]
            # A duplicate symbol in one receipt has no unambiguous companion.
            matches[code] = row if code not in matches else None
        for code, row in matches.items():
            state = states[code]
            if (row and raw.content_hash == state["lineage"]["content_hash"]
                    and row.get("trade_date") == state["trade_date"].isoformat()
                    and row.get("price_as_of") == state["price_as_of"].isoformat()
                    and isinstance(row.get("current_price"), (int, float))
                    and Decimal(str(row["current_price"])) == state["price"]):
                for key, value in actual_quote_ohl(row).items():
                    if state.get(key) is None:
                        state[key] = Decimal(str(value))


def read_breadth_price_states(db: Session, *, venue: str, requested_at: datetime,
                            symbols: tuple[str, ...] | None = None,
                            trade_date: date | None = None) -> dict[str, dict]:
    """Read one session's prices at a separate receipt-visibility cutoff.

    Live ingestion defaults to the request day. Completed-session consumers
    supply their market-owned trade date without moving the receipt cutoff.
    """
    request_day = requested_at.astimezone(TAIWAN_TZ).date()
    expected_date = trade_date or request_day
    if expected_date > request_day:
        return {}
    visible_at = requested_at.astimezone(timezone.utc)
    table = TaiwanCurrentBreadthSnapshot.__tablename__
    schema = current_market_schema(db)
    if not schema.has_table(table) or "price_states_json" not in {c["name"] for c in schema.get_columns(table)}:
        return {}
    single_symbol = symbols[0] if symbols is not None and len(symbols) == 1 else None
    batch_symbols = symbols if symbols is not None and 1 < len(symbols) <= 100 else None
    column = TaiwanCurrentBreadthSnapshot.price_states_json
    projection = func.json_extract(column, '$.' + json.dumps(single_symbol)) if single_symbol else column
    if batch_symbols:
        projection = func.json_extract(column, *('$.' + json.dumps(symbol) for symbol in batch_symbols))
    # Keep receipt/session visibility ahead of large JSON reads. SQLite may
    # evaluate json_valid before the other WHERE terms, decoding historical or
    # not-yet-visible universe payloads even when no eligible receipt exists.
    visible = (db.query(TaiwanCurrentBreadthSnapshot.id, TaiwanCurrentBreadthSnapshot.event_at)
           .select_from(TaiwanCurrentBreadthSnapshot)
           .join(RawFetchResult, RawFetchResult.id == TaiwanCurrentBreadthSnapshot.raw_result_id)
           .filter(TaiwanCurrentBreadthSnapshot.venue == venue)
           .filter(TaiwanCurrentBreadthSnapshot.provider == "twse_mis")
           .filter(TaiwanCurrentBreadthSnapshot.source == "twse_mis_live_breadth")
           .filter(TaiwanCurrentBreadthSnapshot.trade_date == expected_date)
           .filter(TaiwanCurrentBreadthSnapshot.event_at <= requested_at.astimezone(TAIPEI_TZ))
           .filter(TaiwanCurrentBreadthSnapshot.received_at <= visible_at,
                   TaiwanCurrentBreadthSnapshot.fetched_at <= visible_at,
                   RawFetchResult.fetched_at <= visible_at)
           .order_by(TaiwanCurrentBreadthSnapshot.event_at.desc(), TaiwanCurrentBreadthSnapshot.id.desc()))
    # Seek only the newest visible receipt. If its JSON is malformed, continue
    # from that exact key without materializing the entire session's metadata.
    row = None
    candidate = visible.first()
    while candidate is not None:
        row = (db.query(projection)
               .filter(TaiwanCurrentBreadthSnapshot.id == candidate.id)
               .filter(func.json_valid(column) == 1).first())
        if row is not None:
            break
        candidate = visible.filter(tuple_(TaiwanCurrentBreadthSnapshot.event_at, TaiwanCurrentBreadthSnapshot.id)
                                   < (candidate.event_at, candidate.id)).first()
    try:
        raw_states = {}
        if row is not None and row[0]:
            raw_states = {single_symbol: json.loads(row[0])} if single_symbol else json.loads(row[0])
        if batch_symbols and isinstance(raw_states, list):
            raw_states = {symbol: value for symbol, value in zip(batch_symbols, raw_states) if value is not None}
        if not isinstance(raw_states, dict):
            raise ValueError("price states must be an object")
    except (ValueError, TypeError):
        logger.warning("Ignoring malformed %s current stock price companion", venue)
        return {}
    parsed = {}
    for code, raw_state in raw_states.items():
        if symbols is not None and code not in symbols:
            continue
        try:
            parsed[code] = BreadthPriceState.model_validate(raw_state)
        except (ValueError, TypeError):
            logger.warning("Ignoring invalid %s current stock price state for %s", venue, code)
    receipt_ids = {
        int(state.lineage.raw_receipt_id.split(":", 1)[1])
        for state in parsed.values()
        if state.lineage.raw_receipt_id and state.lineage.raw_receipt_id.startswith("raw_fetch_result:")
        and state.lineage.raw_receipt_id.split(":", 1)[1].isdigit()
    }
    receipts = {}
    ids = sorted(receipt_ids)
    for offset in range(0, len(ids), 400):
        for raw_id, content_hash, source_name, fetched_at in (db.query(RawFetchResult.id, RawFetchResult.content_hash, SourceRegistry.source_name, RawFetchResult.fetched_at)
                .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                .filter(SourceRegistry.source_name.in_(("twse_mis_live_breadth", "twse_mis_quote_depth")))
                .filter(RawFetchResult.fetched_at <= requested_at.astimezone(timezone.utc))
                .filter(RawFetchResult.id.in_(ids[offset:offset + 400])).all()):
            receipts[f"raw_fetch_result:{raw_id}"] = (content_hash, source_name, _aware(fetched_at))
    states = {}
    for code, state in parsed.items():
        if (state.lineage.raw_receipt_id and state.lineage.provider == "twse_mis"
            and state.lineage.source in {"twse_mis_live_breadth", "twse_mis_quote_depth"}
            and state.lineage.content_hash is not None
            and receipts.get(state.lineage.raw_receipt_id) == (state.lineage.content_hash, state.lineage.source, state.lineage.fetched_at)
            and state.lineage.received_at is not None
            and state.lineage.received_at <= requested_at
            and state.trade_date == expected_date
            and state.price_as_of <= requested_at):
            states[code] = state.model_dump(mode="python")
    if symbols:
        _retained_symbol_prices(db, venue=venue, symbols=symbols, states=states,
                                expected_date=expected_date, requested_at=requested_at)
        _restore_receipt_ohl(db, states=states, venue=venue)
    return states
