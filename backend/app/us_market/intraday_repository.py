"""Cache-only canonical readers for persisted US quote and intraday evidence."""

from __future__ import annotations

from collections import defaultdict
import json
from urllib.parse import parse_qs, unquote, urlsplit
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import Integer, String, and_, case, column, func, or_, select, true, values
from sqlalchemy.orm import Bundle, Load, Session

from app.db.market_history import history_rows
from app.db.models import (
    MarketIntradayBar,
    MarketIntradayBarLineage,
    RawFetchResult,
    SourceRegistry,
    USQuoteSnapshot,
)
from app.market_data.candidate_repository import CandidateRowRejection
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    DatasetHealth,
    DatasetHealthStatus,
    EvidenceFreshness,
    InstrumentKey,
    InstrumentType,
    Market,
    ObservationState,
    Quantity,
    QuantityUnit,
    QuoteObservation,
    SourceLineage,
    TradeObservationState,
)
from app.market_data.gateway import BarCandidateBatch, QuoteCandidateBatch
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    DataRequirementV2,
    FreshnessBasis,
    InstrumentTarget,
    SnapshotCapabilityRequest,
    freshness_timestamp,
)
from app.market_data.resolution import BarSeriesCandidate, ResolutionCandidate
from app.us_market.market_data.descriptors import (
    US_INTRADAY_PROVIDER_DESCRIPTORS,
    US_QUOTE_PROVIDER_DESCRIPTORS,
)
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.trading_calendar import is_us_trading_day, us_session_close_time
from app.market_data.quality_policy import completed_bar_is_current
from app.market_data.policies import RealtimePolicy


US_EASTERN = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class USIntradayVolumeSession:
    trade_date: date
    provider: str
    source: str
    cumulative_volume: int
    total_volume: int


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _interval_delta(interval: str) -> timedelta:
    if interval.endswith("m") and interval[:-1].isdigit():
        return timedelta(minutes=int(interval[:-1]))
    if interval.endswith("h") and interval[:-1].isdigit():
        return timedelta(hours=int(interval[:-1]))
    raise ValueError("unsupported US persisted intraday interval")


def _freshness(
    requirement: DataRequirementV2,
    lineage: SourceLineage,
    *,
    provider_timeframe: str | None = None,
) -> EvidenceFreshness:
    if str(provider_timeframe or "").strip().lower() in {
        "delayed",
        "end_of_day",
        "unknown",
    }:
        return EvidenceFreshness.STALE
    observed_at = freshness_timestamp(lineage, requirement.freshness.basis)
    if observed_at is None:
        return EvidenceFreshness.UNKNOWN
    completed_current = completed_bar_is_current(
        requirement.freshness, provider=lineage.provider, observed_at=observed_at,
        now=requirement.requested_at,
    )
    if completed_current is not None:
        return EvidenceFreshness.LIVE if completed_current else EvidenceFreshness.STALE
    return _timestamp_freshness(requirement, observed_at)


def _timestamp_freshness(
    requirement: DataRequirementV2,
    observed_at: datetime,
) -> EvidenceFreshness:
    age = (requirement.requested_at - _utc(observed_at)).total_seconds()
    return EvidenceFreshness.LIVE if -300 <= age <= requirement.freshness.max_age_seconds else EvidenceFreshness.STALE


def _descriptor_applies(
    descriptor,
    *,
    instrument_type: InstrumentType,
    venue: str,
    interval: str | None = None,
) -> bool:
    if descriptor.instrument_types and instrument_type not in descriptor.instrument_types:
        return False
    if descriptor.venue_scope and venue not in descriptor.venue_scope:
        return False
    if interval is not None and descriptor.intervals and interval not in descriptor.intervals:
        return False
    return True


def _provider_timeframe_limitations(value: str | None, provider: str | None = None) -> tuple[str, ...]:
    normalized = str(value or "").strip().lower()
    if not normalized or normalized == "real_time":
        return ()
    if normalized == "delayed":
        return ("ALPACA_SIP_DELAYED_EVIDENCE",) if provider == "alpaca" else ("MASSIVE_PROVIDER_TIMEFRAME_DELAYED",)
    if normalized == "end_of_day":
        return ("MASSIVE_PROVIDER_TIMEFRAME_END_OF_DAY",)
    return ("MASSIVE_PROVIDER_TIMEFRAME_UNKNOWN",)


def _fair_budgets(total_rows: int, provider_count: int) -> tuple[int, ...]:
    if provider_count < 1:
        return ()
    quotient, remainder = divmod(total_rows, provider_count)
    return tuple(
        quotient + (1 if index < remainder else 0)
        for index in range(provider_count)
    )


def _dataset_health(requirement: DataRequirementV2, *, dataset_id: str, events: list[datetime], partial: bool,
                    latest_freshness: EvidenceFreshness | None = None) -> DatasetHealth:
    latest = max(events) if events else None
    current = latest is not None and (
        latest_freshness if latest_freshness is not None else _timestamp_freshness(requirement, latest)
    ) is EvidenceFreshness.LIVE
    status = DatasetHealthStatus.PARTIAL if partial and events else DatasetHealthStatus.HEALTHY if current else DatasetHealthStatus.STALE if events else DatasetHealthStatus.MISSING
    return DatasetHealth(
        dataset_id=dataset_id,
        market=Market.US,
        status=status,
        latest_date=_utc(latest).date() if latest is not None else None,
        checked_at=requirement.requested_at,
        refreshable=True,
        refresh_operation="us.refresh_quote" if dataset_id == "us.quote.snapshot" else "us.refresh_intraday_bars",
        detail_code="US_CANONICAL_CACHE_PARTIAL" if partial else "US_CANONICAL_CACHE_AVAILABLE" if events else "US_CANONICAL_CACHE_MISSING",
    )


class USQuoteRepository:
    def __init__(
        self,
        db: Session,
        *,
        descriptors=US_QUOTE_PROVIDER_DESCRIPTORS,
    ) -> None:
        self._db = db
        self._descriptors = {
            descriptor.provider_key: descriptor for descriptor in descriptors
        }

        self._preloaded = None

    def _budgets(self, requirement: DataRequirementV2) -> dict[str, int]:
        if not isinstance(requirement.target, InstrumentTarget) or not isinstance(requirement.request, SnapshotCapabilityRequest) or requirement.request.capability_id != "quote.snapshot" or requirement.target.instrument.market is not Market.US:
            raise ValueError("US quote repository capability mismatch")
        instrument = requirement.target.instrument
        providers = [descriptor.provider_key for descriptor in self._descriptors.values()
                     if _descriptor_applies(descriptor, instrument_type=instrument.instrument_type,
                                            venue=instrument.venue)]
        limits = _fair_budgets(min(requirement.bounds.max_rows, 32), len(providers))
        return {key: limit for key, limit in zip(providers, limits) if limit}

    def _quote_rows(self, cutoff):
        rows = (
            self._db.query(USQuoteSnapshot, RawFetchResult, SourceRegistry)
            .options(Load(RawFetchResult).load_only(
                RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
                RawFetchResult.parser_version, RawFetchResult.content_hash, raiseload=True))
            .join(RawFetchResult, RawFetchResult.id == USQuoteSnapshot.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == USQuoteSnapshot.source_id)
        )
        if cutoff is not None:
            at = _utc(cutoff)
            rows = rows.filter(USQuoteSnapshot.event_at <= at, USQuoteSnapshot.received_at <= at,
                               USQuoteSnapshot.fetched_at <= at, RawFetchResult.fetched_at <= at)
        return rows

    def preload_quotes(self, requirements: dict[str, DataRequirementV2]) -> None:
        """Use a request-local reader. Keep each per-provider limit after the receipt cutoff."""
        if not requirements:
            return
        cutoff = next(iter(requirements.values())).requested_at
        lanes = defaultdict(list)
        for symbol, requirement in requirements.items():
            if (requirement.realtime_policy is not RealtimePolicy.CACHE_ONLY
                    or requirement.requested_at != cutoff or requirement.target.instrument.symbol != symbol):
                raise ValueError("Quote batch requires a single cache-only observation time")
            for provider, limit in self._budgets(requirement).items():
                lanes[provider, limit].append(symbol)
        self._preloaded = {key: (req, []) for key, req in requirements.items()}
        if not lanes:
            return
        rows = self._quote_rows(cutoff)
        model = USQuoteSnapshot
        if self._db.get_bind().dialect.name == "postgresql":
            # Seek the existing provider/symbol/event index once per lane.
            # Rank only cache-visible receipts, just as for a single quote.
            budgets = values(
                column("symbol", String), column("provider", String), column("budget", Integer),
                name="quote_budgets",
            ).data([(symbol, provider, limit)
                    for (provider, limit), symbols in lanes.items() for symbol in symbols])
            recent = (rows.with_entities(model.id.label("quote_id"))
                      .filter(model.symbol == budgets.c.symbol, model.provider == budgets.c.provider)
                      .order_by(model.event_at.desc(), model.id.desc()).limit(budgets.c.budget)
                      .correlate(budgets).statement.lateral())
            selected_ids = select(recent.c.quote_id).select_from(budgets.join(recent, true()))
            selected = rows.filter(model.id.in_(selected_ids))
        else:
            lane = case(*[(and_(model.provider == provider, model.symbol.in_(symbols)), limit)
                          for (provider, limit), symbols in lanes.items()], else_=0)
            ranked = (rows.with_entities(model.id.label("quote_id"), lane.label("budget"),
                func.row_number().over(partition_by=(model.symbol, model.provider),
                    order_by=(model.event_at.desc(), model.id.desc())).label("position"))
                .filter(model.symbol.in_(tuple(requirements)), model.provider.in_({p for p, _ in lanes}))
                .subquery())
            selected = rows.join(ranked, ranked.c.quote_id == model.id).filter(ranked.c.position <= ranked.c.budget)
        for row in selected:
            self._preloaded[row[0].symbol][1].append(row)

    def read_quote_candidates(self, requirement: DataRequirementV2) -> QuoteCandidateBatch:
        budgets = self._budgets(requirement)
        instrument = requirement.target.instrument
        if self._preloaded is not None:
            stored, rows = self._preloaded[instrument.symbol]
            if stored != requirement:
                raise ValueError("Quote batch requirement changed")
        else:
            cutoff = requirement.requested_at if requirement.realtime_policy is RealtimePolicy.CACHE_ONLY else None
            query = self._quote_rows(cutoff).filter(USQuoteSnapshot.symbol == instrument.symbol)
            rows = []
            for provider, budget in budgets.items():
                rows.extend(query.filter(USQuoteSnapshot.provider == provider)
                            .order_by(USQuoteSnapshot.event_at.desc(), USQuoteSnapshot.id.desc())
                            .limit(budget).all())
        rows.sort(key=lambda item: (item[0].event_at, item[0].id), reverse=True)
        candidates: list[ResolutionCandidate[QuoteObservation]] = []
        rejections: list[CandidateRowRejection] = []
        events: list[datetime] = []
        seen: set[tuple[str, str]] = set()
        for row, raw, source in rows:
            identity = (row.provider, row.source)
            if identity in seen:
                continue
            descriptor = self._descriptors.get(row.provider)
            identity_invalid = (
                row.symbol != instrument.symbol
                or row.venue != instrument.venue
                or row.instrument_type != instrument.instrument_type.value
            )
            applicability_invalid = descriptor is None or not _descriptor_applies(
                descriptor,
                instrument_type=instrument.instrument_type,
                venue=instrument.venue,
            )
            if identity_invalid:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=row.raw_result_id, event_date=_utc(row.event_at).date(), reason_code="US_QUOTE_INSTRUMENT_IDENTITY_MISMATCH"))
                continue
            if applicability_invalid:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=row.raw_result_id, event_date=_utc(row.event_at).date(), reason_code="US_QUOTE_DESCRIPTOR_APPLICABILITY_MISMATCH"))
                continue
            assert descriptor is not None
            invalid = (
                source.source_name != row.source
                or raw.source_id != source.id
                or raw.parser_version != row.raw_contract_version
                or raw.content_hash != row.raw_payload_hash
            )
            if invalid:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=row.raw_result_id, event_date=_utc(row.event_at).date(), reason_code="US_QUOTE_LINEAGE_IDENTITY_MISMATCH"))
                continue
            try:
                quote = QuoteObservation(
                    instrument=instrument,
                    lineage=SourceLineage(
                        provider=row.provider,
                        source=row.source,
                        authority=AuthorityClass(row.authority),
                        raw_contract_version=row.raw_contract_version,
                        event_at=_utc(row.event_at),
                        received_at=_utc(row.received_at),
                        fetched_at=_utc(raw.fetched_at),
                        cache_hit=True,
                        observation_id=f"us_quote_snapshot:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw.id}",
                        content_hash=raw.content_hash,
                    ),
                    trade_date=row.trade_date,
                    currency=row.currency,
                    state=ObservationState(row.observation_state),
                    trade_state=TradeObservationState(row.trade_state),
                    last_trade_price=Decimal(str(row.last_trade_price)) if row.last_trade_price is not None else None,
                    last_trade_quantity=Quantity(value=Decimal(row.last_trade_quantity), unit=QuantityUnit.SHARE) if row.last_trade_quantity is not None else None,
                    cumulative_quantity=Quantity(value=Decimal(row.cumulative_quantity), unit=QuantityUnit.SHARE) if row.cumulative_quantity is not None else None,
                    open_price=Decimal(str(row.open_price)) if row.open_price is not None else None,
                    high_price=Decimal(str(row.high_price)) if row.high_price is not None else None,
                    low_price=Decimal(str(row.low_price)) if row.low_price is not None else None,
                    previous_close=Decimal(str(row.previous_close)) if row.previous_close is not None else None,
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=row.raw_result_id, event_date=_utc(row.event_at).date(), reason_code="INVALID_CANONICAL_US_QUOTE"))
                continue
            freshness = _freshness(
                requirement,
                quote.lineage,
                provider_timeframe=row.provider_timeframe,
            )
            observed_at = freshness_timestamp(quote.lineage, requirement.freshness.basis)
            if observed_at is not None:
                events.append(_utc(observed_at))
            candidates.append(
                ResolutionCandidate(
                    observation=quote,
                    freshness=freshness,
                    provider_priority=descriptor.priority,
                    session=us_session_for_timestamp(_utc(row.event_at)),
                    limitations=tuple(
                        dict.fromkeys(
                            (
                                *descriptor.limitations,
                                *_provider_timeframe_limitations(
                                    row.provider_timeframe
                                ),
                            )
                        )
                    ),
                )
            )
            seen.add(identity)
        candidates.sort(key=lambda item: item.provider_priority)
        return QuoteCandidateBatch(
            candidates=tuple(candidates[: requirement.bounds.max_candidates]),
            dataset_health=_dataset_health(requirement, dataset_id="us.quote.snapshot", events=events, partial=bool(rejections)),
            rejections=tuple(rejections),
            limitations=(
                ("US_QUOTE_DESCRIPTOR_APPLICABILITY_MISMATCH",)
                if not budgets
                else ()
            )
            + (() if candidates else ("US_QUOTE_CANONICAL_CACHE_MISSING",)),
        )


class USIntradayBarRepository:
    def completed_minute_receipt(self, *, symbol, bars, start, end, cutoff):
        """A complete SIP response can account for minutes without a qualifying aggregate."""
        source = "alpaca.sip.stock_bars.1m"
        if any(bar.lineage.source != source for bar in bars):
            return None
        candidates = (self._db.query(RawFetchResult).join(SourceRegistry)
                      .filter(SourceRegistry.source_name == source, RawFetchResult.status_code == 200,
                              RawFetchResult.method == "GET", RawFetchResult.parser_version == "alpaca.stock_bars.v2",
                              RawFetchResult.url.startswith(f"https://data.alpaca.markets/v2/stocks/{symbol}/bars?"),
                              RawFetchResult.fetched_at >= end.astimezone(timezone.utc),
                              RawFetchResult.fetched_at <= cutoff.astimezone(timezone.utc))
                      .order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).yield_per(8))
        canonical = {b.start_at: (b.open_price, b.high_price, b.low_price, b.close_price,
                                   b.volume.value if b.volume else None) for b in bars}
        for receipt in candidates:
            matched = self._minute_receipt_matches(receipt, symbol, canonical, start, end)
            if matched is not None:
                return receipt.id if matched else None
        return None

    @staticmethod
    def _minute_receipt_matches(receipt, symbol, canonical, start, end):
        url = urlsplit(receipt.url)
        query = parse_qs(url.query)
        if (url.hostname != "data.alpaca.markets" or unquote(url.path) != f"/v2/stocks/{symbol}/bars"
                or query.get("timeframe") != ["1Min"] or query.get("feed") != ["sip"]
                or query.get("adjustment") != ["raw"] or "page_token" in query):
            return None
        try:
            if (datetime.fromisoformat(query["start"][0]) > start
                    or datetime.fromisoformat(query["end"][0]) < end - timedelta(minutes=1)):
                return None
            payload = json.loads(receipt.raw_text, parse_float=Decimal)
            if (not isinstance(payload, dict) or payload.get("symbol") != symbol or "next_page_token" not in payload
                    or payload["next_page_token"] is not None or "bars" not in payload):
                return None
            if payload["bars"] is None:
                return not canonical
            if not isinstance(payload["bars"], list):
                return False
            rows = {}
            for item in payload["bars"]:
                timestamp = datetime.fromisoformat(item["t"])
                if timestamp.tzinfo is None:
                    return False
                if start <= timestamp < end:
                    if timestamp in rows or timestamp.second or timestamp.microsecond:
                        return False
                    rows[timestamp] = tuple(item[key] for key in ("o", "h", "l", "c", "v"))
            return rows == canonical
        except (KeyError, TypeError, ValueError, IndexError):
            return False

    def __init__(
        self,
        db: Session,
        *,
        descriptors=US_INTRADAY_PROVIDER_DESCRIPTORS,
    ) -> None:
        self._db = db
        self._descriptors = {
            descriptor.provider_key: descriptor for descriptor in descriptors
        }

    def latest_bar_time(
        self,
        *,
        instrument: InstrumentKey,
        interval: str = "1m",
    ) -> datetime | None:
        """Return the latest eligible persisted bar time without loading history."""

        eligible_providers = tuple(
            descriptor.provider_key
            for descriptor in self._descriptors.values()
            if _descriptor_applies(
                descriptor,
                instrument_type=instrument.instrument_type,
                venue=instrument.venue,
                interval=interval,
            )
        )
        if not eligible_providers:
            return None
        latest = (
            self._db.query(MarketIntradayBar.bar_time)
            .join(
                MarketIntradayBarLineage,
                MarketIntradayBarLineage.bar_id == MarketIntradayBar.id,
            )
            .filter(MarketIntradayBar.stock_id == instrument.symbol)
            .filter(MarketIntradayBar.market == instrument.venue)
            .filter(MarketIntradayBar.interval == interval)
            .filter(MarketIntradayBar.provider.in_(eligible_providers))
            # Walk the symbol/venue/interval time index from the newest row.
            # MAX across the lineage join can probe every historical minute.
            .order_by(MarketIntradayBar.bar_time.desc(), MarketIntradayBar.id.desc())
            .limit(1)
            .scalar()
        )
        return _utc(latest) if latest is not None else None

    def _read_provider_rows(
        self,
        *,
        instrument: InstrumentKey,
        request: BarCapabilityRequest,
        provider: str,
        limit: int,
        requested_at: datetime,
        before: tuple[datetime, int] | None = None,
    ):
        """Read one stable descending provider page.

        The cursor is based on the same immutable ordering columns as the
        query.  A newly materialized latest bar therefore cannot shift the
        second page and make an already-read row appear twice.
        """

        if limit <= 0:
            return []
        query = (
            # The decoder only consumes these scalar fields. Hydrating four ORM
            # entities per minute competes with both readers and the materializer.
            self._db.query(
                Bundle("bar", MarketIntradayBar.id, MarketIntradayBar.provider,
                       MarketIntradayBar.source, MarketIntradayBar.stock_id,
                       MarketIntradayBar.symbol, MarketIntradayBar.market,
                       MarketIntradayBar.interval, MarketIntradayBar.bar_time,
                       MarketIntradayBar.open_price, MarketIntradayBar.high_price,
                       MarketIntradayBar.low_price, MarketIntradayBar.close_price,
                       MarketIntradayBar.trade_volume, MarketIntradayBar.volume_status,
                       MarketIntradayBar.trade_value),
                Bundle("lineage", MarketIntradayBarLineage.provider, MarketIntradayBarLineage.source,
                       MarketIntradayBarLineage.raw_result_id, MarketIntradayBarLineage.source_interval,
                       MarketIntradayBarLineage.raw_contract_version, MarketIntradayBarLineage.authority,
                       MarketIntradayBarLineage.event_at, MarketIntradayBarLineage.received_at,
                       MarketIntradayBarLineage.fetched_at, MarketIntradayBarLineage.finalization,
                       MarketIntradayBarLineage.provider_timeframe),
                Bundle("raw", RawFetchResult.id, RawFetchResult.source_id,
                       RawFetchResult.parser_version, RawFetchResult.content_hash),
                Bundle("source", SourceRegistry.id, SourceRegistry.source_name),
            )
            .select_from(MarketIntradayBar)
            .join(
                MarketIntradayBarLineage,
                MarketIntradayBarLineage.bar_id == MarketIntradayBar.id,
            )
            .join(
                RawFetchResult,
                RawFetchResult.id == MarketIntradayBarLineage.raw_result_id,
            )
            .join(
                SourceRegistry,
                SourceRegistry.id == MarketIntradayBarLineage.source_id,
            )
            .filter(MarketIntradayBar.stock_id == instrument.symbol)
            .filter(MarketIntradayBar.market == instrument.venue)
            .filter(MarketIntradayBar.provider == provider)
            .filter(MarketIntradayBar.interval == request.interval)
            .filter(MarketIntradayBar.bar_time >= request.start_at)
            .filter(MarketIntradayBar.bar_time <= request.end_at)
            .filter(RawFetchResult.fetched_at <= _utc(requested_at))
            .filter(MarketIntradayBarLineage.fetched_at <= _utc(requested_at))
            .filter(MarketIntradayBarLineage.received_at <= _utc(requested_at))
        )
        if before is not None:
            before_time, before_id = before
            query = query.filter(
                or_(
                    MarketIntradayBar.bar_time < before_time,
                    and_(
                        MarketIntradayBar.bar_time == before_time,
                        MarketIntradayBar.id < before_id,
                    ),
                )
            )
        page = query.order_by(MarketIntradayBar.bar_time.desc(), MarketIntradayBar.id.desc()).limit(limit)
        return history_rows(page, region="US", start=request.start_at, end=request.end_at, anchor=MarketIntradayBar.bar_time,
                            slots=[(0, MarketIntradayBar), (1, MarketIntradayBarLineage)])

    def read_bar_candidates(self, requirement: DataRequirementV2) -> BarCandidateBatch:
        if not isinstance(requirement.target, InstrumentTarget) or not isinstance(requirement.request, BarCapabilityRequest) or requirement.request.capability_id != "intraday.bars" or requirement.target.instrument.market is not Market.US:
            raise ValueError("US intraday repository capability mismatch")
        request = requirement.request
        instrument = requirement.target.instrument
        eligible_descriptors = tuple(
            descriptor
            for descriptor in self._descriptors.values()
            if _descriptor_applies(
                descriptor,
                instrument_type=instrument.instrument_type,
                venue=instrument.venue,
                interval=request.interval,
            )
        )
        base = (
            self._db.query(MarketIntradayBar)
            .filter(MarketIntradayBar.stock_id == requirement.target.instrument.symbol)
            .filter(MarketIntradayBar.market == requirement.target.instrument.venue)
            .filter(MarketIntradayBar.interval == request.interval)
            .filter(MarketIntradayBar.bar_time >= request.start_at)
            .filter(MarketIntradayBar.bar_time <= request.end_at)
        )
        legacy_row_exists = (
            base.outerjoin(
                MarketIntradayBarLineage,
                MarketIntradayBarLineage.bar_id == MarketIntradayBar.id,
            )
            .filter(MarketIntradayBarLineage.id.is_(None))
            .with_entities(MarketIntradayBar.id)
            .first()
            is not None
        )
        row_budget = min(
            requirement.bounds.max_rows,
            request.max_bars * max(len(eligible_descriptors), 1),
        )

        rows = []
        seen_storage_row_ids: set[int] = set()

        def extend_unique(batch) -> int:
            added = 0
            for item in batch:
                storage_row_id = int(item[0].id)
                if storage_row_id in seen_storage_row_ids:
                    continue
                seen_storage_row_ids.add(storage_row_id)
                rows.append(item)
                added += 1
            return added

        read_by_provider: dict[str, int] = {}
        cursor_by_provider: dict[str, tuple[datetime, int]] = {}
        exhausted_providers: set[str] = set()
        for descriptor, budget in zip(
            eligible_descriptors,
            _fair_budgets(row_budget, len(eligible_descriptors)),
        ):
            current = self._read_provider_rows(
                instrument=instrument,
                request=request,
                provider=descriptor.provider_key,
                limit=budget,
                requested_at=requirement.requested_at,
            )
            read_by_provider[descriptor.provider_key] = extend_unique(current)
            if len(current) < budget:
                exhausted_providers.add(descriptor.provider_key)
            if current:
                boundary = current[-1][0]
                cursor_by_provider[descriptor.provider_key] = (
                    boundary.bar_time,
                    boundary.id,
                )
        remaining_budget = row_budget - len(rows)
        if remaining_budget > 0:
            for descriptor in eligible_descriptors:
                if descriptor.provider_key in exhausted_providers:
                    continue
                already_read = read_by_provider.get(descriptor.provider_key, 0)
                extra_limit = min(
                    remaining_budget,
                    max(0, request.max_bars - already_read),
                )
                extra = self._read_provider_rows(
                    instrument=instrument,
                    request=request,
                    provider=descriptor.provider_key,
                    limit=extra_limit,
                    requested_at=requirement.requested_at,
                    before=cursor_by_provider.get(descriptor.provider_key),
                )
                added = extend_unique(extra)
                read_by_provider[descriptor.provider_key] = already_read + added
                remaining_budget -= added
                if remaining_budget <= 0:
                    break
        if len(rows) > requirement.bounds.max_rows:
            raise ValueError("US intraday repository read exceeded bounds.max_rows")
        by_source: dict[tuple[str, str], list[BarObservation]] = defaultdict(list)
        priorities: dict[tuple[str, str], int] = {}
        provider_timeframes: dict[tuple[str, str], str | None] = {}
        rejections: list[CandidateRowRejection] = []
        minute_bucket_counts: dict[tuple[str, datetime], int] = defaultdict(int)
        for row, _lineage, _raw, _source in rows:
            minute_bucket_counts[
                (
                    row.provider,
                    _utc(row.bar_time).replace(second=0, microsecond=0),
                )
            ] += 1
        duplicate_minute_bucket_exists = any(
            count > 1 for count in minute_bucket_counts.values()
        )
        noncanonical_minute_identity_exists = False
        for row, lineage, raw, source in rows:
            identity = (row.provider, row.source)
            if len(by_source[identity]) >= request.max_bars:
                continue
            descriptor = self._descriptors.get(row.provider)
            identity_invalid = (
                row.stock_id != instrument.symbol
                or row.symbol != instrument.symbol
                or row.market != instrument.venue
            )
            applicability_invalid = descriptor is None or not _descriptor_applies(
                descriptor,
                instrument_type=instrument.instrument_type,
                venue=instrument.venue,
                interval=request.interval,
            )
            if identity_invalid:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=lineage.raw_result_id, event_date=_utc(row.bar_time).date(), reason_code="US_INTRADAY_INSTRUMENT_IDENTITY_MISMATCH"))
                continue
            if applicability_invalid or lineage.source_interval != row.interval:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=lineage.raw_result_id, event_date=_utc(row.bar_time).date(), reason_code="US_INTRADAY_DESCRIPTOR_APPLICABILITY_MISMATCH"))
                continue
            assert descriptor is not None
            invalid = (
                source.source_name != row.source
                or lineage.provider != row.provider
                or lineage.source != row.source
                or raw.source_id != source.id
                or raw.parser_version is None
                or not (lineage.raw_contract_version == raw.parser_version or lineage.raw_contract_version.startswith(f"{raw.parser_version}+"))
                or raw.content_hash is None
            )
            if invalid:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=lineage.raw_result_id, event_date=_utc(row.bar_time).date(), reason_code="US_INTRADAY_LINEAGE_IDENTITY_MISMATCH"))
                continue
            missing = tuple(name for name in ("open_price", "high_price", "low_price", "close_price") if getattr(row, name) is None)
            if missing:
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=raw.id, event_date=_utc(row.bar_time).date(), reason_code="MISSING_REQUIRED_OHLC", missing_fields=missing))
                continue
            start_at = _utc(row.bar_time)
            if row.interval == "1m" and start_at != start_at.replace(
                second=0,
                microsecond=0,
            ):
                noncanonical_minute_identity_exists = True
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=raw.id,
                        event_date=start_at.date(),
                        reason_code="NON_CANONICAL_MINUTE_IDENTITY",
                    )
                )
                continue
            try:
                canonical_volume = (
                    None
                    if instrument.instrument_type is InstrumentType.INDEX
                    else Quantity(
                        value=Decimal(row.trade_volume),
                        unit=QuantityUnit.SHARE,
                    )
                    if row.trade_volume is not None
                    else None
                )
                canonical_volume_status = (
                    "not_applicable"
                    if instrument.instrument_type is InstrumentType.INDEX
                    else row.volume_status
                    or (
                        "observed"
                        if row.trade_volume is not None
                        else "missing"
                    )
                )
                bar = BarObservation(
                    instrument=instrument,
                    lineage=SourceLineage(
                        provider=row.provider,
                        source=row.source,
                        authority=AuthorityClass(lineage.authority),
                        raw_contract_version=lineage.raw_contract_version,
                        event_at=_utc(lineage.event_at),
                        received_at=_utc(lineage.received_at),
                        fetched_at=_utc(lineage.fetched_at),
                        cache_hit=True,
                        observation_id=f"market_intraday_bar:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw.id}",
                        content_hash=raw.content_hash,
                    ),
                    interval=row.interval,
                    start_at=start_at,
                    end_at=start_at + _interval_delta(row.interval),
                    open_price=Decimal(str(row.open_price)),
                    high_price=Decimal(str(row.high_price)),
                    low_price=Decimal(str(row.low_price)),
                    close_price=Decimal(str(row.close_price)),
                    volume=canonical_volume,
                    volume_status=canonical_volume_status,
                    price_basis="raw",
                    turnover_value=Decimal(row.trade_value) if row.trade_value is not None else None,
                    turnover_currency="USD" if row.trade_value is not None else None,
                    finalization=BarFinalization(lineage.finalization),
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(CandidateRowRejection(provider=row.provider, source=row.source, storage_row_id=row.id, raw_result_id=raw.id, event_date=start_at.date(), reason_code="INVALID_CANONICAL_US_INTRADAY_BAR"))
                continue
            by_source[identity].append(bar)
            priorities[identity] = descriptor.priority
            provider_timeframes[identity] = lineage.provider_timeframe
        candidates: list[BarSeriesCandidate] = []
        events: list[datetime] = []
        for identity, reverse_bars in by_source.items():
            bars = tuple(sorted(reverse_bars, key=lambda item: item.start_at))
            if not bars:
                continue
            event_at = bars[-1].lineage.event_at or bars[-1].end_at
            events.append(event_at)
            descriptor = self._descriptors[identity[0]]
            absent_slots = 0
            if (request.coverage and request.coverage.allow_verified_absent_slots
                    and identity[0] == "alpaca" and request.completed_only):
                end = (request.end_at + timedelta(microseconds=1)).replace(second=0, microsecond=0)
                expected = int((end - request.start_at).total_seconds() // 60)
                if expected > len(bars) and self.completed_minute_receipt(
                        symbol=instrument.symbol, bars=bars, start=request.start_at, end=end,
                        cutoff=requirement.requested_at):
                    absent_slots = expected - len(bars)
            candidates.append(
                BarSeriesCandidate(
                    bars=bars,
                    verified_absent_slots=absent_slots,
                    freshness=(
                        EvidenceFreshness.FRESH
                        if request.completed_only and request.acquisition_window == "dated"
                        and requirement.freshness.basis is FreshnessBasis.COMPLETED_SESSION_DATE
                        and request.end_at <= requirement.requested_at
                        and all(bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED} for bar in bars)
                        else _freshness(requirement, bars[-1].lineage, provider_timeframe=provider_timeframes.get(identity))
                    ),
                    provider_priority=priorities[identity],
                    session=us_session_for_timestamp(event_at),
                    limitations=tuple(
                        dict.fromkeys(
                            (
                                *descriptor.limitations,
                                *_provider_timeframe_limitations(
                                    provider_timeframes.get(identity), identity[0]
                                ),
                            )
                        )
                    ),
                )
            )
        candidates.sort(key=lambda item: item.provider_priority)
        limitations: list[str] = []
        if legacy_row_exists:
            limitations.append("US_INTRADAY_LEGACY_ROWS_WITHOUT_CANONICAL_LINEAGE_IGNORED")
        if noncanonical_minute_identity_exists:
            limitations.append("NON_CANONICAL_MINUTE_IDENTITY")
        if duplicate_minute_bucket_exists:
            limitations.append("DUPLICATE_MINUTE_BUCKET")
        if not eligible_descriptors:
            limitations.append("US_INTRADAY_DESCRIPTOR_APPLICABILITY_MISMATCH")
        if not candidates:
            limitations.append("US_INTRADAY_CANONICAL_CACHE_MISSING")
        return BarCandidateBatch(
            candidates=tuple(candidates[: requirement.bounds.max_candidates]),
            dataset_health=_dataset_health(
                requirement, dataset_id="us.intraday.bars", events=events,
                partial=bool(rejections) or legacy_row_exists,
                latest_freshness=(max(candidates, key=lambda item: item.bars[-1].end_at).freshness if candidates else None),
            ),
            rejections=tuple(rejections),
            limitations=tuple(limitations),
        )

    def read_volume_sessions(
        self,
        *,
        instrument: InstrumentKey,
        provider: str,
        source: str,
        current_trade_date: date,
        comparison_time: time,
        lookback_days: int = 35,
        max_sessions: int = 20,
    ) -> tuple[USIntradayVolumeSession, ...]:
        """Read bounded canonical volume aggregates for one Resolver-selected source."""

        if instrument.market is not Market.US:
            raise ValueError("US intraday volume sessions require market=US")
        if instrument.instrument_type is InstrumentType.INDEX:
            return ()
        if lookback_days < 1 or lookback_days > 35:
            raise ValueError("US intraday volume lookback must be between 1 and 35 days")
        if max_sessions < 1 or max_sessions > 20:
            raise ValueError("US intraday volume sessions must be between 1 and 20")
        descriptor = self._descriptors.get(provider)
        if descriptor is None or not _descriptor_applies(
            descriptor,
            instrument_type=instrument.instrument_type,
            venue=instrument.venue,
            interval="1m",
        ):
            raise ValueError("US intraday volume source is not descriptor-applicable")

        sessions: list[USIntradayVolumeSession] = []
        cursor = current_trade_date - timedelta(days=1)
        earliest = current_trade_date - timedelta(days=lookback_days)
        while cursor >= earliest and len(sessions) < max_sessions:
            if not is_us_trading_day(cursor):
                cursor -= timedelta(days=1)
                continue
            session_start = datetime.combine(
                cursor,
                time(9, 30),
                tzinfo=US_EASTERN,
            ).astimezone(timezone.utc)
            session_end = datetime.combine(
                cursor,
                us_session_close_time(cursor),
                tzinfo=US_EASTERN,
            ).astimezone(timezone.utc)
            cutoff_local = datetime.combine(
                cursor,
                min(comparison_time, us_session_close_time(cursor)),
                tzinfo=US_EASTERN,
            )
            cutoff = cutoff_local.astimezone(timezone.utc)
            total, cumulative = (
                self._db.query(
                    func.sum(MarketIntradayBar.trade_volume),
                    func.sum(
                        case(
                            (
                                MarketIntradayBar.bar_time <= cutoff,
                                MarketIntradayBar.trade_volume,
                            ),
                            else_=0,
                        )
                    ),
                )
                .join(
                    MarketIntradayBarLineage,
                    MarketIntradayBarLineage.bar_id == MarketIntradayBar.id,
                )
                .join(
                    RawFetchResult,
                    RawFetchResult.id == MarketIntradayBarLineage.raw_result_id,
                )
                .join(
                    SourceRegistry,
                    SourceRegistry.id == MarketIntradayBarLineage.source_id,
                )
                .filter(MarketIntradayBar.stock_id == instrument.symbol)
                .filter(MarketIntradayBar.symbol == instrument.symbol)
                .filter(MarketIntradayBar.market == instrument.venue)
                .filter(MarketIntradayBar.provider == provider)
                .filter(MarketIntradayBar.source == source)
                .filter(MarketIntradayBar.interval == "1m")
                .filter(MarketIntradayBar.bar_time >= session_start)
                .filter(MarketIntradayBar.bar_time < session_end)
                .filter(MarketIntradayBarLineage.provider == provider)
                .filter(MarketIntradayBarLineage.source == source)
                .filter(MarketIntradayBarLineage.source_interval == "1m")
                .filter(SourceRegistry.source_name == source)
                .filter(RawFetchResult.source_id == SourceRegistry.id)
                .filter(RawFetchResult.parser_version.is_not(None))
                .filter(RawFetchResult.content_hash.is_not(None))
                .filter(
                    or_(
                        MarketIntradayBarLineage.raw_contract_version
                        == RawFetchResult.parser_version,
                        MarketIntradayBarLineage.raw_contract_version.startswith(
                            RawFetchResult.parser_version + "+"
                        ),
                    )
                )
                .one()
            )
            if total is not None and int(total) > 0:
                sessions.append(
                    USIntradayVolumeSession(
                        trade_date=cursor,
                        provider=provider,
                        source=source,
                        cumulative_volume=int(cumulative or 0),
                        total_volume=int(total),
                    )
                )
            cursor -= timedelta(days=1)
        return tuple(reversed(sessions))


__all__ = [
    "USIntradayBarRepository",
    "USIntradayVolumeSession",
    "USQuoteRepository",
]
