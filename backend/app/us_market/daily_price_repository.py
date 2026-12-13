"""Cache-only canonical repository for persisted US daily OHLCV candidates."""

from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import or_
from sqlalchemy.orm import Load, Session

from app.db.models import RawFetchResult, SourceRegistry, USDailyPrice
from app.market_data.candidate_repository import (
    CandidateReadLimitExceeded,
    CandidateRowRejection,
    DailyBarCandidateQuery,
    DailyBarCandidateRead,
    PersistedBarSeries,
)
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    InstrumentType,
    Market,
    Quantity,
    QuantityUnit,
    SourceLineage,
)
from app.us_market.market_data.descriptors import US_DAILY_CANDIDATE_DESCRIPTORS
from app.us_market.daily_price_eligibility import (
    us_daily_candidate_issue, us_daily_exact_volume, us_daily_visible_receipt_filter,
)
from app.us_market.symbols import us_symbol_storage_candidates
from app.us_market.trading_calendar import us_session_close_time


US_EASTERN = ZoneInfo("America/New_York")


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _fair_budgets(total_rows: int, lane_count: int) -> tuple[int, ...]:
    if lane_count < 1:
        return ()
    quotient, remainder = divmod(total_rows, lane_count)
    return tuple(
        quotient + (1 if index < remainder else 0)
        for index in range(lane_count)
    )


def _load_bounded_candidate_rows(rows_query, *, max_rows: int, priorities):
    """Read fairly across registered providers plus one rejection lane."""

    registered = tuple(priorities)
    lanes = tuple((provider, USDailyPrice.provider == provider) for provider in registered)
    lanes += (
        (
            "__unregistered__",
            or_(
                USDailyPrice.provider.is_(None),
                ~USDailyPrice.provider.in_(registered),
            ),
        ),
    )

    def fetch(predicate, *, offset: int, limit: int):
        if limit <= 0:
            return []
        return (
            rows_query.filter(predicate)
            .order_by(
                USDailyPrice.provider.asc(),
                USDailyPrice.trade_date.asc(),
                USDailyPrice.id.asc(),
            )
            .offset(offset)
            .limit(limit)
            .all()
        )

    rows_by_lane: dict[str, list] = {}
    overflow: list[tuple[str, object]] = []
    spare = 0
    for (lane, predicate), budget in zip(lanes, _fair_budgets(max_rows, len(lanes))):
        fetched = fetch(predicate, offset=0, limit=budget + 1)
        rows_by_lane[lane] = fetched[:budget]
        if len(fetched) > budget:
            overflow.append((lane, predicate))
        else:
            spare += budget - len(fetched)

    while spare > 0 and overflow:
        next_overflow: list[tuple[str, object]] = []
        appended = 0
        for (lane, predicate), extra_budget in zip(
            overflow,
            _fair_budgets(spare, len(overflow)),
        ):
            already_read = len(rows_by_lane[lane])
            fetched = fetch(
                predicate,
                offset=already_read,
                limit=extra_budget + 1,
            )
            accepted = fetched[:extra_budget]
            rows_by_lane[lane].extend(accepted)
            appended += len(accepted)
            if len(fetched) > extra_budget:
                next_overflow.append((lane, predicate))
        spare -= appended
        if appended == 0:
            overflow = next_overflow
            break
        overflow = next_overflow

    if overflow:
        raise CandidateReadLimitExceeded(
            "US daily candidate read exceeded max_rows; narrow the requested range"
        )
    rows = [row for lane_rows in rows_by_lane.values() for row in lane_rows]
    rows.sort(
        key=lambda item: (
            str(item[0].provider or ""),
            item[0].trade_date,
            item[0].id,
        )
    )
    return rows


class USDailyBarRepository:
    """Read every bounded provider-coherent series without selecting a winner."""

    def __init__(
        self,
        db: Session,
        *,
        descriptors=US_DAILY_CANDIDATE_DESCRIPTORS,
    ) -> None:
        self._db = db
        self._preloaded = None
        self._descriptors = descriptors
        self._priorities = {
            descriptor.provider_key: descriptor.priority
            for descriptor in descriptors
        }

    def priority_revision(self, *, symbols, start, end, available_at):
        """Fingerprint PG row versions for an existing, dated continuity receipt.

        Only used within one publication and application release. A replacement,
        VACUUM FULL or row movement can cause a harmless extra full audit. Check
        visibility independently: an unchanged receipt may have crossed cutoff.
        Include all aliases and rejected candidates, not just the selected lane.
        """
        from sqlalchemy import text

        if self._db.get_bind().dialect.name != "postgresql" or not symbols:
            return None
        aliases = sorted({alias for symbol in symbols for alias in us_symbol_storage_candidates(symbol)})
        rows = self._db.execute(text(r"""
            SELECT d.symbol, count(*), encode(sha256(convert_to(
                string_agg(json_build_array(
                    d.tableoid, d.id, d.xmin::text, d.ctid::text,
                    r.tableoid, r.id, r.xmin::text, r.ctid::text,
                    d.fetched_at <= :at, r.fetched_at <= :at,
                    s.id, s.source_name, s.source_type
                )::text, E'\n' ORDER BY d.id), 'utf8')), 'hex')
            FROM us_daily_price d
            LEFT JOIN raw_fetch_result r ON r.id = d.raw_result_id
            LEFT JOIN source_registry s ON s.id = d.source_id
            WHERE d.symbol = ANY(CAST(:symbols AS text[])) AND d.trade_date BETWEEN :lo AND :basis
            GROUP BY d.symbol ORDER BY d.symbol
        """), dict(at=available_at, lo=start, symbols=aliases, basis=end))
        return [list(row) for row in rows]

    def preload_market_pair(self, *, start_date, end_date, available_at, member_symbols=None):
        """One bounded two-session join; never duplicate large raw payload text."""
        from app.db.models import USStockMaster
        from app.us_market.catalog_store import us_common_stock_universe_filters

        query = (self._db.query(USDailyPrice, RawFetchResult, SourceRegistry)
            .options(Load(RawFetchResult).load_only(RawFetchResult.id, RawFetchResult.source_id,
                RawFetchResult.fetched_at, RawFetchResult.parser_version, RawFetchResult.content_hash, raiseload=True))
            .outerjoin(USStockMaster, USStockMaster.symbol == USDailyPrice.symbol)
            .outerjoin(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
            .outerjoin(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
            .filter(USDailyPrice.trade_date.in_((start_date, end_date)))
            .filter(us_daily_visible_receipt_filter(available_at, include_unlinked=True))
            .order_by(USDailyPrice.symbol, USDailyPrice.provider, USDailyPrice.trade_date, USDailyPrice.id))
        query = (query.filter(USDailyPrice.symbol.in_(member_symbols)) if member_symbols is not None else
                 query.filter(*us_common_stock_universe_filters()))
        rows = query.limit(160_001).all()
        if len(rows) > 160_000:
            raise CandidateReadLimitExceeded("US market pair exceeds canonical row bound")
        self._preloaded = {}
        for item in rows:
            self._preloaded.setdefault(item[0].symbol, []).append(item)

    def history_boundary(self, *, instrument, first, basis, bars, available_at):
        """Identify an unavailable prefix only, never qualify a short technical window."""
        import hashlib
        import json
        from app.us_market.daily_price_eligibility import us_daily_sql_eligibility_filters
        from app.us_market.ohlc_continuity import required_dates
        from app.us_market.providers.canonical import replay_equity_history_start

        if instrument.instrument_type != InstrumentType.STOCK or first is None:
            return None
        canonical = (self._db.query(USDailyPrice, RawFetchResult, SourceRegistry).select_from(USDailyPrice)
            .join(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
            .filter(USDailyPrice.symbol == instrument.symbol,
                    us_daily_visible_receipt_filter(available_at),
                    *us_daily_sql_eligibility_filters(instrument_type=InstrumentType.STOCK)))
        pair = (canonical.filter(USDailyPrice.trade_date == first, USDailyPrice.price_basis == "raw",
                                 USDailyPrice.provider.in_(("yahoo_chart", "alpaca"))).all())
        if {item[0].provider for item in pair} != {"yahoo_chart", "alpaca"}:
            return None
        dates = required_dates(basis, bars)
        if first <= dates[0] or first not in dates:
            return None
        # A valid earlier observation (e.g. ticker reuse) is a conflict even
        # if the selected provider does not include it in its own history.
        if canonical.with_entities(USDailyPrice.id).filter(USDailyPrice.trade_date < first).first():
            return None
        receipts = {}
        for row, raw, source in pair:
            expected = {"alpaca": ("alpaca.sip.stock_bars.1d", "alpaca.stock_bars.v2"),
                        "yahoo_chart": ("yahoo.chart.1d", "yahoo.chart.v8")}
            if ((source.source_name, raw.parser_version) != expected[row.provider]
                    or raw.status_code != 200 or raw.method != "GET" or raw.error_message or not raw.raw_text
                    or hashlib.sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash
                    or us_daily_candidate_issue(row, raw, source, instrument_type=InstrumentType.STOCK)):
                return None
            try:
                bar = replay_equity_history_start(instrument=instrument, provider=row.provider,
                    body=json.loads(raw.raw_text), url=raw.url, fetched_at=_aware_utc(raw.fetched_at),
                    first=first, start=dates[0])
                if (bar is None or bar.finalization not in (BarFinalization.FINAL, BarFinalization.CORRECTED)
                        or bar.volume is None or bar.volume.value <= 0 or bar.volume.value != us_daily_exact_volume(row)
                        or any(float(getattr(bar, field)) != getattr(row, field)
                               for field in ("open_price", "high_price", "low_price", "close_price"))):
                    return None
            except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError, OSError, IndexError):
                return None
            receipts[row.provider] = raw.id
        return {"reason": "US_BEFORE_VENDOR_FIRST_TRADE", "symbol": instrument.symbol,
                "from_date": str(dates[0]), "first_trade_date": str(first), "through_date": str(basis),
                "requested_bars": bars, "available_bars": len(dates) - dates.index(first),
                "unavailable_before_first_trade": dates.index(first), "raw_result_ids": receipts}

    def load_daily_bars(self, query: DailyBarCandidateQuery) -> DailyBarCandidateRead:
        instrument = query.instrument
        if instrument.market is not Market.US:
            raise ValueError("US daily repository requires market=US")
        if instrument.instrument_type not in {
            InstrumentType.STOCK,
            InstrumentType.ETF,
            InstrumentType.INDEX,
        }:
            raise ValueError("US daily repository supports stock, ETF, and index")
        if self._preloaded is not None:
            at = _aware_utc(query.available_at) if query.available_at is not None else None
            rows = [item for item in self._preloaded.get(instrument.symbol, ())
                    if query.start_date <= item[0].trade_date <= query.end_date
                    and (at is None or item[1] is None or _aware_utc(item[1].fetched_at) <= at)]
            return self._decode_rows(query, rows)
        symbols = us_symbol_storage_candidates(instrument.symbol)
        rows_query = (
            self._db.query(USDailyPrice, RawFetchResult, SourceRegistry)
            .options(
                # Eligibility and lineage need receipt metadata, not the payload
                # repeated by every joined Daily row. Reject deferred IO here.
                Load(RawFetchResult).load_only(
                    RawFetchResult.id,
                    RawFetchResult.source_id,
                    RawFetchResult.fetched_at,
                    RawFetchResult.parser_version,
                    RawFetchResult.content_hash,
                    raiseload=True,
                )
            )
            .outerjoin(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
            .outerjoin(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
            .filter(USDailyPrice.symbol.in_(symbols))
            .filter(USDailyPrice.trade_date >= query.start_date)
            .filter(USDailyPrice.trade_date <= query.end_date)
        )
        if query.available_at is not None:
            rows_query = rows_query.filter(us_daily_visible_receipt_filter(query.available_at))
        rows = _load_bounded_candidate_rows(
            rows_query,
            max_rows=query.max_rows,
            priorities=self._priorities,
        )

        return self._decode_rows(query, rows)

    def _decode_rows(self, query, rows):
        instrument = query.instrument
        bars_by_source: dict[tuple[str, str], list[BarObservation]] = {}
        storage_ids: dict[tuple[str, str], list[int]] = {}
        raw_ids: dict[tuple[str, str], list[int]] = {}
        rejections: list[CandidateRowRejection] = []
        accepted_keys: set[tuple[str, str, object]] = set()
        for row, raw, source in rows:
            provider = str(row.provider or "").strip().lower()
            source_name = str(source.source_name if source is not None else "").strip()
            raw_id = int(row.raw_result_id or 0)
            issue = us_daily_candidate_issue(
                row,
                raw,
                source,
                instrument_type=instrument.instrument_type,
                registered_providers=tuple(d.provider_key for d in self._descriptors
                                           if instrument.instrument_type in d.instrument_types),
            )
            if issue is not None:
                rejections.append(
                    CandidateRowRejection(
                        provider=provider or "unknown",
                        source=source_name or "unknown",
                        storage_row_id=row.id,
                        raw_result_id=max(raw_id, 1),
                        event_date=row.trade_date,
                        reason_code=issue.reason_code,
                        missing_fields=issue.missing_fields,
                    )
                )
                continue
            key = (provider, source_name, row.trade_date)
            if key in accepted_keys:
                rejections.append(
                    CandidateRowRejection(
                        provider=provider,
                        source=source_name,
                        storage_row_id=row.id,
                        raw_result_id=raw_id,
                        event_date=row.trade_date,
                        reason_code="US_DAILY_DUPLICATE_STORAGE_ALIAS",
                    )
                )
                continue
            accepted_keys.add(key)
            start_at = datetime.combine(row.trade_date, time(9, 30), tzinfo=US_EASTERN)
            end_at = datetime.combine(
                row.trade_date,
                us_session_close_time(row.trade_date),
                tzinfo=US_EASTERN,
            )
            try:
                volume = None
                if instrument.instrument_type is not InstrumentType.INDEX:
                    volume = Quantity(
                        value=us_daily_exact_volume(row),
                        unit=QuantityUnit.SHARE,
                    )
                bar = BarObservation(
                    instrument=instrument,
                    lineage=SourceLineage(
                        provider=provider,
                        source=source_name,
                        authority=AuthorityClass(row.authority),
                        raw_contract_version=row.raw_contract_version,
                        event_at=_aware_utc(row.event_at),
                        fetched_at=_aware_utc(raw.fetched_at),
                        cache_hit=True,
                        observation_id=f"us_daily_price:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw.id}",
                        content_hash=raw.content_hash,
                    ),
                    interval="1d",
                    start_at=start_at,
                    end_at=end_at,
                    open_price=Decimal(str(row.open_price)),
                    high_price=Decimal(str(row.high_price)),
                    low_price=Decimal(str(row.low_price)),
                    close_price=Decimal(str(row.close_price)),
                    volume=volume,
                    volume_status=row.volume_status,
                    price_basis=row.price_basis,
                    finalization=BarFinalization(row.finalization),
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(
                    CandidateRowRejection(
                        provider=provider,
                        source=source_name,
                        storage_row_id=row.id,
                        raw_result_id=raw_id,
                        event_date=row.trade_date,
                        reason_code="INVALID_CANONICAL_BAR",
                    )
                )
                continue
            series_key = (provider, source_name)
            bars_by_source.setdefault(series_key, []).append(bar)
            storage_ids.setdefault(series_key, []).append(row.id)
            raw_ids.setdefault(series_key, []).append(raw.id)

        series = tuple(
            PersistedBarSeries(
                provider=provider,
                source=source,
                authority=bars[0].lineage.authority,
                provider_priority=self._priorities[provider],
                bars=tuple(bars),
                storage_row_ids=tuple(storage_ids[(provider, source)]),
                raw_result_ids=tuple(raw_ids[(provider, source)]),
                limitations=(
                    ("PRICE_BASIS_RAW",)
                    if all(
                        row.price_basis == "raw"
                        for row, _raw, src in rows
                        if src is not None
                        and row.provider == provider
                        and src.source_name == source
                    )
                    else ("PRICE_BASIS_MIXED_OR_UNKNOWN",)
                ),
            )
            for (provider, source), bars in bars_by_source.items()
            if bars
        )
        return DailyBarCandidateRead(
            query=query,
            series=series,
            rejections=tuple(rejections),
            rows_examined=len(rows),
            rows_accepted=sum(len(bars) for bars in bars_by_source.values()),
        )


__all__ = ["USDailyBarRepository"]
