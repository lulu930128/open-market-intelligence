"""Read persisted public Taiwan quote candidates without provider I/O."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from collections.abc import Iterable

from sqlalchemy import and_, func, inspect, or_
from sqlalchemy.orm import Session, load_only, defer

from app.db.models import (
    RawFetchResult,
    SourceRegistry,
    TaiwanStockQuoteSnapshot,
)
from app.market.trading_calendar import TAIWAN_TZ, TAIWAN_SESSION_CLOSE_TIME, TAIWAN_CLOSE_RESOLUTION_TIME
from app.market.trading_calendar import taiwan_market_session, taiwan_presentation_session
from app.market.tw_current_market_repository import current_market_schema, read_breadth_price_states, summary_read_scope
from app.market.tw_instrument import taiwan_instrument_read_scope
from app.market.tw_realtime_capabilities import (
    TW_QUOTE_SNAPSHOT_CAPABILITY_ID,
    TW_REALTIME_SOURCE_BINDINGS,
    quote_source_binding,
)
from app.market_data.contracts import (
    InstrumentKey,
    BreadthPriceState,
    InstrumentType,
    Market,
    MarketSession,
    ObservationState,
    Quantity,
    QuantityUnit,
    QuoteObservation,
    SessionPriceLimits,
    SourceLineage,
    TradeObservationState,
)


@dataclass(frozen=True, slots=True)
class PersistedPublicQuoteRead:
    observation: QuoteObservation | None = None
    provider: str | None = None
    source: str | None = None
    provider_priority: int = 100
    storage_row_id: int | None = None
    raw_result_id: int | None = None
    market_session: MarketSession | None = None
    confirmed_at: datetime | None = None
    rows_examined: int = 0
    limitations: tuple[str, ...] = ()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_taiwan(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=TAIWAN_TZ)
    return value.astimezone(TAIWAN_TZ)


def _price(value: float | int | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _quantity_from_lots(value: int | None) -> Quantity | None:
    if value is None:
        return None
    lots = Decimal(value)
    return Quantity(
        value=lots * Decimal(1000),
        unit=QuantityUnit.SHARE,
        original_value=lots,
        original_unit=QuantityUnit.BOARD_LOT,
        scale=Decimal(1000),
    )


def _preload_quote_replay_texts(db: Session, receipts: Iterable[tuple[str, RawFetchResult | None]]) -> None:
    """Hydrate the deferred text for selected quote decoders once per distinct receipt."""
    ids = sorted({raw.id for provider, raw in receipts
                  if provider in {"twse_mis", "fugle_marketdata"} and raw is not None
                  and "raw_text" in inspect(raw).unloaded})
    for offset in range(0, len(ids), 400):
        db.query(RawFetchResult).options(load_only(RawFetchResult.id, RawFetchResult.raw_text)).filter(
            RawFetchResult.id.in_(ids[offset:offset + 400])
        ).all()


class TaiwanPublicQuoteRepository:
    def __init__(self, db: Session) -> None:
        self._db = db
        self._session_close_batch: dict[str, tuple[PersistedPublicQuoteRead, ...]] | None = None
        self._quote_rows_batch: dict[str, list[TaiwanStockQuoteSnapshot]] | None = None
        self._lineage_batch: dict[int, tuple | None] = {}
        self._price_states_batch: dict[str, dict] = {}

    def session_evidence_revision(self, instrument, trade_date, requested_at):
        """Version the visible quote/receipt links without decoding payloads on a cache hit."""
        from hashlib import sha256
        model = TaiwanStockQuoteSnapshot
        rows = self._db.query(model.id, model.raw_result_id, model.received_at).join(
            RawFetchResult, RawFetchResult.id == model.raw_result_id,
        ).filter(
            RawFetchResult.fetched_at <= _as_utc(requested_at),
            model.stock_id == instrument.symbol, model.market == instrument.venue, model.trade_date == trade_date,
            model.received_at <= _as_utc(requested_at),
            model.quote_time <= _as_taiwan(requested_at),
        ).order_by(model.id)
        # Keep the original UTC receipt representation stable across DB drivers.
        visible = [(pk, raw, _as_utc(stamp).replace(tzinfo=None)) for pk, raw, stamp in rows]
        return sha256(repr(visible).encode()).hexdigest()

    def confirmed_board_lot_close(self, instrument, *, trade_date, requested_at):
        """Corroborating close *total* only. An earlier print keeps its real event time."""
        from hashlib import sha256
        from app.market.providers.fugle_http import BASE_URL
        from app.market.providers.fugle_realtime import confirmed_board_lot_total
        from app.market.tw_realtime_capabilities import FUGLE_PROVIDER, FUGLE_HTTP_QUOTE_SOURCE
        model = TaiwanStockQuoteSnapshot
        cutoff = datetime.combine(trade_date, TAIWAN_CLOSE_RESOLUTION_TIME, TAIWAN_TZ)
        if requested_at < cutoff:
            return None
        found = (self._db.query(model, RawFetchResult, SourceRegistry)
            .join(RawFetchResult, RawFetchResult.id == model.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
            .filter(model.provider == FUGLE_PROVIDER, model.source == FUGLE_HTTP_QUOTE_SOURCE,
                    model.market == instrument.venue, model.stock_id == instrument.symbol,
                    model.source_id == SourceRegistry.id, model.trade_date == trade_date,
                    model.quote_time <= _as_taiwan(requested_at),
                    model.received_at.between(_as_utc(cutoff), _as_utc(requested_at)),
                    RawFetchResult.fetched_at.between(_as_utc(cutoff), _as_utc(requested_at)))
            .order_by(model.received_at.desc(), model.id.desc()).first())
        if not found:
            return None
        row, raw, source = found
        if (raw.status_code != 200 or raw.error_message or not raw.raw_text
                or raw.url != f"{BASE_URL}/quote/{instrument.symbol}" or row.source_url != raw.url
                or _as_utc(raw.fetched_at) != _as_utc(row.received_at)
                or sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash):
            return None
        try:
            proof = confirmed_board_lot_total(json.loads(raw.raw_text), instrument=instrument,
                trade_date=trade_date, received_at=_as_utc(row.received_at))
            if proof is None:
                return None
            stamp, price, lots = proof
            read = self._decode_row(instrument, row, joined_lineage=(raw, source), lineage_preloaded=True)
            quote = read.observation
            if (quote is None or quote.trade_state is not TradeObservationState.TRADE_OBSERVED
                    or quote.lineage.event_at != stamp or quote.last_trade_price != price
                    or row.total_volume_lots != lots or quote.cumulative_event_at != stamp
                    or not quote.cumulative_quantity or quote.cumulative_quantity.unit is not QuantityUnit.SHARE
                    or quote.cumulative_quantity.value != lots * 1000):
                return None
            return read
        except (ValueError, AttributeError, TypeError, OverflowError):
            return None

    def load_opening_quote_evidence(
        self, instrument: InstrumentKey, *, trade_date: date, requested_at: datetime,
    ) -> tuple[QuoteObservation, ...]:
        """Bounded historical prefix proof; reuse canonical lineage decoding.

        Keep the earliest positive cumulative observation as a contradiction
        guard, alongside the latest zero observations. No latest-price fallback.
        """
        if instrument.market is not Market.TW or instrument.instrument_type not in {
            InstrumentType.STOCK, InstrumentType.ETF,
        }:
            return ()
        model = TaiwanStockQuoteSnapshot
        with self._db.no_autoflush:
            visible = (self._db.query(model, RawFetchResult, SourceRegistry)
                .options(defer(model.raw_payload_json), defer(model.bid_levels_json), defer(model.ask_levels_json),
                    load_only(RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
                        RawFetchResult.content_hash, RawFetchResult.parser_version))
                .join(RawFetchResult, model.raw_result_id == RawFetchResult.id)
                .join(SourceRegistry, model.source_id == SourceRegistry.id)
                .filter(model.stock_id == instrument.symbol, model.market == instrument.venue,
                        model.trade_date == trade_date,
                        model.quote_time <= _as_taiwan(requested_at),
                        model.received_at <= _as_utc(requested_at),
                        RawFetchResult.fetched_at <= _as_utc(requested_at)))
            rows = visible.filter(model.total_volume_lots == 0).order_by(model.quote_time.desc(), model.id.desc()).limit(8).all()
            positives = visible.filter(model.total_volume_lots > 0).order_by(model.quote_time.asc(), model.id.asc()).limit(32).all()
            qualified_positive = None
            for row, raw, source in positives:
                read = self._decode_row(instrument, row, joined_lineage=(raw, source), lineage_preloaded=True)
                observation = read.observation
                quantity = observation.cumulative_quantity if observation is not None else None
                event = (observation.cumulative_event_at or observation.lineage.event_at) if observation else None
                if (quantity is not None and quantity.unit is QuantityUnit.SHARE and quantity.value > 0
                    and event is not None and _as_taiwan(event).date() == trade_date
                    and event <= requested_at):
                    qualified_positive = read.observation
                    break
            # Exhausted or malformed positive evidence cannot prove an empty
            # opening. Never let LIMIT-before-decode hide a known contradiction.
            if positives and qualified_positive is None:
                return ()
            # A later HTTP receipt may carry the exchange's first execution
            # time even when the earliest positive quote was a price-only feed.
            opening_rows = visible.filter(model.provider == "fugle_marketdata").order_by(
                model.received_at, model.id).all()
            # Only hydrate the distinct receipts that this instrument actually
            # retained. Most sparse sessions have no matching Fugle quote.
            receipt_ids = sorted({raw.id for _, raw, _ in opening_rows})
            for offset in range(0, len(receipt_ids), 500):
                self._db.query(RawFetchResult).options(load_only(
                    RawFetchResult.id, RawFetchResult.content_hash, RawFetchResult.parser_version,
                    RawFetchResult.raw_text)).filter(RawFetchResult.id.in_(receipt_ids[offset:offset + 500])).all()
            opening = tuple(read.observation for row, raw, source in opening_rows
                if (read := self._decode_row(instrument, row, joined_lineage=(raw, source),
                    lineage_preloaded=True)).observation is not None
            )
            zero_observations = tuple(read.observation for row, raw, source in rows
                if (read := self._decode_row(instrument, row,
                    joined_lineage=(raw, source), lineage_preloaded=True)).observation is not None)
            evidence = zero_observations + ((qualified_positive,) if qualified_positive is not None else ()) + opening
            return tuple({q.lineage.observation_id: q for q in evidence}.values())

    def preload_quote_candidates(
        self, instruments: tuple[InstrumentKey, ...], *, requested_at: datetime,
    ) -> None:
        """Load latest observations, last actual trades and lineage in bounded SQL.

        Per-source and actual-trade roles are bounded separately so no-trade
        receipts cannot erase a prior trade. The normal decoder and Gateway
        retain ownership of qualification, freshness and provider selection.
        """
        if len(instruments) > 100:
            raise ValueError("quote batch exceeds 100 instruments")
        self._quote_rows_batch = {item.symbol: [] for item in instruments}
        if not instruments:
            return
        model = TaiwanStockQuoteSnapshot
        bindings = sorted((binding for binding in TW_REALTIME_SOURCE_BINDINGS
                           if binding.descriptor.capability_id == TW_QUOTE_SNAPSHOT_CAPABILITY_ID),
                          key=lambda binding: binding.descriptor.priority)
        visible = self._db.query(model.id.label("id"), model.stock_id, model.market,
            model.provider, model.source, model.trade_date, model.last_price,
            func.row_number().over(
                partition_by=(model.stock_id, model.market, model.provider, model.source),
                order_by=(model.quote_time.desc(), model.id.desc()),
            ).label("source_rank"),
            func.row_number().over(
                partition_by=(model.stock_id, model.market),
                order_by=(model.quote_time.desc(), model.id.desc()),
            ).label("global_rank"),
        ).outerjoin(RawFetchResult, RawFetchResult.id == model.raw_result_id).filter(
            model.stock_id.in_([item.symbol for item in instruments]),
            or_(model.received_at.is_(None), model.received_at <= _as_utc(requested_at)),
            or_(RawFetchResult.id.is_(None), RawFetchResult.fetched_at <= _as_utc(requested_at)),
        ).subquery()
        registered = or_(*(and_(visible.c.provider == b.descriptor.provider_key,
                               visible.c.source == b.source) for b in bindings))
        latest = self._db.query(visible).filter(
            or_(and_(visible.c.source_rank == 1, registered), visible.c.global_rank <= 8),
        ).cte()
        actual = self._db.query(model.id.label("id"),
            func.row_number().over(
                partition_by=(model.stock_id, model.market, model.provider, model.source),
                order_by=(model.quote_time.desc(), model.id.desc()),
            ).label("ordinal"),
        ).join(latest, and_(model.stock_id == latest.c.stock_id, model.market == latest.c.market,
            model.provider == latest.c.provider, model.source == latest.c.source,
            model.trade_date == latest.c.trade_date, latest.c.source_rank == 1, latest.c.last_price.is_(None),
        )).outerjoin(RawFetchResult, RawFetchResult.id == model.raw_result_id).filter(
            model.trade_state == TradeObservationState.TRADE_OBSERVED.value, model.last_price.isnot(None),
            or_(model.received_at.is_(None), model.received_at <= _as_utc(requested_at)),
            or_(RawFetchResult.id.is_(None), RawFetchResult.fetched_at <= _as_utc(requested_at)),
        ).subquery()
        ids = self._db.query(latest.c.id).union(self._db.query(actual.c.id).filter(actual.c.ordinal == 1))
        rows = self._db.query(model, RawFetchResult, SourceRegistry).options(
            defer(model.raw_payload_json), defer(model.bid_levels_json), defer(model.ask_levels_json), load_only(
            RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
            RawFetchResult.content_hash, RawFetchResult.parser_version,
        )).outerjoin(RawFetchResult, RawFetchResult.id == model.raw_result_id).outerjoin(
            SourceRegistry, SourceRegistry.id == model.source_id,
        ).filter(model.id.in_(ids)).order_by(model.quote_time.desc(), model.id.desc()).all()
        by_symbol: dict[str, list] = {item.symbol: [] for item in instruments}
        venues = {item.symbol: item.venue for item in instruments}
        for row, raw, source in rows:
            if row.market == venues[row.stock_id]:
                by_symbol[row.stock_id].append(row)
                self._lineage_batch[row.id] = (raw, source) if raw is not None and source is not None else None
        self._quote_rows_batch = by_symbol
        # Only these decoders replay the raw receipt. Hydrate the selected
        # observations and their latest status messages together, leaving
        # unselected history and unrelated provider payloads deferred.
        receipts = []
        for pool in by_symbol.values():
            selected, latest_rows = self._select_preloaded_quote_rows(pool, max_candidates=8)
            for row in (*selected, *latest_rows.values()):
                if lineage := self._lineage_batch[row.id]:
                    receipts.append((row.provider, lineage[0]))
        _preload_quote_replay_texts(self._db, receipts)
        for venue in sorted({item.venue for item in instruments}):
            self._price_states_batch.update(read_current_stock_price_states(
                self._db, venue=venue, requested_at=requested_at,
                symbols=tuple(item.symbol for item in instruments if item.venue == venue),
            ))

    @staticmethod
    def _select_preloaded_quote_rows(pool: list[TaiwanStockQuoteSnapshot], max_candidates: int) -> tuple[list, dict]:
        bindings = sorted((binding for binding in TW_REALTIME_SOURCE_BINDINGS
                           if binding.descriptor.capability_id == TW_QUOTE_SNAPSHOT_CAPABILITY_ID),
                          key=lambda binding: binding.descriptor.priority)
        selected: dict[int, TaiwanStockQuoteSnapshot] = {}
        latest_rows = {}
        for binding in bindings:
            row = next((row for row in pool if row.provider == binding.descriptor.provider_key
                        and row.source == binding.source), None)
            if row is None:
                continue
            latest_rows[(row.provider, row.source)] = row
            if row.last_price is None:
                row = next((actual for actual in pool if actual.provider == row.provider
                    and actual.source == row.source and actual.trade_date == row.trade_date
                    and actual.trade_state == TradeObservationState.TRADE_OBSERVED.value
                    and actual.last_price is not None), row)
            selected[row.id] = row
        if len(selected) < max_candidates:
            for row in pool[:max_candidates]:
                if (row.provider, row.source) not in latest_rows:
                    selected.setdefault(row.id, row)
                if len(selected) >= max_candidates:
                    break
        return (
            sorted(selected.values(), key=lambda row: (row.quote_time, row.id), reverse=True), latest_rows,
        )

    def _decode_row(
        self,
        instrument: InstrumentKey,
        row: TaiwanStockQuoteSnapshot,
        *,
        joined_lineage: tuple[RawFetchResult, SourceRegistry] | None = None,
        lineage_preloaded: bool = False,
    ) -> PersistedPublicQuoteRead:
        binding = quote_source_binding(
            provider=row.provider,
            source=row.source,
        )
        if binding is None:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_SOURCE_UNSUPPORTED",),
            )
        if row.source_id is None or row.raw_result_id is None:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_LINEAGE_MISSING",),
            )
        if any(
            value is None
            for value in (
                row.received_at,
                row.observation_state,
                row.market_session,
                row.trade_state,
                row.raw_contract_version,
            )
        ):
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_CANONICAL_STATE_MISSING",),
            )
        if self._quote_rows_batch is not None and row.id in self._lineage_batch:
            joined_lineage = self._lineage_batch[row.id]
            lineage_preloaded = True
        joined = joined_lineage if lineage_preloaded else (
            self._db.query(RawFetchResult, SourceRegistry)
            .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
            .filter(RawFetchResult.id == row.raw_result_id)
            .filter(SourceRegistry.id == row.source_id)
            .first()
        )
        if joined is None:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_LINEAGE_BROKEN",),
            )
        raw, source = joined
        if (
            source.source_name != binding.source
            or raw.source_id != source.id
            or row.source != source.source_name
            or row.provider != binding.descriptor.provider_key
            or row.raw_contract_version != binding.parser_version
            or raw.parser_version != binding.parser_version
        ):
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_SOURCE_IDENTITY_MISMATCH",),
            )
        if raw.content_hash is None:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_CONTENT_HASH_MISSING",),
            )
        try:
            state = ObservationState(str(row.observation_state))
            session = MarketSession(str(row.market_session))
            trade_state = TradeObservationState(str(row.trade_state))
        except ValueError:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_CANONICAL_ENUM_INVALID",),
            )
        if trade_state is TradeObservationState.TRADE_OBSERVED and row.last_price is None:
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_ACTUAL_TRADE_PRICE_MISSING",),
            )
        if (
            trade_state is not TradeObservationState.TRADE_OBSERVED
            and row.last_price is not None
        ):
            return PersistedPublicQuoteRead(
                provider=row.provider,
                source=row.source,
                provider_priority=binding.descriptor.priority,
                storage_row_id=row.id,
                raw_result_id=row.raw_result_id,
                rows_examined=1,
                limitations=("PUBLIC_QUOTE_TRADE_STATE_CONFLICT",),
            )
        cumulative = {"cumulative_quantity": _quantity_from_lots(row.total_volume_lots)}
        if row.provider == "fugle_marketdata":
            from app.market.providers.fugle_realtime import fugle_cumulative_fields, _validate_stock_payload_identity
            cumulative = {}
            try:
                payload = json.loads(raw.raw_text or "")
                data = payload.get("data", payload) if isinstance(payload, dict) else {}
                _validate_stock_payload_identity(data, instrument)
                payload_date = (date.fromisoformat(data["date"]) if isinstance(data.get("date"), str)
                    else _as_taiwan(row.quote_time).date())
                if data.get("symbol") == instrument.symbol and payload_date == row.trade_date:
                    cumulative = fugle_cumulative_fields(data, trade_date=row.trade_date, received_at=_as_utc(row.received_at))
                    if trade_state is TradeObservationState.UNKNOWN and row.last_price is None:
                        from hashlib import sha256
                        opened = cumulative.get("first_trade_at")
                        cumulative = ({"first_trade_at": opened} if opened == _as_taiwan(row.quote_time)
                            and sha256(raw.raw_text.encode("utf-8")).hexdigest() == raw.content_hash else {})
            except (ValueError, TypeError, AttributeError):
                pass  # Missing totals do not invalidate the independent price observation.
        price_limits = None
        if row.provider == "twse_mis":
            from app.market.providers.tw_public_quote import parse_twse_mis_quote_payload, quote_observation_from_twse_mis
            try:
                message = parse_twse_mis_quote_payload(raw.raw_text, target_symbol=instrument.symbol)
                parsed = quote_observation_from_twse_mis(instrument=instrument, message=message,
                    session=MarketSession(row.market_session), received_at=_as_utc(row.received_at),
                    fetched_at=_as_utc(raw.fetched_at), content_hash=raw.content_hash)
                if parsed.trade_date == row.trade_date and parsed.price_limits is not None:
                    limit_lineage = parsed.price_limits.lineage.model_copy(update={
                        "cache_hit": True, "raw_receipt_id": f"raw_fetch_result:{raw.id}",
                        "observation_id": f"taiwan_stock_quote_snapshot:{row.id}"})
                    price_limits = parsed.price_limits.model_copy(update={"lineage": limit_lineage})
            except (ValueError, TypeError):
                pass  # Independent limit evidence remains unknown; price truth is unchanged.
        quote = QuoteObservation(
            instrument=instrument,
            lineage=SourceLineage(
                provider=row.provider,
                source=source.source_name,
                authority=binding.descriptor.authority,
                raw_contract_version=(
                    row.raw_contract_version
                    or raw.parser_version
                    or source.parser_type
                ),
                event_at=_as_taiwan(row.quote_time),
                received_at=_as_utc(row.received_at),
                fetched_at=_as_utc(raw.fetched_at),
                cache_hit=True,
                observation_id=f"taiwan_stock_quote_snapshot:{row.id}",
                raw_receipt_id=f"raw_fetch_result:{raw.id}",
                content_hash=raw.content_hash,
            ),
            trade_date=row.trade_date,
            currency="TWD",
            state=state,
            trade_state=trade_state,
            last_trade_price=_price(row.last_price),
            last_trade_quantity=_quantity_from_lots(
                row.last_trade_volume_lots
            ),
            **cumulative,
            open_price=_price(row.open_price),
            high_price=_price(row.high_price),
            low_price=_price(row.low_price),
            previous_close=_price(row.previous_close),
            price_limits=price_limits,
        )
        return PersistedPublicQuoteRead(
            observation=quote,
            provider=row.provider,
            source=row.source,
            provider_priority=binding.descriptor.priority,
            storage_row_id=row.id,
            raw_result_id=raw.id,
            market_session=session,
            # Only the observation receipt confirms its price. Raw fetch time
            # can belong to a later cache/fallback attempt, not a new trade receipt.
            confirmed_at=_as_utc(row.received_at),
            rows_examined=1,
        )

    @staticmethod
    def _session_close_storage_predicates(trade_date: date) -> tuple:
        close_at = datetime.combine(trade_date, TAIWAN_SESSION_CLOSE_TIME, tzinfo=TAIWAN_TZ)
        confirmed_at = datetime.combine(trade_date, TAIWAN_CLOSE_RESOLUTION_TIME, tzinfo=TAIWAN_TZ)
        return (
            TaiwanStockQuoteSnapshot.quote_time >= close_at,
            TaiwanStockQuoteSnapshot.quote_time <= confirmed_at,
            TaiwanStockQuoteSnapshot.received_at >= _as_utc(confirmed_at),
        )

    def preload_session_close_candidates(
        self, instruments: tuple[InstrumentKey, ...], *, requested_at: datetime,
    ) -> None:
        """Request-local, bounded batch; the existing candidate reader still qualifies closes."""
        if len(instruments) > 5000:
            raise ValueError("session-close batch exceeds ordinary-universe bound")
        expected = taiwan_presentation_session(requested_at)["trade_date"]
        collected: dict[str, list[PersistedPublicQuoteRead]] = {item.symbol: [] for item in instruments}
        for offset in range(0, len(instruments), 400):
            chunk = {item.symbol: item for item in instruments[offset:offset + 400]}
            # Latest actual closeout per source. Role qualification precedes the
            # window bound, so a later no-trade receipt cannot erase the close.
            ranked = self._db.query(
                TaiwanStockQuoteSnapshot.id.label("id"),
                func.row_number().over(
                    partition_by=(TaiwanStockQuoteSnapshot.stock_id, TaiwanStockQuoteSnapshot.market,
                                  TaiwanStockQuoteSnapshot.provider, TaiwanStockQuoteSnapshot.source),
                    order_by=(TaiwanStockQuoteSnapshot.quote_time.desc(), TaiwanStockQuoteSnapshot.id.desc()),
                ).label("ordinal"),
            ).outerjoin(RawFetchResult, RawFetchResult.id == TaiwanStockQuoteSnapshot.raw_result_id).filter(
                TaiwanStockQuoteSnapshot.stock_id.in_(chunk),
                or_(*(and_(TaiwanStockQuoteSnapshot.provider == binding.descriptor.provider_key,
                           TaiwanStockQuoteSnapshot.source == binding.source)
                      for binding in TW_REALTIME_SOURCE_BINDINGS
                      if binding.descriptor.capability_id == TW_QUOTE_SNAPSHOT_CAPABILITY_ID)),
                TaiwanStockQuoteSnapshot.trade_date == expected,
                *self._session_close_storage_predicates(expected),
                TaiwanStockQuoteSnapshot.market_session.in_(("closing_auction", "close_resolution", "post_close")),
                TaiwanStockQuoteSnapshot.trade_state == TradeObservationState.TRADE_OBSERVED.value,
                TaiwanStockQuoteSnapshot.last_price.isnot(None),
                TaiwanStockQuoteSnapshot.received_at <= _as_utc(requested_at),
                RawFetchResult.fetched_at <= _as_utc(requested_at),
            ).subquery()
            rows = self._db.query(TaiwanStockQuoteSnapshot, RawFetchResult, SourceRegistry).options(
                defer(TaiwanStockQuoteSnapshot.raw_payload_json),
                defer(TaiwanStockQuoteSnapshot.bid_levels_json), defer(TaiwanStockQuoteSnapshot.ask_levels_json),
                load_only(RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
                          RawFetchResult.content_hash, RawFetchResult.parser_version),
            ).join(
                ranked, ranked.c.id == TaiwanStockQuoteSnapshot.id,
            ).outerjoin(RawFetchResult, RawFetchResult.id == TaiwanStockQuoteSnapshot.raw_result_id).outerjoin(
                SourceRegistry, SourceRegistry.id == TaiwanStockQuoteSnapshot.source_id,
            ).filter(ranked.c.ordinal == 1).all()
            _preload_quote_replay_texts(self._db, (
                (row.provider, raw) for row, raw, source in rows
                if source is not None and row.market == chunk[row.stock_id].venue
            ))
            for row, raw, source in rows:
                instrument = chunk[row.stock_id]
                if row.market != instrument.venue:
                    continue
                collected[row.stock_id].append(self._decode_row(
                    instrument, row, joined_lineage=(raw, source) if raw is not None and source is not None else None,
                    lineage_preloaded=True,
                ))
        for venue in sorted({item.venue for item in instruments}):
            venue_instruments = [item for item in instruments if item.venue == venue]
            price_states = read_breadth_price_states(self._db, venue=venue,
                requested_at=requested_at, trade_date=expected,
                symbols=tuple(item.symbol for item in venue_instruments))
            for instrument in venue_instruments:
                collected[instrument.symbol] = self._merge_price_state(
                    instrument, collected[instrument.symbol], price_states.get(instrument.symbol),
                    trade_date=expected, allowed_sessions=(MarketSession.CLOSING_AUCTION, MarketSession.CLOSE_RESOLUTION, MarketSession.POST_CLOSE),
                )
        self._session_close_batch = {
            symbol: tuple(sorted(reads, key=lambda item: (
                -(item.observation.lineage.event_at.timestamp() if item.observation and item.observation.lineage.event_at else 0),
                item.provider_priority,
            ))[:8]) for symbol, reads in collected.items()
        }

    @staticmethod
    def _merge_price_state(instrument: InstrumentKey, reads: list[PersistedPublicQuoteRead], state: dict | None, *, trade_date: date | None = None, allowed_sessions: tuple[MarketSession, ...] | None = None) -> list[PersistedPublicQuoteRead]:
        if state is not None:
            state = BreadthPriceState.model_validate(state)
            if ((trade_date is not None and state.trade_date != trade_date)
                or (allowed_sessions and taiwan_market_session(state.price_as_of) not in allowed_sessions)):
                state = None
        if state is not None:
            existing = next((item for item in reads if item.provider == state.lineage.provider), None)
            limits = None
            if state.published_bounds and state.published_bounds_at:
                limits = SessionPriceLimits(**state.published_bounds.model_dump(), trade_date=state.trade_date,
                    lineage=state.lineage.model_copy(update={"event_at": state.published_bounds_at}))
            original = existing.observation if existing else None
            if original and original.trade_date == state.trade_date and original.price_limits:
                if limits is None or (original.price_limits.lineage.received_at and limits.lineage.received_at
                                      and original.price_limits.lineage.received_at > limits.lineage.received_at):
                    limits = original.price_limits
            if existing is None or existing.observation is None or (
                existing.observation.last_trade_price is None
                or existing.observation.lineage.event_at < state.price_as_of
                or (existing.observation.lineage.event_at == state.price_as_of
                    and not state.current_price_verified)
            ):
                quote = QuoteObservation(
                    instrument=instrument, lineage=state.lineage.model_copy(update={
                        "cache_hit": True,
                        "observation_id": state.lineage.observation_id
                        or f"{state.lineage.raw_receipt_id}:stock:{instrument.symbol}",
                    }),
                    latest_observation_lineage=(
                        existing.observation.latest_observation_lineage or existing.observation.lineage
                        if existing is not None and existing.observation is not None
                        and existing.observation.trade_date == state.trade_date
                        and (existing.observation.latest_observation_lineage or existing.observation.lineage).event_at >= state.price_as_of
                        else None
                    ),
                    trade_date=state.trade_date, currency="TWD",
                    state=ObservationState.AVAILABLE if state.current_price_verified else ObservationState.STALE,
                    trade_state=TradeObservationState.TRADE_OBSERVED,
                    last_trade_price=state.price,
                    open_price=state.open_price,
                    high_price=state.high_price,
                    low_price=state.low_price,
                    previous_close=state.previous_close,
                    price_limits=limits,
                    cumulative_quantity=_quantity_from_lots(state.cumulative_volume_lots),
                )
                reads = [item for item in reads if item.provider != state.lineage.provider]
                reads.append(PersistedPublicQuoteRead(
                    observation=quote, provider=quote.lineage.provider,
                    source=quote.lineage.source,
                    provider_priority=quote_source_binding(
                        provider=quote.lineage.provider, source="twse_mis_quote_depth",
                    ).descriptor.priority,
                    raw_result_id=int(quote.lineage.raw_receipt_id.split(":")[1]),
                    market_session=taiwan_market_session(state.price_as_of),
                    confirmed_at=quote.lineage.received_at,
                    limitations=("CURRENT_SESSION_LAST_ACTUAL_TRADE",) + (
                        () if state.current_price_verified else ("CURRENT_PRICE_UNVERIFIED",)
                    ),
                ))
            elif limits and original.trade_date == state.trade_date and original.price_limits != limits:
                reads = [replace(item, observation=original.model_copy(update={"price_limits": limits}))
                         if item is existing else item for item in reads]
        return reads

    def load_quote_candidates(
        self,
        instrument: InstrumentKey,
        *,
        max_candidates: int = 8,
        prefer_price_limits: bool = False,
        trade_date: date | None = None,
        allowed_sessions: tuple[MarketSession, ...] | None = None,
        requested_at: datetime | None = None,
    ) -> tuple[PersistedPublicQuoteRead, ...]:
        if instrument.market is not Market.TW:
            raise ValueError("Taiwan public quote repository requires market=TW")
        if instrument.venue not in {"TWSE", "TPEX"}:
            raise ValueError("Taiwan public quote venue must be TWSE or TPEX")
        if not 1 <= max_candidates <= 8:
            raise ValueError("public quote max_candidates must be between 1 and 8")
        if self._session_close_batch is not None:
            return self._session_close_batch.get(instrument.symbol, ())[:max_candidates]
        # Price and cumulative turnover are resolved separately from the same
        # persisted candidates. Share those immutable reads only within one
        # quote bundle, never across different cutoffs, sessions, or roles.
        cache = _quote_depth_reads.get() if requested_at is not None and self._quote_rows_batch is None else None
        if cache is not None:
            candidate_key = ("candidates", self._db, instrument, requested_at, trade_date,
                             allowed_sessions, max_candidates, prefer_price_limits)
            if candidate_key in cache:
                return cache[candidate_key]
        if self._quote_rows_batch is not None:
            rows, latest_rows = self._select_preloaded_quote_rows(
                self._quote_rows_batch.get(instrument.symbol, []), max_candidates,
            )
        else:
            base_query = (
                self._db.query(TaiwanStockQuoteSnapshot)
                .filter(TaiwanStockQuoteSnapshot.stock_id == instrument.symbol)
                .filter(TaiwanStockQuoteSnapshot.market == instrument.venue)
            )
            if trade_date is not None:
                base_query = base_query.filter(
                    TaiwanStockQuoteSnapshot.trade_date == trade_date
                )
            if allowed_sessions:
                base_query = base_query.filter(
                    TaiwanStockQuoteSnapshot.market_session.in_(
                        tuple(session.value for session in allowed_sessions)
                    )
                )
            if requested_at is not None:
                # Visibility is a storage predicate, not a freshness override. A
                # later receipt must not hide the candidate visible at request time.
                base_query = base_query.outerjoin(
                    RawFetchResult, RawFetchResult.id == TaiwanStockQuoteSnapshot.raw_result_id,
                ).filter(
                    or_(TaiwanStockQuoteSnapshot.received_at.is_(None),
                        TaiwanStockQuoteSnapshot.received_at <= _as_utc(requested_at)),
                    or_(RawFetchResult.id.is_(None), RawFetchResult.fetched_at <= _as_utc(requested_at)),
                )
            if trade_date is not None and allowed_sessions and requested_at is not None:
                base_query = base_query.filter(*self._session_close_storage_predicates(trade_date))
            quote_bindings = sorted(
                (
                    binding
                    for binding in TW_REALTIME_SOURCE_BINDINGS
                    if binding.descriptor.capability_id
                    == TW_QUOTE_SNAPSHOT_CAPABILITY_ID
                ),
                key=lambda binding: binding.descriptor.priority,
            )
            rows_by_id: dict[int, TaiwanStockQuoteSnapshot] = {}
            latest_rows: dict[tuple[str, str], TaiwanStockQuoteSnapshot] = {}
            # Keep the indexed top-1 lookup per registered feed, but issue
            # them together. Ranking and the no-trade fallback stay below.
            latest_ids = [
                base_query.with_entities(TaiwanStockQuoteSnapshot.id).filter(
                    TaiwanStockQuoteSnapshot.provider
                    == binding.descriptor.provider_key
                )
                .filter(TaiwanStockQuoteSnapshot.source == binding.source)
                .order_by(
                    TaiwanStockQuoteSnapshot.quote_time.desc(),
                    TaiwanStockQuoteSnapshot.id.desc(),
                )
                .limit(1)
                .correlate(None).scalar_subquery()
                for binding in quote_bindings
            ]
            latest = self._db.query(TaiwanStockQuoteSnapshot).filter(
                or_(*(TaiwanStockQuoteSnapshot.id == key for key in latest_ids))
            ).all() if latest_ids else []
            for row in latest:
                latest_rows[(row.provider, row.source)] = row
                # A no-trade message is an observation, not a deletion of the
                # last actual trade. Query by role before applying the bound.
                if row.last_price is None:
                    actual = base_query.filter(
                        TaiwanStockQuoteSnapshot.provider == row.provider,
                        TaiwanStockQuoteSnapshot.source == row.source,
                        TaiwanStockQuoteSnapshot.trade_date == row.trade_date,
                        TaiwanStockQuoteSnapshot.trade_state == TradeObservationState.TRADE_OBSERVED.value,
                        TaiwanStockQuoteSnapshot.last_price.isnot(None),
                    ).order_by(TaiwanStockQuoteSnapshot.quote_time.desc(), TaiwanStockQuoteSnapshot.id.desc()).first()
                    if actual is not None:
                        row = actual
                rows_by_id[row.id] = row
                # Inspect at most one role-qualified row per registered source.
                # The outward candidate bound applies after semantic ranking.
            if len(rows_by_id) < max_candidates:
                fallback_rows = (
                    base_query.order_by(
                        TaiwanStockQuoteSnapshot.quote_time.desc(),
                        TaiwanStockQuoteSnapshot.id.desc(),
                    )
                    .limit(max_candidates)
                    .all()
                )
                for row in fallback_rows:
                    if (row.provider, row.source) in latest_rows:
                        continue
                    rows_by_id.setdefault(row.id, row)
                    if len(rows_by_id) >= max_candidates:
                        break
            rows = sorted(
                rows_by_id.values(),
                key=lambda row: (row.quote_time, row.id),
                reverse=True,
            )
        if not rows and requested_at is None:
            return (
                PersistedPublicQuoteRead(
                    limitations=("PUBLIC_QUOTE_CANDIDATE_MISSING",),
                ),
            )
        # Restrict the batch to the selected receipt keys. A source mismatch
        # must still yield the same broken-lineage result as a single lookup.
        lineage = None
        if self._quote_rows_batch is None:
            raw_ids = {r.raw_result_id for r in (*rows, *latest_rows.values()) if r.raw_result_id is not None}
            if len(raw_ids) > 1:
                lineage = {(raw.id, source.id): (raw, source) for raw, source in (
                    self._db.query(RawFetchResult, SourceRegistry)
                    .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                    .filter(RawFetchResult.id.in_(raw_ids))
                )}

        def decode(row):
            if lineage is None:
                return self._decode_row(instrument, row)
            return self._decode_row(instrument, row,
                                    joined_lineage=lineage.get((row.raw_result_id, row.source_id)),
                                    lineage_preloaded=True)

        reads: list[PersistedPublicQuoteRead] = []
        seen_sources: set[tuple[str, str]] = set()
        for row in rows:
            identity = (row.provider, row.source)
            if identity in seen_sources:
                continue
            seen_sources.add(identity)
            read = decode(row)
            latest_row = latest_rows.get(identity)
            if read.observation is not None and latest_row is not None and latest_row.id != row.id:
                latest_read = decode(latest_row)
                if latest_read.observation is not None:
                    original_volume = read.observation.cumulative_quantity
                    latest_volume = latest_read.observation.cumulative_quantity
                    volume_changed = (
                        original_volume is not None and latest_volume is not None
                        and original_volume.value != latest_volume.value
                    )
                    state = read.observation.state
                    if latest_read.observation.state is ObservationState.INDICATIVE:
                        state = ObservationState.INDICATIVE
                    elif volume_changed:
                        state = ObservationState.STALE
                    # Keep the original price/time/receipt as a historical fact.
                    # A changed cumulative volume without a new actual price
                    # cannot requalify that fact as the current trade.
                    read = replace(read, observation=read.observation.model_copy(update={
                        "latest_observation_lineage": latest_read.observation.lineage,
                        "price_limits": latest_read.observation.price_limits or read.observation.price_limits,
                        "state": state,
                    }), limitations=tuple(dict.fromkeys((*read.limitations, *(
                        ("CURRENT_PRICE_UNVERIFIED",) if volume_changed else ()
                    )))))
            reads.append(read)
        if requested_at is not None:
            state = self._price_states_batch.get(instrument.symbol) if self._quote_rows_batch is not None else read_current_stock_price_states(
                self._db, venue=instrument.venue, requested_at=requested_at,
                symbols=(instrument.symbol,), trade_date=trade_date,
            ).get(instrument.symbol)
            reads = self._merge_price_state(instrument, reads, state, trade_date=trade_date, allowed_sessions=allowed_sessions)
        expected_date = trade_date or (
            taiwan_presentation_session(requested_at)["trade_date"]
            if requested_at is not None else None
        )
        def candidate_rank(item: PersistedPublicQuoteRead) -> tuple:
            observation = item.observation
            valid = observation is not None
            same_date = valid and (expected_date is None or observation.trade_date == expected_date)
            actual = valid and observation.last_trade_price is not None and observation.trade_state is TradeObservationState.TRADE_OBSERVED
            event = observation.lineage.event_at if valid else None
            return (not same_date, not valid, prefer_price_limits and not (valid and observation.price_limits), not actual,
                    -(event.timestamp() if event is not None else 0),
                    item.provider_priority, item.source or "")
        reads.sort(key=candidate_rank)
        result = tuple(reads[:max_candidates]) or (PersistedPublicQuoteRead(
            limitations=("PUBLIC_QUOTE_CANDIDATE_MISSING",),
        ),)
        if cache is not None:
            cache[candidate_key] = result
        return result

    def load_latest_quote(
        self,
        instrument: InstrumentKey,
    ) -> PersistedPublicQuoteRead:
        """Compatibility single-row read; new callers should read all candidates."""

        return self.load_quote_candidates(instrument, max_candidates=1)[0]


_quote_depth_reads = ContextVar("quote_depth_reads", default=None)


@contextmanager
def quote_depth_read_scope():
    token = _quote_depth_reads.set({})
    try:
        with summary_read_scope(), taiwan_instrument_read_scope():
            yield
    finally:
        _quote_depth_reads.reset(token)


def read_current_stock_price_states(db, *, venue, requested_at, symbols=None, trade_date=None):
    reads = _quote_depth_reads.get()
    key = ("price_states", db, venue, requested_at, tuple(symbols) if symbols is not None else None, trade_date)
    if reads is not None and key in reads:
        return reads[key]
    value = _load_current_stock_price_states(db, venue=venue, requested_at=requested_at,
                                            symbols=symbols, trade_date=trade_date)
    if reads is not None:
        reads[key] = value
    return value


def _load_current_stock_price_states(
    db: Session, *, venue: str, requested_at: datetime,
    symbols: tuple[str, ...] | None = None,
    trade_date: date | None = None,
) -> dict[str, dict]:
    """One receipt-backed same-session state reader for quote and breadth.

    The two acquisition paths retain their original source identities. Only
    actual trade evidence participates; neither a read nor a provider failure
    creates a new observation or changes a trade's event/receipt time.
    """
    expected_date = trade_date or requested_at.astimezone(TAIWAN_TZ).date()
    if expected_date > requested_at.astimezone(TAIWAN_TZ).date():
        return {}
    states = read_breadth_price_states(db, venue=venue, requested_at=requested_at,
        symbols=symbols, trade_date=expected_date)
    if symbols is not None:
        states = {code: value for code, value in states.items() if code in symbols}
    if not current_market_schema(db).has_table(TaiwanStockQuoteSnapshot.__tablename__):
        return states
    query = db.query(TaiwanStockQuoteSnapshot.stock_id, func.max(TaiwanStockQuoteSnapshot.quote_time).label("event_at")).filter(
        TaiwanStockQuoteSnapshot.market == venue,
        TaiwanStockQuoteSnapshot.provider == "twse_mis",
        TaiwanStockQuoteSnapshot.source == "twse_mis_quote_depth",
        TaiwanStockQuoteSnapshot.trade_date == expected_date,
        TaiwanStockQuoteSnapshot.quote_time <= requested_at.astimezone(TAIWAN_TZ),
        TaiwanStockQuoteSnapshot.received_at <= _as_utc(requested_at),
        TaiwanStockQuoteSnapshot.trade_state == TradeObservationState.TRADE_OBSERVED.value,
        TaiwanStockQuoteSnapshot.last_price > 0,
    )
    if symbols is not None:
        query = query.filter(TaiwanStockQuoteSnapshot.stock_id.in_(symbols))
    latest = query.group_by(TaiwanStockQuoteSnapshot.stock_id).subquery()
    rows = db.query(TaiwanStockQuoteSnapshot, RawFetchResult, SourceRegistry).options(
        defer(TaiwanStockQuoteSnapshot.raw_payload_json),
        defer(TaiwanStockQuoteSnapshot.bid_levels_json), defer(TaiwanStockQuoteSnapshot.ask_levels_json), load_only(
        RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
        RawFetchResult.content_hash, RawFetchResult.parser_version,
    )).outerjoin(RawFetchResult, RawFetchResult.id == TaiwanStockQuoteSnapshot.raw_result_id).outerjoin(
        SourceRegistry, SourceRegistry.id == TaiwanStockQuoteSnapshot.source_id,
    ).join(latest,
        (TaiwanStockQuoteSnapshot.stock_id == latest.c.stock_id)
        & (TaiwanStockQuoteSnapshot.quote_time == latest.c.event_at),
    ).filter(TaiwanStockQuoteSnapshot.market == venue,
             TaiwanStockQuoteSnapshot.trade_date == expected_date,
             TaiwanStockQuoteSnapshot.provider == "twse_mis",
             TaiwanStockQuoteSnapshot.source == "twse_mis_quote_depth").all()
    repository = TaiwanPublicQuoteRepository(db)
    _preload_quote_replay_texts(db, ((row.provider, raw) for row, raw, source in rows if source is not None))
    for row, raw, source in rows:
        instrument = InstrumentKey(market=Market.TW, venue=venue,
            symbol=row.stock_id, instrument_type=InstrumentType.STOCK)
        quote = repository._decode_row(instrument, row,
            joined_lineage=(raw, source) if raw is not None and source is not None else None,
            lineage_preloaded=True,
        ).observation
        if quote is None or quote.last_trade_price is None:
            continue
        prior = states.get(row.stock_id)
        if prior is not None and prior["price_as_of"] >= quote.lineage.event_at:
            continue
        states[row.stock_id] = BreadthPriceState(
            trade_date=quote.trade_date, price=quote.last_trade_price,
            price_as_of=quote.lineage.event_at, lineage=quote.lineage,
            open_price=quote.open_price, high_price=quote.high_price, low_price=quote.low_price,
            previous_close=quote.previous_close,
            cumulative_volume_lots=row.total_volume_lots,
        ).model_dump(mode="python")
    return states


__all__ = [
    "PersistedPublicQuoteRead",
    "TaiwanPublicQuoteRepository",
]
