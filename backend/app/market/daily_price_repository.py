"""Read-only Taiwan official daily-price candidate repository.

This adapter converts existing normalized persistence rows into provider-neutral
canonical bars. It deliberately performs no provider I/O, refresh, fallback,
selection, commit, or rollback.
"""

from __future__ import annotations

from calendar import monthrange
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
from threading import Lock
from urllib.parse import urlencode
from decimal import Decimal, InvalidOperation
import json

from pydantic import ValidationError
from sqlalchemy import and_, case, func, or_, select, union_all
from sqlalchemy.orm import Session, aliased, load_only

from app.db.query_expressions import time_text
from app.db.market_history import history_daily_revisions, history_rows
from app.db.models import (
    MarketDailyPrice,
    MarketDailyPriceRevision,
    MarketDailyPriceLineage,
    MarketDailyPriceReconciliation,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
)
from app.market.tw_bar_contracts import (
    TAIEX_OFFICIAL_DAILY_PROVIDER,
    TAIEX_OFFICIAL_DAILY_SOURCE,
    TPEX_DERIVED_DAILY_MATERIALIZATION_VERSION,
    TPEX_DERIVED_DAILY_KIND,
    TPEX_DERIVED_DAILY_PROVIDER,
    TPEX_DERIVED_DAILY_SOURCE,
)
from app.market.taiwan_rules import (
    TAIWAN_DAILY_REGULAR_LIMITATIONS, TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE,
    TAIWAN_DAILY_REGULAR_SCOPE, taiwan_daily_price_release_at,
    taiwan_daily_regular_research_at,
)
from app.market.providers.tw_official_daily import FULL_SHARE_CONTRACTS, TPEX_DAILY_PARSER_VERSION, TWSE_RWD_DAILY_PARSER_VERSION
from app.market.official_index_contract import taiwan_index_close_release_at
from app.market.trading_calendar import TAIWAN_TZ, next_taiwan_trading_day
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
    InstrumentKey,
    InstrumentType,
    Market,
    Quantity,
    QuantityUnit,
    SourceLineage,
)
from app.sources.defaults import (
    TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
    TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
    TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
)


_REPLAYABLE_DAILY_PARSERS = frozenset({None, "twse_stock_day_v1", "twse_mi_index_allbut0999.v1",
    "tpex_trading_stock_v1", TPEX_DAILY_PARSER_VERSION})

_RAW_FETCH_LINEAGE_COLUMNS = (
    RawFetchResult.id,
    RawFetchResult.source_id,
    RawFetchResult.fetched_at,
    RawFetchResult.content_hash,
    RawFetchResult.parser_version,
    RawFetchResult.status_code,
    RawFetchResult.error_message,
)


@dataclass(frozen=True, slots=True)
class _OfficialDailySourceBinding:
    venue: str
    provider: str
    source_name: str
    authority: AuthorityClass = AuthorityClass.EXCHANGE
    materialized: bool = False


@dataclass(frozen=True, slots=True)
class TaiwanOfficialDailyUniverseRead:
    """One resolver-eligible official bar per instrument for an exact session."""

    trade_date: date
    bars: tuple[BarObservation, ...] = ()
    universe_count: int = 0
    universe_count_by_market: tuple[tuple[str, int], ...] = ()
    selected_count_by_market: tuple[tuple[str, int], ...] = ()
    rows_examined: int = 0
    rows_rejected: int = 0
    duplicate_candidate_count: int = 0
    limitations: tuple[str, ...] = ()
    rejection_reasons: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TaiwanOfficialDailyContributionRow:
    """Lightweight official close projection for index-contribution reads."""

    stock_id: str
    stock_name: str | None
    close_price: float
    price_change: float | None
    trade_value: int | None
    trade_date: date


_SOURCES_BY_VENUE = {
    "TWSE": (
        _OfficialDailySourceBinding(
            venue="TWSE",
            provider="twse_rwd",
            source_name=TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
        ),
        _OfficialDailySourceBinding(
            venue="TWSE",
            provider="twse_openapi",
            source_name=TWSE_DAILY_TRADING_SOURCE_NAME,
        ),
    ),
    "TPEX": (
        _OfficialDailySourceBinding(
            venue="TPEX",
            provider="tpex_openapi",
            source_name=TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
        ),
        _OfficialDailySourceBinding(
            venue="TPEX",
            provider="tpex_openapi",
            source_name=TPEX_DAILY_QUOTES_SOURCE_NAME,
        ),
        _OfficialDailySourceBinding(
            venue="TPEX",
            provider="tpex_openapi",
            source_name=TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
        ),
    ),
}
_TRUSTED_OFFICIAL_RELIABILITY = {
    "official",
    "regulated_filing",
    "verified_official_mirror",
}


def _bindings_for_instrument(
    instrument: InstrumentKey,
) -> tuple[_OfficialDailySourceBinding, ...]:
    if instrument.market is not Market.TW:
        raise ValueError("Taiwan daily repository requires market=TW")
    if instrument.instrument_type is InstrumentType.INDEX:
        if instrument.symbol == "TAIEX" and instrument.venue == "TWSE":
            return (
                _OfficialDailySourceBinding(
                    venue="TWSE",
                    provider=TAIEX_OFFICIAL_DAILY_PROVIDER,
                    source_name=TAIEX_OFFICIAL_DAILY_SOURCE,
                ),
            )
        if instrument.symbol == "TPEX" and instrument.venue == "TPEX":
            return (
                _OfficialDailySourceBinding(
                    venue="TPEX",
                    provider=TPEX_DERIVED_DAILY_PROVIDER,
                    source_name=TPEX_DERIVED_DAILY_SOURCE,
                    authority=AuthorityClass.DERIVED,
                    materialized=True,
                ),
            )
        raise ValueError("unsupported Taiwan index daily identity")
    if instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        raise ValueError("unsupported Taiwan daily instrument type")
    venue = str(instrument.venue or "").strip().upper()
    bindings = _SOURCES_BY_VENUE.get(venue)
    if bindings is None:
        raise ValueError("Taiwan daily repository requires venue=TWSE or TPEX")
    return bindings


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _decimal(value: float | int) -> Decimal:
    return Decimal(str(value))


def regular_research_only(bar: BarObservation) -> bool:
    """An accepted regular-session bar is a fallback until full daily evidence is visible."""
    return (bar.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE
            and "OFFICIAL_FINAL_PENDING" in bar.limitations)


def _receipt_is_release_qualified(
    *,
    trade_date: date,
    fetched_at: datetime,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    price=None,
    source_name: str | None = None,
    receipt: RawFetchResult | None = None,
    allow_early_regular: bool = False,
) -> bool:
    release_at = (
        taiwan_index_close_release_at(trade_date)
        if instrument_type is InstrumentType.INDEX
        else taiwan_daily_price_release_at(trade_date)
    ).astimezone(timezone.utc)
    research_row = price is not None and price.release_status == TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE
    if not research_row:
        if price is None or receipt is None or _as_aware_utc(fetched_at) < release_at:
            return False
        return bool(
            price.official is True and price.authority == "exchange"
            and price.release_status == "released" and price.finalization in {"final", "corrected"}
            and receipt.source_id == price.source_id and receipt.status_code == 200
            and receipt.error_message is None and receipt.content_hash
            and (instrument_type is InstrumentType.INDEX or (
                price.trade_volume is not None and price.derivation_kind is None
                and receipt.parser_version in FULL_SHARE_CONTRACTS.get(source_name, ())
            ))
        )
    return bool(
        allow_early_regular and instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}
        and source_name == TWSE_RWD_DAILY_TRADING_SOURCE_NAME
        and receipt is not None and receipt.source_id == price.source_id
        and receipt.parser_version == TWSE_RWD_DAILY_PARSER_VERSION
        and receipt.status_code == 200 and receipt.error_message is None and receipt.content_hash
        and price.canonical_market == "TW" and price.venue == "TWSE"
        and price.instrument_type in {"stock", "etf"}
        and price.authority == "exchange" and price.official is True
        and price.finalization == "final" and price.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE
        and price.trade_volume is not None and price.trade_volume > 0
        and price.trade_value is not None and price.transaction_count is not None and price.transaction_count > 0
        and taiwan_daily_regular_research_at(trade_date) <= _as_aware_utc(fetched_at) < release_at
    )


def taiwan_final_daily_candidate_filter(price):
    """Necessary row conditions only. Never sufficient without a visible receipt."""
    return and_(
        price.official.is_(True), price.authority == "exchange",
        price.release_status == "released", price.finalization.in_(("final", "corrected")),
        price.trade_volume.isnot(None), price.derivation_kind.is_(None),
    )


def taiwan_official_daily_release_qualified_filter(price=MarketDailyPrice, *, allow_early_regular: bool = False):
    """Return the persisted-receipt equivalent of the per-row release gate.

    Raw receipt timestamps are stored as UTC-naive values in the local SQLite
    database. A later UTC date is necessarily after release; a same-date
    receipt must be at or after 07:15 UTC (15:15 Asia/Taipei).
    """

    fetched_date = func.date(RawFetchResult.fetched_at)
    trade_date = func.date(price.trade_date)
    fetched_time = time_text(RawFetchResult.fetched_at)
    final_receipt = and_(
        taiwan_final_daily_candidate_filter(price),
        RawFetchResult.source_id == price.source_id, RawFetchResult.status_code == 200,
        RawFetchResult.error_message.is_(None), RawFetchResult.content_hash != "",
        or_(*(and_(SourceRegistry.source_name == source, RawFetchResult.parser_version.in_(versions))
              for source, versions in FULL_SHARE_CONTRACTS.items())),
        or_(
        fetched_date > trade_date,
        and_(fetched_date == trade_date, fetched_time >= "07:15:00"),
        ),
    )
    if not allow_early_regular:
        return final_receipt
    return or_(final_receipt, and_(
        price.release_status == TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE,
        price.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE,
        price.canonical_market == "TW", price.venue == "TWSE",
        price.instrument_type.in_(("stock", "etf")), price.authority == "exchange",
        price.official.is_(True), price.finalization == "final",
        price.trade_volume > 0, price.trade_value.isnot(None), price.transaction_count > 0,
        SourceRegistry.source_name == TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
        RawFetchResult.parser_version == TWSE_RWD_DAILY_PARSER_VERSION,
        RawFetchResult.source_id == price.source_id, RawFetchResult.status_code == 200,
        RawFetchResult.error_message.is_(None), RawFetchResult.content_hash.isnot(None), RawFetchResult.content_hash != "",
        fetched_date == trade_date, fetched_time >= "06:30:00", fetched_time < "07:15:00",
    ))


def _missing_ohlc(row: MarketDailyPrice) -> tuple[str, ...]:
    return tuple(
        name
        for name in ("open_price", "high_price", "low_price", "close_price")
        if getattr(row, name) is None
    )


def verified_daily_receipt_content(raw: RawFetchResult) -> bool:
    """Older receipts lost their final line ending after hashing."""
    return bool(raw.raw_text and raw.content_hash and any(
        hashlib.sha256((raw.raw_text + suffix).encode()).hexdigest() == raw.content_hash
        for suffix in ("", "\n", "\r\n")))


_activity_lock = Lock()
_unpriced_by_report: OrderedDict[
    tuple[str, date, str | None, str], dict[str, tuple[int, int, int]]
] = OrderedDict()


def _unpriced_activity_in_verified_report(raw, resource: str, day: date, symbol: str):
    """Index only immutable counts. Receipt selection, validation and lineage stay per read."""
    from app.market.providers.tw_official_daily import (
        TWSE_RWD_DAILY_RESOURCE_ID, parse_tpex_dated_daily_payload, parse_twse_rwd_official_daily_payload,
    )

    key = (resource, day, raw.parser_version, raw.content_hash)
    with _activity_lock:
        cached = _unpriced_by_report.get(key)
        if cached is not None:
            _unpriced_by_report.move_to_end(key)
            return cached.get(symbol)

    # Don't hold a global lock while parsing a full exchange day.
    if resource == TWSE_RWD_DAILY_RESOURCE_ID:
        report = parse_twse_rwd_official_daily_payload(raw.raw_text)
        if not report.records or any(item.trading_scope for item in report.records):
            return None
    else:
        report = parse_tpex_dated_daily_payload(raw.raw_text, expected_date=day)
    ineligible = {item.symbol for item in report.records}
    counts = {}
    for item in report.rejected_rows:
        if item.trade_date != day:
            continue
        # A priced record, an ambiguous duplicate or a rejection without
        # counts cannot establish unpriced activity, in any order.
        if item.symbol not in ineligible and item.activity is not None:
            counts[item.symbol] = item.activity
        else:
            counts.pop(item.symbol, None)
        ineligible.add(item.symbol)
    if len(counts) <= 2048:
        with _activity_lock:
            _unpriced_by_report[key] = counts
            _unpriced_by_report.move_to_end(key)
            if len(_unpriced_by_report) > 32:
                _unpriced_by_report.popitem(last=False)
    return counts.get(symbol)


def _daily_report_url(resource: str, trade_date: date) -> str:
    from app.market.providers.tw_official_daily import (
        TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID, endpoint_for_resource,
    )
    url = endpoint_for_resource(resource)
    if resource == TWSE_RWD_DAILY_RESOURCE_ID:
        return url + "?" + urlencode({"date": trade_date.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"})
    if resource == TPEX_DATED_DAILY_RESOURCE_ID:
        return url + "?" + urlencode({"date": trade_date.strftime("%Y/%m/%d"), "response": "json"})
    return url


def _daily_replay_key(raw, source, symbol, trade_date):
    period = trade_date.replace(day=1) if raw.parser_version in {"twse_stock_day_v1", "tpex_trading_stock_v1"} else trade_date
    return raw.id, raw.content_hash, raw.parser_version, source.source_name, symbol, period


def _replay_daily_receipt(raw, source_name, symbol, day):
    """Re-decode an original, hash-verified official response for this instrument."""
    from app.market.backfill import _TWSE_MONTH_FIELDS, _build_twse_stock_day_url
    from app.parsers.twse_stock_day import parse_twse_stock_day_raw
    from app.market.providers.tw_official_daily import (
        TWSE_DAILY_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DAILY_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID,
        parse_tpex_dated_daily_payload, parse_tpex_official_daily_payload, endpoint_for_resource,
        parse_twse_official_daily_payload, parse_twse_rwd_official_daily_payload,
    )
    if not verified_daily_receipt_content(raw):
        return {}
    try:
        if (source_name == TWSE_DAILY_TRADING_SOURCE_NAME and raw.parser_version == "twse_stock_day_v1"
                and raw.url == _build_twse_stock_day_url(symbol, day.replace(day=1))):
            payload = json.loads(raw.raw_text)
            if (not isinstance(payload, dict) or payload.get("stat") != "OK"
                    or symbol not in str(payload.get("title", "")).split()
                    or (payload.get("fields") or [])[:9] != _TWSE_MONTH_FIELDS):
                return {}
            records, skipped = parse_twse_stock_day_raw(raw_text=raw.raw_text, stock_id=symbol,
                source_id=raw.source_id, raw_result_id=raw.id, start_date=day.replace(day=1),
                end_date=date(day.year, day.month, monthrange(day.year, day.month)[1]))
            if skipped:
                return {}
        elif (source_name == TWSE_RWD_DAILY_TRADING_SOURCE_NAME
              and raw.parser_version == "twse_mi_index_allbut0999.v1"
              and raw.url == _daily_report_url(TWSE_RWD_DAILY_RESOURCE_ID, day)):
            parsed = parse_twse_rwd_official_daily_payload(raw.raw_text, target_symbols=frozenset({symbol}))
            records = [record.model_dump() for record in parsed.records if record.trading_scope is None]
        elif (source_name == TWSE_DAILY_TRADING_SOURCE_NAME and raw.parser_version is None
              and raw.url == _daily_report_url(TWSE_DAILY_RESOURCE_ID, day)):
            parsed = parse_twse_official_daily_payload(raw.raw_text, target_symbols=frozenset({symbol}))
            records = [record.model_dump() for record in parsed.records if record.trading_scope is None]
        elif (source_name == TPEX_DAILY_QUOTES_SOURCE_NAME and raw.parser_version == TPEX_DAILY_PARSER_VERSION
                and raw.url == endpoint_for_resource(TPEX_DAILY_RESOURCE_ID)):
            # The regular-session report proves the prices only. Volume, value
            # and trade count are scoped differently from a full-share day.
            payload = json.loads(raw.raw_text)
            if not isinstance(payload, list):
                return {}
            candidates = [item for item in payload if isinstance(item, dict) and item.get("SecuritiesCompanyCode") == symbol]
            if len(candidates) != 1:
                return {}
            parsed = parse_tpex_official_daily_payload(json.dumps(candidates), target_symbols=frozenset({symbol}))
            records = [item.model_dump() for item in parsed.records]
        elif (source_name == TPEX_DAILY_QUOTES_SOURCE_NAME and raw.parser_version is None
                and raw.url == endpoint_for_resource(TPEX_DATED_DAILY_RESOURCE_ID)
                    + f"?date={day.year-1911:03d}/{day:%m/%d}&response=json"):
            parsed = parse_tpex_dated_daily_payload(raw.raw_text, target_symbols=frozenset({symbol}), expected_date=day)
            if parsed.matched_row_count != 1:
                return {}
            records = [item.model_dump() for item in parsed.records]
        elif (source_name == TPEX_DAILY_QUOTES_SOURCE_NAME and raw.parser_version == "tpex_trading_stock_v1"):
            from app.market.backfill import _build_tpex_trading_stock_url, _parse_tpex_trading_stock_raw
            if raw.url != _build_tpex_trading_stock_url(symbol, day.replace(day=1)):
                return {}
            table = json.loads(raw.raw_text)["tables"][0]
            fields = tuple(table.get("fields") or ())
            if (fields not in {("日 期", unit, "成交仟元", "開盤", "最高", "最低", "收盤", "漲跌", "筆數")
                              for unit in ("成交張數", "成交仟股")}
                    or str(table.get("subtitle") or "").split()[:1] != [symbol]
                    or table.get("date") != day.strftime("%Y%m01")):
                return {}
            records, skipped = _parse_tpex_trading_stock_raw(raw.raw_text, symbol, None, raw.source_id, raw.id,
                day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1]))
            if skipped:
                return {}
        else:
            return {}
        by_day = {item["trade_date"]: item for item in records}
        return by_day if len(by_day) == len(records) else {}
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return {}


def verified_odd_lot_only(symbol, totals, reports):
    """A positive consolidated total must reconcile on all three measures."""
    if not all(v is not None and v > 0 for v in totals):
        return None
    lanes = ("intraday", "after")
    if any(not reports.get(lane) or reports[lane][2].get(symbol) is None for lane in lanes):
        return None
    summed = tuple(map(sum, zip(*(reports[lane][2][symbol] for lane in lanes), strict=True)))
    if summed != tuple(totals):
        return None
    return {lane: {"raw_result_id": reports[lane][0], "sha256": reports[lane][1],
                   "activity": reports[lane][2][symbol]} for lane in lanes}


class TaiwanOfficialDailyBarRepository:
    """Load one venue-scoped instrument from existing official daily storage."""

    def __init__(self, db: Session, *, available_at: datetime | None = None, allow_early_regular: bool = False, price_only_research: bool = False, receipt_replays: dict | None = None, request_reads: dict | None = None) -> None:
        self._db = db
        self._allow_early_regular = allow_early_regular
        self._price_only_research = price_only_research
        self._receipt_replays = receipt_replays
        self._request_reads = request_reads
        self._available_at = (
            _as_aware_utc(available_at).replace(tzinfo=None)
            if available_at is not None
            else None
        )
        self._latest_batch: dict[str, list] | None = None
        self._latest_batch_dates: dict[str, date] = {}
        self._etf_trading_units = {}
        self._etf_listing_references = {}
        self._capture_daily_candidate_read = False
        self._daily_candidate_handoff: tuple[int, datetime | None, DailyBarCandidateRead, dict] | None = None

    def _turnover_currency(self, kind, symbol, venue, day, name):
        from app.market.providers.tw_etf import daily_turnover_currency
        known = daily_turnover_currency(kind, symbol)
        if known:
            return known
        from app.market.tw_etf import read_etf_turnover_references
        if (venue, day) not in self._etf_trading_units:
            self._etf_trading_units[venue, day] = read_etf_turnover_references(
                self._db, venue, day, cutoff=self._available_at, listing_cache=self._etf_listing_references)
        return daily_turnover_currency(kind, symbol, self._etf_trading_units[venue, day], instrument_name=name)

    def _price_rows(self, *, symbols=None, end_date=date.max, start_date=None, trade_dates=None, row_ids=None):
        """One receipt-visible revision per source/symbol/day, in the same reader.

        Restrict both branches before ranking; a bounded read never ranks the
        whole market's history. Legacy rows can prove earlier visibility only
        through an identical successful receipt (same source/hash/parser).
        Changed payloads without a retained revision cannot be reconstructed.
        """
        if self._available_at is None:
            return MarketDailyPrice
        current_raw, earlier_raw = aliased(RawFetchResult), aliased(RawFetchResult)
        retained_raw = aliased(RawFetchResult)
        retained_visible = select(MarketDailyPriceRevision.id).join(
            retained_raw, retained_raw.id == MarketDailyPriceRevision.raw_result_id,
        ).where(
            MarketDailyPriceRevision.id == MarketDailyPrice.id,
            retained_raw.fetched_at <= self._available_at,
        ).correlate(MarketDailyPrice).exists()
        earlier = select(earlier_raw.id).where(
            # Legacy inference must never override an actual retained revision
            # with later quality/finality just because its Raw hash is identical.
            ~retained_visible,
            earlier_raw.source_id == current_raw.source_id,
            earlier_raw.content_hash == current_raw.content_hash,
            current_raw.content_hash.isnot(None),
            current_raw.content_hash != "",
            earlier_raw.parser_version == current_raw.parser_version,
            current_raw.parser_version.isnot(None),
            earlier_raw.status_code == 200, earlier_raw.error_message.is_(None),
            earlier_raw.fetched_at <= self._available_at,
        ).order_by(earlier_raw.fetched_at.desc(), earlier_raw.id.desc()).limit(1).correlate(current_raw, MarketDailyPrice)
        effective_raw_id = case(
            (current_raw.fetched_at > self._available_at, earlier.scalar_subquery()),
            else_=MarketDailyPrice.raw_result_id,
        )
        branches = []
        for model in (MarketDailyPrice, MarketDailyPriceRevision):
            columns = [effective_raw_id.label("raw_result_id")
                       if model is MarketDailyPrice and column.name == "raw_result_id"
                       else getattr(model, column.name)
                       for column in MarketDailyPrice.__table__.columns]
            statement = select(*columns).where(model.trade_date <= end_date)
            if symbols is not None:
                statement = statement.where(model.stock_id.in_(symbols))
            if row_ids is not None:
                statement = statement.where(model.id.in_(row_ids))
            if start_date is not None:
                statement = statement.where(model.trade_date >= start_date)
            if trade_dates is not None:
                statement = statement.where(model.trade_date.in_(trade_dates))
            if model is MarketDailyPrice:
                statement = statement.outerjoin(current_raw, current_raw.id == model.raw_result_id)
            branches.append(statement)
        history = union_all(*branches).subquery()
        ranked = select(*history.c, func.row_number().over(
            partition_by=(history.c.source_id, history.c.stock_id, history.c.trade_date),
            order_by=(RawFetchResult.fetched_at.desc(), history.c.raw_result_id.desc(), history.c.id.desc()),
        ).label("revision_rank")).outerjoin(
            RawFetchResult, RawFetchResult.id == history.c.raw_result_id,
        ).where(or_(
            RawFetchResult.fetched_at <= self._available_at,
            and_(history.c.raw_result_id.is_(None), history.c.updated_at <= self._available_at),
        )).subquery()
        visible = select(*(ranked.c[column.name] for column in MarketDailyPrice.__table__.columns)).where(
            ranked.c.revision_rank == 1).subquery()
        return aliased(MarketDailyPriceRevision, visible, adapt_on_names=True)

    @contextmanager
    def completed_daily_candidate_read_scope(self):
        """One-shot full-candidate handoff from Gateway to day-state resolution.

        The graph consists of frozen canonical models, tuples and immutable
        values. Keep all candidates/rejections, never a selected-bar substitute.
        This repository-local slot exists only inside the caller's read scope;
        it is consumed once and restored on both success and failure.
        """
        previous = self._capture_daily_candidate_read, self._daily_candidate_handoff
        self._capture_daily_candidate_read, self._daily_candidate_handoff = True, None
        try:
            yield
        finally:
            self._capture_daily_candidate_read, self._daily_candidate_handoff = previous

    def preload_latest_stock_daily(
        self, instruments: tuple[InstrumentKey, ...], *, end_date: date,
    ) -> None:
        """Batch latest-date discovery and bounded rows; decoding stays canonical.

        The SQL release predicate is the existing stock/ETF receipt gate. A
        malformed latest-day row does not cause an invented older fallback.
        """
        if len(instruments) > 100 or any(
            item.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}
            for item in instruments
        ):
            raise ValueError("latest daily batch requires at most 100 stocks/ETFs")
        self._latest_batch = {item.symbol: [] for item in instruments}
        self._latest_batch_dates.clear()
        for venue in sorted({item.venue for item in instruments}):
            members = [item for item in instruments if item.venue == venue]
            bindings = _bindings_for_instrument(members[0])
            sources = tuple(item.source_name for item in bindings)
            symbols = [item.symbol for item in members]
            # Most latest-day requests already have a released receipt. Rank
            # only that day's visible revisions first. For misses the original
            # full-history query still includes all newer rejected candidates.
            for start_date in (end_date, None):
                self._preload_latest_stock_window(symbols, sources, end_date, start_date)
                symbols = [symbol for symbol in symbols if symbol not in self._latest_batch_dates]
                if not symbols:
                    break

    def _preload_latest_stock_window(
        self, symbols: list[str], sources: tuple[str, ...], end_date: date, start_date: date | None,
    ) -> None:
        price = self._price_rows(symbols=symbols, start_date=start_date, end_date=end_date)
        latest_query = self._db.query(
            price.stock_id.label("symbol"),
            func.max(price.trade_date).label("trade_date"),
        ).join(RawFetchResult, RawFetchResult.id == price.raw_result_id).join(
            SourceRegistry, SourceRegistry.id == price.source_id,
        ).filter(
            price.stock_id.in_(symbols),
            price.trade_date <= end_date,
            SourceRegistry.source_name.in_(sources),
            taiwan_official_daily_release_qualified_filter(price, allow_early_regular=self._allow_early_regular),
        )
        if self._available_at is not None:
            latest_query = latest_query.filter(RawFetchResult.fetched_at <= self._available_at)
        latest = latest_query.group_by(price.stock_id).subquery()
        ranked_query = self._db.query(
            price.id.label("id"),
            latest.c.trade_date.label("latest_date"),
            func.row_number().over(
                partition_by=price.stock_id,
                order_by=price.id.asc(),
            ).label("ordinal"),
        ).join(latest, and_(
            price.stock_id == latest.c.symbol,
            price.trade_date >= latest.c.trade_date,
        )).join(SourceRegistry, SourceRegistry.id == price.source_id).outerjoin(
            RawFetchResult, RawFetchResult.id == price.raw_result_id,
        ).filter(price.trade_date <= end_date, SourceRegistry.source_name.in_(sources))
        if self._available_at is not None:
            ranked_query = ranked_query.filter(or_(
                RawFetchResult.fetched_at <= self._available_at,
                and_(RawFetchResult.id.is_(None), price.updated_at <= self._available_at),
            ))
        ranked = ranked_query.subquery()
        rows = self._db.query(
            price, RawFetchResult, SourceRegistry, MarketDailyPriceLineage,
            ranked.c.latest_date,
        ).options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS)).join(
            ranked, ranked.c.id == price.id,
        ).outerjoin(RawFetchResult, RawFetchResult.id == price.raw_result_id).join(
            SourceRegistry, SourceRegistry.id == price.source_id,
        ).outerjoin(MarketDailyPriceLineage, MarketDailyPriceLineage.daily_price_id == price.id).filter(
            ranked.c.ordinal <= len(sources) + 129,
        ).order_by(price.trade_date.asc(), price.id.asc()).all()
        for row, raw, source, lineage, latest_date in rows:
            self._latest_batch[row.stock_id].append((row, raw, source, lineage))
            self._latest_batch_dates[row.stock_id] = latest_date

    def _latest_candidate_rows(self, instrument, end_date, source_names, max_rows, *, observed_only=False):
        # Discover the latest N stored dates through the symbol/date indexes
        # before ranking receipt-visible revisions. Both current and immutable
        # tables participate; neither the probe nor the date certifies a bar.
        remaining = 5000 * len(source_names) + 1
        if self._available_at is None:
            yield from self._latest_candidate_window(
                instrument, source_names, date.min, end_date, remaining, max_rows, observed_only=observed_only,
            )
            return
        models = (MarketDailyPrice, MarketDailyPriceRevision)
        dates = set()
        for model in models:
            dates.update(day for (day,) in self._db.query(model.trade_date).filter(
                model.stock_id == instrument.symbol, model.trade_date <= end_date,
            ).distinct().order_by(model.trade_date.desc()).limit(max_rows))
        if not dates:
            return
        lower = sorted(dates, reverse=True)[:max_rows][-1]
        for row in self._latest_candidate_window(instrument, source_names, lower, end_date, remaining, max_rows, observed_only=observed_only):
            remaining -= 1
            yield row
        # Missing or unqualified latest dates still get the original history
        # search, preserving its total row bound and all eligibility checks.
        if remaining and len(dates) >= max_rows and lower > date.min:
            yield from self._latest_candidate_window(
                instrument, source_names, date.min, date.fromordinal(lower.toordinal() - 1), remaining, max_rows, observed_only=observed_only,
            )

    def _latest_candidate_window(self, instrument, source_names, first_date, last_date, row_limit, max_rows, *, observed_only=False):
        price = self._price_rows(symbols=(instrument.symbol,), start_date=first_date, end_date=last_date)
        query = (
            self._db.query(
                price,
                RawFetchResult,
                SourceRegistry,
                MarketDailyPriceLineage,
            )
            .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS))
            .outerjoin(RawFetchResult, RawFetchResult.id == price.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == price.source_id)
            .outerjoin(
                MarketDailyPriceLineage,
                MarketDailyPriceLineage.daily_price_id == price.id,
            )
            .filter(price.stock_id == instrument.symbol)
            .filter(price.trade_date <= last_date)
            .filter(SourceRegistry.source_name.in_(source_names))
        )
        if self._available_at is not None:
            query = query.filter(
                or_(
                    RawFetchResult.fetched_at <= self._available_at,
                    and_(
                        RawFetchResult.id.is_(None),
                        price.updated_at <= self._available_at,
                    ),
                )
            )
        if observed_only:
            # The horizon includes observed gaps. Avoid decoding ORM entities or
            # receipt bodies merely to locate the first day of the subsequent read.
            query = query.with_entities(
                price.trade_date, price.source_id, RawFetchResult.source_id,
                RawFetchResult.status_code, RawFetchResult.error_message,
                RawFetchResult.content_hash, RawFetchResult.fetched_at,
            )
        return (
            query.order_by(price.trade_date.desc(), price.id.desc())
            .filter(price.trade_date >= first_date)
            .limit(row_limit)
            .yield_per(min(max_rows, 256))
        )

    def _replayed_daily_row_matches(self, instrument, row, raw_result, source, replayed_receipts):
        if (raw_result is not None and (instrument.venue == "TWSE" or self._price_only_research and instrument.venue == "TPEX")
                and instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}
                and row.source_id == raw_result.source_id and row.raw_result_id == raw_result.id and raw_result.status_code == 200
                and not raw_result.error_message and raw_result.content_hash
                and row.canonical_market in {None, "TW"} and row.venue in {None, instrument.venue}
                and row.instrument_type in {None, instrument.instrument_type.value}
                and row.official is not False and row.authority in {None, "exchange"}
                and row.finalization in {None, "final", "corrected"}
                and row.release_status in {None, "released"} and row.derivation_kind is None
                and row.reconciliation_status != "mismatched"
                and raw_result.parser_version in _REPLAYABLE_DAILY_PARSERS
                and _as_aware_utc(raw_result.fetched_at) >= taiwan_daily_price_release_at(row.trade_date)):
            receipt_key = _daily_replay_key(raw_result, source, instrument.symbol, row.trade_date)
            if receipt_key not in replayed_receipts:
                replayed_receipts[receipt_key] = _replay_daily_receipt(
                    raw_result, source.source_name, instrument.symbol, row.trade_date)
            proof = replayed_receipts[receipt_key].get(row.trade_date)
            return proof is not None and all(
                _decimal(proof[key]) == _decimal(getattr(row, key)) if proof.get(key) is not None
                and getattr(row, key) is not None else proof.get(key) is getattr(row, key)
                for key in ("open_price", "high_price", "low_price", "close_price",
                            "trade_volume", "trade_value", "transaction_count", "price_change"))
        return False

    def latest_candidate_start_date(
        self,
        *,
        instrument: InstrumentKey,
        end_date: date,
        max_rows: int,
        include_observed_history: bool = False,
    ) -> date | None:
        """Return the exact lower bound for a latest-N cache read.

        The normal candidate reader intentionally fails closed when a caller
        supplies a date range containing more rows than ``max_rows``.  Default
        latest reads therefore discover a precise persisted lower bound first,
        rather than guessing a calendar multiplier or silently truncating.
        """

        if max_rows < 1 or max_rows > 5000:
            raise ValueError("Taiwan daily read max_rows must be between 1 and 5000")
        if self._latest_batch is not None:
            if max_rows != 1:
                raise ValueError("preloaded latest daily supports max_rows=1 only")
            return self._latest_batch_dates.get(instrument.symbol)
        bindings = _bindings_for_instrument(instrument)
        source_names = tuple(item.source_name for item in bindings)
        binding_by_source = {item.source_name: item for item in bindings}
        if (include_observed_history and max_rows > 1 and not self._allow_early_regular
                and instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}):
            # Every final stock/ETF receipt must satisfy these observation
            # requirements. Qualification of the bars themselves stays in the
            # canonical read; an early regular receipt needs the full path below.
            dates = set()
            for day, source_id, raw_source_id, status, error, digest, fetched_at in self._latest_candidate_rows(
                instrument, end_date, source_names, max_rows, observed_only=True,
            ):
                if (raw_source_id == source_id and status == 200 and not error and digest
                        and fetched_at is not None and _as_aware_utc(fetched_at) >= taiwan_daily_price_release_at(day)):
                    dates.add(day)
                    if len(dates) == max_rows:
                        return day
            return min(dates, default=None)
        rows = self._latest_candidate_rows(instrument, end_date, source_names, max_rows)
        replayed = self._receipt_replays if self._receipt_replays is not None else {}
        eligible_dates: list[date] = []
        seen_dates: set[date] = set()
        observed_dates: set[date] = set()
        for row, raw, source, lineage in rows:
            # A historical receipt can establish the calculation horizon even when
            # its volume/qualification prevents the bar from entering the series.
            if (include_observed_history and max_rows > 1
                    and instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}
                    and raw is not None and raw.source_id == row.source_id
                    and raw.status_code == 200 and not raw.error_message and raw.content_hash
                    and _as_aware_utc(raw.fetched_at) >= taiwan_daily_price_release_at(row.trade_date)):
                observed_dates.add(row.trade_date)
                if len(observed_dates) >= max_rows:
                    # This caller requested a horizon including observed gaps.
                    # Expanding through rejected history can overflow its next read.
                    return row.trade_date
            if row.trade_date in seen_dates:
                continue
            binding = binding_by_source.get(source.source_name)
            component_hashes: tuple[str, ...] = ()
            if lineage is not None and lineage.component_content_hashes_json:
                try:
                    component_hashes = tuple(
                        str(value)
                        for value in json.loads(
                            lineage.component_content_hashes_json
                        )
                        if str(value)
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    component_hashes = ()
            eligible = bool(
                binding is not None
                and (
                    (
                        binding.materialized
                        and raw is None
                        and row.raw_result_id is None
                        and row.canonical_market == Market.TW.value
                        and row.venue == instrument.venue
                        and row.instrument_type == InstrumentType.INDEX.value
                        and row.finalization in {"final", "corrected"}
                        and row.authority == binding.authority.value
                        and row.official is False
                        and row.derivation_kind == TPEX_DERIVED_DAILY_KIND
                        and row.aggregation_version
                        == TPEX_DERIVED_DAILY_MATERIALIZATION_VERSION
                        and lineage is not None
                        and lineage.evidence_kind == "materialized"
                        and lineage.source_interval == "5s"
                        and lineage.materialization_version
                        == TPEX_DERIVED_DAILY_MATERIALIZATION_VERSION
                        and component_hashes
                        and lineage.lineage_digest
                    )
                    or (
                        not binding.materialized
                        and raw is not None
                        and (
                            instrument.instrument_type is not InstrumentType.INDEX
                            or (
                                row.canonical_market == Market.TW.value
                                and row.venue == instrument.venue
                                and row.instrument_type
                                == InstrumentType.INDEX.value
                                and row.authority == binding.authority.value
                                and row.official is True
                                and row.release_status == "released"
                            )
                        )
                        and _receipt_is_release_qualified(
                            trade_date=row.trade_date,
                            fetched_at=raw.fetched_at,
                            instrument_type=instrument.instrument_type,
                            price=row, source_name=source.source_name, receipt=raw,
                            allow_early_regular=self._allow_early_regular,
                        )
                    )
                )
            )
            if not eligible and binding and not binding.materialized and max_rows == 1:
                eligible = self._replayed_daily_row_matches(instrument, row, raw, source, replayed)
            if not eligible:
                continue
            seen_dates.add(row.trade_date)
            eligible_dates.append(row.trade_date)
            if len(eligible_dates) >= max_rows:
                break
        if observed_dates and len(eligible_dates) < max_rows:
            return min(observed_dates | seen_dates)
        return eligible_dates[-1] if eligible_dates else None

    def has_qualified_final_row(self, *, row: MarketDailyPrice, instrument: InstrumentKey) -> bool:
        """Protect only this canonical row with a healthy qualified receipt.

        Release time alone cannot qualify legacy OHLC/lineage. Reuse the normal
        candidate conversion (including BarObservation validation), without
        selecting another source or calling the Gateway/acquisition owner.
        """
        raw = self._db.get(RawFetchResult, row.raw_result_id)
        if (raw is None or raw.source_id != row.source_id or raw.status_code != 200
                or raw.error_message or not raw.content_hash):
            return False
        stored = self.load_daily_bars(DailyBarCandidateQuery(
            instrument=instrument, start_date=row.trade_date, end_date=row.trade_date, max_rows=1))
        return any(
            row_id == row.id and bar.lineage.raw_receipt_id == f"raw_fetch_result:{raw.id}"
            and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
            and "OFFICIAL_FINAL_PENDING" not in bar.limitations
            for series in stored.series for row_id, bar in zip(series.storage_row_ids, series.bars, strict=True)
        )

    def _stored_daily_rows(self, instrument, start, end, sources, limit):
        price = self._price_rows(symbols=(instrument.symbol,), start_date=start, end_date=end)
        stored_query = (
            self._db.query(
                price,
                RawFetchResult,
                SourceRegistry,
                MarketDailyPriceLineage,
            )
            .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS))
            .outerjoin(
                RawFetchResult,
                RawFetchResult.id == price.raw_result_id,
            )
            .join(SourceRegistry, SourceRegistry.id == price.source_id)
            .outerjoin(
                MarketDailyPriceLineage,
                MarketDailyPriceLineage.daily_price_id == price.id,
            )
            .filter(price.stock_id == instrument.symbol)
            .filter(price.trade_date >= start)
            .filter(price.trade_date <= end)
            .filter(SourceRegistry.source_name.in_(sources))
        )
        if self._available_at is not None:
            stored_query = stored_query.filter(
                or_(
                    RawFetchResult.fetched_at <= self._available_at,
                    and_(
                        RawFetchResult.id.is_(None),
                        price.updated_at <= self._available_at,
                    ),
                )
            )
        page = stored_query.order_by(price.trade_date.asc(), price.id.asc()).limit(limit)
        if price is not MarketDailyPrice:
            return history_daily_revisions(page, MarketDailyPrice, MarketDailyPriceRevision, end)
        return history_rows(page, region="TW", start=start, end=end, anchor=price.trade_date,
                            slots=[(0, price), (3, MarketDailyPriceLineage)])

    def _daily_rows_for_window(self, query, sources):
        instrument = query.instrument
        start, end = query.start_date, query.end_date
        limit = query.max_rows * len(sources) + 128
        cache = self._request_reads
        key = ("daily_storage_rows", id(self._db), self._available_at, instrument.symbol, instrument.venue,
               instrument.instrument_type, sources)
        previous = cache.get(key) if cache is not None else None
        if self._latest_batch is not None:
            rows = self._latest_batch.get(instrument.symbol, [])
        elif previous and previous[0] <= end and previous[1] >= start:
            covered_start, covered_end, saved = previous
            rows = [row for row in saved if start <= row[0].trade_date <= end]
            if start < covered_start:
                rows = self._stored_daily_rows(instrument, start, covered_start - timedelta(days=1), sources, limit + 1) + rows
            if end > covered_end and len(rows) <= limit:
                rows.extend(self._stored_daily_rows(instrument, covered_end + timedelta(days=1), end, sources, limit + 1))
        else:
            rows = self._stored_daily_rows(instrument, start, end, sources, limit + 1)
        if len(rows) > limit:
            raise CandidateReadLimitExceeded(
                "daily candidate read exceeded max_rows; narrow the requested range"
            )
        if cache is not None and self._latest_batch is None and (not previous or start < previous[0] or end > previous[1]):
            cache[key] = (start, end, rows)
        return rows

    def load_daily_bars(self, query: DailyBarCandidateQuery) -> DailyBarCandidateRead:
        instrument = query.instrument
        bindings = _bindings_for_instrument(instrument)
        binding_by_source = {item.source_name: item for item in bindings}
        rows = self._daily_rows_for_window(query, tuple(binding_by_source))

        # Request-local only. Many daily rows point to the same monthly receipt.
        replayed_receipts = self._receipt_replays if self._receipt_replays is not None else {}

        # Load legacy payloads by their referenced primary keys. Fetching each
        # deferred URL and body separately issued hundreds of SELECTs per stock.
        replay_ids = {
            raw.id for row, raw, source, _ in rows if raw is not None
            and _daily_replay_key(raw, source, instrument.symbol, row.trade_date) not in replayed_receipts
            and (instrument.venue == "TWSE" or self._price_only_research)
            and instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF}
            and raw.source_id == row.source_id and raw.status_code == 200 and raw.content_hash
            and raw.parser_version in _REPLAYABLE_DAILY_PARSERS
            and not _receipt_is_release_qualified(trade_date=row.trade_date, fetched_at=raw.fetched_at,
                instrument_type=instrument.instrument_type, price=row, source_name=source.source_name,
                receipt=raw, allow_early_regular=self._allow_early_regular)
        }
        if replay_ids:
            self._db.query(RawFetchResult).options(load_only(
                RawFetchResult.raw_text, RawFetchResult.url,
            )).filter(RawFetchResult.id.in_(replay_ids)).all()
        bars_by_source: dict[str, list[BarObservation]] = {}
        storage_ids_by_source: dict[str, list[int]] = {}
        raw_ids_by_source: dict[str, list[int | None]] = {}
        priority_by_source: dict[str, int] = {}
        rejections: list[CandidateRowRejection] = []
        for row, raw_result, source, materialized_lineage in rows:
            binding = binding_by_source.get(source.source_name)
            if binding is None:
                continue
            priority_by_source[source.source_name] = max(int(source.priority), 0)
            replayed = False
            price_only = False
            component_hashes: tuple[str, ...] = ()
            if binding.materialized:
                try:
                    component_hashes = tuple(
                        str(value)
                        for value in json.loads(
                            materialized_lineage.component_content_hashes_json
                            if materialized_lineage is not None
                            else "[]"
                        )
                        if str(value)
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    component_hashes = ()
                materialized_valid = bool(
                    raw_result is None
                    and row.raw_result_id is None
                    and row.canonical_market == Market.TW.value
                    and row.venue == instrument.venue
                    and row.instrument_type == InstrumentType.INDEX.value
                    and row.authority == AuthorityClass.DERIVED.value
                    and row.finalization in {"final", "corrected"}
                    and row.official is False
                    and row.derivation_kind == TPEX_DERIVED_DAILY_KIND
                    and row.aggregation_version
                    == TPEX_DERIVED_DAILY_MATERIALIZATION_VERSION
                    and materialized_lineage is not None
                    and materialized_lineage.evidence_kind == "materialized"
                    and materialized_lineage.source_interval == "5s"
                    and materialized_lineage.materialization_version
                    == TPEX_DERIVED_DAILY_MATERIALIZATION_VERSION
                    and component_hashes
                    and materialized_lineage.lineage_digest
                )
                if not materialized_valid:
                    rejections.append(
                        CandidateRowRejection(
                            provider=binding.provider,
                            source=source.source_name,
                            storage_row_id=row.id,
                            raw_result_id=None,
                            event_date=row.trade_date,
                            reason_code="DAILY_MATERIALIZED_LINEAGE_INVALID",
                        )
                    )
                    continue
            elif raw_result is not None and raw_result.source_id != row.source_id:
                rejections.append(CandidateRowRejection(
                    provider=binding.provider, source=source.source_name,
                    storage_row_id=row.id, raw_result_id=raw_result.id,
                    event_date=row.trade_date, reason_code="DAILY_LINEAGE_IDENTITY_MISMATCH",
                ))
                continue
            elif raw_result is None or not _receipt_is_release_qualified(
                trade_date=row.trade_date,
                fetched_at=raw_result.fetched_at,
                instrument_type=instrument.instrument_type,
                price=row, source_name=source.source_name, receipt=raw_result,
                allow_early_regular=self._allow_early_regular,
            ):
                replayed = self._replayed_daily_row_matches(instrument, row, raw_result, source, replayed_receipts)
                price_only = replayed and instrument.venue == "TPEX"
                if not replayed:
                    rejections.append(
                        CandidateRowRejection(
                            provider=binding.provider,
                            source=source.source_name,
                            storage_row_id=row.id,
                            raw_result_id=(
                                raw_result.id if raw_result is not None else None
                            ),
                            event_date=row.trade_date,
                            reason_code=("DAILY_RECEIPT_PREDATES_RELEASE" if raw_result is None or
                                    _as_aware_utc(raw_result.fetched_at) < taiwan_daily_price_release_at(row.trade_date)
                                    else "DAILY_FULL_SHARES_OR_RELEASE_UNQUALIFIED"),
                        )
                    )
                    continue
            if (
                not binding.materialized
                and instrument.instrument_type is InstrumentType.INDEX
                and (
                row.canonical_market != Market.TW.value
                or row.venue != instrument.venue
                or row.instrument_type != InstrumentType.INDEX.value
                or row.authority != binding.authority.value
                or row.official is not True
                or row.release_status != "released"
                )
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=binding.provider,
                        source=source.source_name,
                        storage_row_id=row.id,
                        raw_result_id=(
                            raw_result.id if raw_result is not None else None
                        ),
                        event_date=row.trade_date,
                        reason_code="DAILY_CANONICAL_IDENTITY_INVALID",
                    )
                )
                continue
            if str(source.reliability_level or "").strip().lower() not in (
                _TRUSTED_OFFICIAL_RELIABILITY
            ):
                rejections.append(
                    CandidateRowRejection(
                        provider=binding.provider,
                        source=source.source_name,
                        storage_row_id=row.id,
                        raw_result_id=(
                            raw_result.id if raw_result is not None else None
                        ),
                        event_date=row.trade_date,
                        reason_code="DAILY_SOURCE_RELIABILITY_UNTRUSTED",
                    )
                )
                continue
            missing_fields = _missing_ohlc(row)
            if missing_fields:
                rejections.append(
                    CandidateRowRejection(
                        provider=binding.provider,
                        source=source.source_name,
                        storage_row_id=row.id,
                        raw_result_id=(
                            raw_result.id if raw_result is not None else None
                        ),
                        event_date=row.trade_date,
                        reason_code="MISSING_REQUIRED_OHLC",
                        missing_fields=missing_fields,
                    )
                )
                continue

            start_at = datetime.combine(row.trade_date, time(9, 0), tzinfo=TAIWAN_TZ)
            currency = self._turnover_currency(instrument.instrument_type, instrument.symbol, instrument.venue, row.trade_date, row.stock_name)
            end_at = datetime.combine(row.trade_date, time(13, 30), tzinfo=TAIWAN_TZ)
            raw_contract_version = (
                materialized_lineage.materialization_version
                if binding.materialized and materialized_lineage is not None
                else (raw_result.parser_version or source.parser_type)
                if raw_result is not None
                else source.parser_type
            )
            try:
                bar = BarObservation(
                    instrument=instrument,
                    lineage=SourceLineage(
                        provider=binding.provider,
                        source=source.source_name,
                        authority=binding.authority,
                        raw_contract_version=raw_contract_version,
                        event_at=end_at,
                        fetched_at=(
                            _as_aware_utc(raw_result.fetched_at)
                            if raw_result is not None
                            else _as_aware_utc(row.updated_at)
                        ),
                        cache_hit=True,
                        observation_id=f"market_daily_price:{row.id}",
                        raw_receipt_id=(
                            f"raw_fetch_result:{raw_result.id}"
                            if raw_result is not None
                            else None
                        ),
                        content_hash=(
                            raw_result.content_hash
                            if raw_result is not None
                            else materialized_lineage.lineage_digest
                        ),
                        component_content_hashes=(raw_result.content_hash,) if replayed else component_hashes,
                        materialization_version=(
                            materialized_lineage.materialization_version
                            if binding.materialized
                            and materialized_lineage is not None
                            else "tw.official_daily.receipt_replay.v1" if replayed else None
                        ),
                    ),
                    interval="1d",
                    start_at=start_at,
                    end_at=end_at,
                    open_price=_decimal(row.open_price),
                    high_price=_decimal(row.high_price),
                    low_price=_decimal(row.low_price),
                    close_price=_decimal(row.close_price),
                    volume=(
                        Quantity(
                            value=Decimal(row.trade_volume),
                            unit=QuantityUnit.SHARE,
                        )
                        if row.trade_volume is not None and not price_only
                        else None
                    ),
                    volume_status=(
                        "not_applicable"
                        if instrument.instrument_type is InstrumentType.INDEX
                        else "observed"
                        if row.trade_volume is not None and not price_only
                        else "missing"
                    ),
                    price_basis="raw",
                    instrument_name=row.stock_name,
                    turnover_value=(
                        Decimal(row.trade_value)
                        if row.trade_value is not None and not price_only and currency
                        else None
                    ),
                    turnover_currency=(
                        currency if row.trade_value is not None and not price_only else None
                    ),
                    trade_count=row.transaction_count if not price_only else None,
                    price_change=(
                        _decimal(row.price_change)
                        if row.price_change is not None
                        else None
                    ),
                    finalization=(
                        BarFinalization(row.finalization)
                        if row.finalization
                        else BarFinalization.FINAL if replayed else BarFinalization.UNKNOWN
                    ),
                    derivation_kind=row.derivation_kind,
                    limitations=(("TPEX_MONTHLY_FULL_SHARES_UNAVAILABLE" if raw_result.parser_version == "tpex_trading_stock_v1"
                                  else "TPEX_PRICE_REPLAY_FULL_SHARES_UNQUALIFIED"),) if price_only else TAIWAN_DAILY_REGULAR_LIMITATIONS if row.release_status == TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE else (
                        TAIWAN_DAILY_REGULAR_LIMITATIONS[-1:] if row.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE else ()
                    ),
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(
                    CandidateRowRejection(
                        provider=binding.provider,
                        source=source.source_name,
                        storage_row_id=row.id,
                        raw_result_id=(
                            raw_result.id if raw_result is not None else None
                        ),
                        event_date=row.trade_date,
                        reason_code="INVALID_CANONICAL_BAR",
                    )
                )
                continue

            bars_by_source.setdefault(source.source_name, []).append(bar)
            storage_ids_by_source.setdefault(source.source_name, []).append(row.id)
            raw_ids_by_source.setdefault(source.source_name, []).append(
                raw_result.id if raw_result is not None else None
            )

        if any(len(values) > query.max_rows for values in bars_by_source.values()):
            raise CandidateReadLimitExceeded(
                "daily candidate read exceeded max_rows; narrow the requested range"
            )

        series = tuple(
            PersistedBarSeries(
                provider=binding_by_source[source_name].provider,
                source=source_name,
                authority=binding_by_source[source_name].authority,
                provider_priority=priority_by_source.get(source_name, 100),
                bars=tuple(bars),
                storage_row_ids=tuple(storage_ids_by_source[source_name]),
                raw_result_ids=tuple(raw_ids_by_source[source_name]),
            )
            for source_name, bars in bars_by_source.items()
            if bars
        )
        result = DailyBarCandidateRead(
            query=query,
            series=series,
            rejections=tuple(rejections),
            rows_examined=len(rows),
            rows_accepted=sum(len(values) for values in bars_by_source.values()),
        )
        if self._capture_daily_candidate_read:
            self._capture_daily_candidate_read = False
            accepted = {row_id for series in result.series for row_id in series.storage_row_ids}
            accepted.update(item.storage_row_id for item in rejections if item.reason_code == "MISSING_REQUIRED_OHLC")
            activity = self._activity_by_date(instrument, ((row, raw, source) for row, raw, source, _ in rows
                                                            if row.id in accepted))
            self._daily_candidate_handoff = (id(self._db), self._available_at, result, activity)
        return result

    @staticmethod
    def _activity_by_date(instrument, rows):
        from app.market.tw_daily_day_state import TaiwanDailyEvidence
        bindings = {item.source_name: item for item in _bindings_for_instrument(instrument) if not item.materialized}
        activity = {}
        for row, raw, source in rows:
            if raw is None or raw.status_code != 200 or raw.error_message or not raw.content_hash:
                continue
            binding = bindings.get(source.source_name)
            if binding is None:
                continue
            activity.setdefault(row.trade_date, []).append(TaiwanDailyEvidence(
                trade_date=row.trade_date, all_prices_missing=len(_missing_ohlc(row)) == 4,
                volume=row.trade_volume, trade_value=row.trade_value, transaction_count=row.transaction_count,
                lineage=SourceLineage(provider=binding.provider, source=source.source_name,
                    authority=AuthorityClass.EXCHANGE, fetched_at=_as_aware_utc(raw.fetched_at),
                    raw_receipt_id=f"raw_fetch_result:{raw.id}", content_hash=raw.content_hash,
                    observation_id=f"market_daily_price:{row.id}", cache_hit=True)))
        return activity

    def replay_unpriced_day_activity(self, instrument, day, available):
        """Replay unpriced activity from the exact official full-share report."""
        from app.market.providers.tw_official_daily import (
            FULL_SHARE_ACTIVITY_DESCRIPTORS, TPEX_DATED_DAILY_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID,
            source_name_for_resource,
        )
        from app.market.tw_daily_day_state import TaiwanDailyEvidence

        resource = {"TWSE": TWSE_RWD_DAILY_RESOURCE_ID, "TPEX": TPEX_DATED_DAILY_RESOURCE_ID}.get(instrument.venue)
        if resource is None or instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
            return ()
        raw = self._stored_daily_report_rows(resource, day, since=taiwan_daily_price_release_at(day), as_of=available).first()
        if raw is None or not self.verifies_report(raw, resource, day):
            return ()
        try:
            activity = _unpriced_activity_in_verified_report(raw, resource, day, instrument.symbol)
        except (TypeError, ValueError):
            return ()
        if activity is None:
            return ()
        volume, value, count = activity
        descriptor = FULL_SHARE_ACTIVITY_DESCRIPTORS[resource]
        return (TaiwanDailyEvidence(trade_date=day, all_prices_missing=True, volume=volume, trade_value=value,
            transaction_count=count, lineage=SourceLineage(provider=descriptor.provider_key,
                source=source_name_for_resource(resource), authority=AuthorityClass.EXCHANGE,
                fetched_at=_as_aware_utc(raw.fetched_at), raw_contract_version=raw.parser_version,
                raw_receipt_id=f"raw_fetch_result:{raw.id}", content_hash=raw.content_hash,
                observation_id=f"official_daily_activity:{raw.id}:{instrument.symbol}:{day}", cache_hit=True)),)


    def unpriced_regular_session(self, state, *, available_at):
        """Dated regular-board evidence only. Do not change all-share day semantics."""
        from app.market.tw_daily_day_state import TaiwanDailyState
        if state.state not in {TaiwanDailyState.VERIFIED_NO_TRADE, TaiwanDailyState.TRADE_ACTIVITY_WITHOUT_PRICE}:
            return None
        instrument, day = state.instrument, state.trade_date
        rows = self.replay_unpriced_day_activity(instrument, day, available_at)
        if len(rows) != 1 or not rows[0].all_prices_missing:
            return None
        row = rows[0]
        proof = {"symbol": instrument.symbol, "venue": instrument.venue, "trade_date": day.isoformat(),
                 "scope": "regular_board_lot_ohlc", "receipt_id": row.lineage.raw_receipt_id,
                 "sha256": row.lineage.content_hash}
        if state.state == TaiwanDailyState.VERIFIED_NO_TRADE:
            return {**proof, "reason": "VERIFIED_NO_TRADE"} if row.zero_activity else None
        reports = {lane: self.odd_lot_activity(instrument.venue, day, lane, as_of=available_at)
                   for lane in ("intraday", "after")}
        totals = (row.volume, row.trade_value, row.transaction_count)
        lanes = verified_odd_lot_only(instrument.symbol, totals, reports)
        if lanes:
            return {**proof, "reason": "VERIFIED_ODD_LOT_ONLY", "lanes": lanes}
        return None

    def resolve_daily_days(self, *, instrument, start_date, end_date, resolved_bars, max_rows: int = 5000,
                           replay_missing_activity: bool = False):
        """Read official activity and event evidence; resolve one state per date."""
        from datetime import timedelta
        from app.market.trading_calendar import has_taiwan_calendar_year, is_taiwan_trading_day
        from app.market.tw_corporate_events import (
            read_taiwan_instrument_event_evidence, resolve_taiwan_historical_status,
            daily_price_basis_reader, taiwan_historical_status_inputs,
        )
        from app.market.tw_daily_day_state import resolve_taiwan_daily_day_state
        available = (_as_aware_utc(self._available_at) if self._available_at else datetime.now(timezone.utc))
        # Reports and indicators read overlapping daily windows. Keep detached
        # instrument-day evidence under the same request, database and PIT cutoff.
        cache = self._request_reads
        evidence_key = ("instrument_day_evidence", self._db.get_bind(), instrument, available) if cache is not None else None
        if cache is not None and evidence_key in cache:
            events, day_cache = cache[evidence_key]
        else:
            events = read_taiwan_instrument_event_evidence(instrument=instrument, available_at=available)
            day_cache = {}
            if cache is not None:
                cache[evidence_key] = (events, day_cache)
        query = DailyBarCandidateQuery(
            instrument=instrument, start_date=start_date, end_date=end_date, max_rows=max_rows)
        captured = self._daily_candidate_handoff
        self._daily_candidate_handoff = None
        if (captured is not None and self._available_at is not None
                and captured[:2] == (id(self._db), self._available_at) and captured[2].query == query):
            activity = captured[3]
        else:
            # Compute activity from the same qualified rows even outside a gateway scope.
            with self.completed_daily_candidate_read_scope():
                self.load_daily_bars(query)
                activity = self._daily_candidate_handoff[3]
        prices = {}
        for bar in resolved_bars:
            prices.setdefault(bar.start_at.astimezone(TAIWAN_TZ).date(), []).append(bar)
        states = []
        def detach_inputs(state):
            # All other fields are frozen scalars/models. These dictionaries
            # are public diagnostic data and may be annotated by a caller.
            if not state.status_missing_inputs and not state.price_basis.missing_inputs:
                return state
            return state.model_copy(update={
                "status_missing_inputs": deepcopy(state.status_missing_inputs),
                "price_basis": state.price_basis.model_copy(update={"missing_inputs": deepcopy(state.price_basis.missing_inputs)}),
            })
        from functools import cache as memoize
        trading_day = memoize(is_taiwan_trading_day)
        known_calendar = memoize(has_taiwan_calendar_year)
        price_basis = daily_price_basis_reader(events)
        day = start_date
        while day <= end_date:
            day_prices = tuple(prices.get(day, ()))
            day_activity = tuple(activity.get(day, ()))
            # Changes to either canonical input invalidate the earlier result.
            # Empty days can require a separate event/activity read; always resolve those.
            state_key = (day, day_prices, day_activity) if cache is not None and (day_prices or day_activity) else None
            if state_key is not None and state_key in day_cache:
                states.append(detach_inputs(day_cache[state_key]))
                day += timedelta(days=1)
                continue
            prior = day - timedelta(days=1)
            while prior > day - timedelta(days=14) and not trading_day(prior):
                prior -= timedelta(days=1)
            basis = price_basis(prior_date=prior, trade_date=day)
            market_open = trading_day(day) if known_calendar(day.year) else None
            if (market_open and not day_prices and not day_activity
                    and (basis.status == "changed" or replay_missing_activity)):
                day_activity = self.replay_unpriced_day_activity(instrument, day, available)
            states.append(resolve_taiwan_daily_day_state(
                instrument=instrument, trade_date=day,
                market_open=market_open,
                statuses=resolve_taiwan_historical_status(events, instrument=instrument, trade_date=day),
                prices=day_prices, daily=day_activity,
                price_basis=basis,
                status_missing_inputs=tuple(taiwan_historical_status_inputs(events, start=day, end=day)),
                limitations=tuple(dict.fromkeys(issue["reason"] for issue in events.get("scoped_issues", ())
                    if (not issue["from_date"] or issue["from_date"] <= str(day))
                    and (not issue["to_date"] or issue["to_date"] >= str(day))))))
            if state_key is not None:
                day_cache[state_key] = detach_inputs(states[-1])
            day += timedelta(days=1)
        return tuple(states)

    def complete_no_trade_bars(self, *, resolved_bars, day_states):
        """Derive only verified zero-activity days with a safe event price basis.

        This read projection never changes MarketDailyPrice. Suspension and
        activity-without-price never enter this derivation.
        """
        from hashlib import sha256
        from app.market.tw_daily_day_state import TaiwanDailyState
        output = {bar.start_at.astimezone(TAIWAN_TZ).date(): bar for bar in resolved_bars}
        states = []
        prior_session = None
        for state in day_states:
            day = state.trade_date
            if state.state is TaiwanDailyState.VERIFIED_NO_TRADE and day not in output:
                blockers = list(state.blockers)
                prior = output.get(prior_session)
                reference = state.price_basis.reference_price
                canonical_prior = (prior is not None and prior.price_basis == "raw" and
                    prior.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED})
                activity = next(iter(state.zero_activity_lineage), None)
                components = state.lineage
                if reference is not None:
                    if (canonical_prior and state.price_basis.reference_preclose is not None
                            and prior.close_price != state.price_basis.reference_preclose):
                        blockers.append("OFFICIAL_PRECLOSE_CONFLICT")
                    value = reference
                    method = "tw.daily.zero_trade_event_reference.v1"
                    kind = "official_zero_trade_event_reference"
                    limitations = ("DERIVED_OFFICIAL_REFERENCE_NOT_AN_EXECUTED_PRICE",)
                else:
                    if not canonical_prior:
                        blockers.append("PRIOR_CANONICAL_CLOSE_MISSING")
                    value = prior.close_price if canonical_prior else None
                    if canonical_prior:
                        components = (*components, prior.lineage)
                    method = "tw.daily.zero_trade_carry.v1"
                    kind = "official_zero_trade_carry_forward"
                    limitations = ("DERIVED_PREVIOUS_CLOSE_NOT_AN_EXECUTED_PRICE",
                                   f"PRIOR_CANONICAL_OBSERVATION:{prior.lineage.observation_id}" if prior else "")
                if activity is None or not all(item.content_hash for item in components):
                    blockers.append("ZERO_TRADE_LINEAGE_MISSING" if reference is not None else "PRIOR_CANONICAL_LINEAGE_MISSING")
                if not blockers and value is not None:
                    hashes = tuple(dict.fromkeys(item.content_hash for item in components))
                    lineage = SourceLineage(provider="omi",
                        source="tw.daily.zero_trade_event_reference" if reference is not None else "tw.daily.zero_trade_carry",
                        authority=AuthorityClass.DERIVED,
                        event_at=datetime.combine(day, time(13, 30), tzinfo=TAIWAN_TZ),
                        fetched_at=max((item.fetched_at for item in components if item.fetched_at), default=None),
                        cache_hit=True, observation_id=f"zero_trade:{activity.observation_id}",
                        raw_receipt_id=activity.raw_receipt_id,
                        content_hash=sha256("|".join((method, str(value), *hashes)).encode()).hexdigest(),
                        component_content_hashes=hashes, materialization_version=method)
                    currency = prior.turnover_currency if prior else None
                    output[day] = BarObservation(instrument=state.instrument, lineage=lineage, interval="1d",
                        start_at=datetime.combine(day, time(9), tzinfo=TAIWAN_TZ), end_at=lineage.event_at,
                        open_price=value, high_price=value, low_price=value, close_price=value,
                        volume=Quantity(value=Decimal(0), unit=QuantityUnit.SHARE), volume_status="observed",
                        turnover_value=Decimal(0) if currency else None, turnover_currency=currency,
                        trade_count=0, price_change=None if reference is not None else Decimal(0),
                        price_basis="raw", finalization=BarFinalization.FINAL,
                        derivation_kind=kind, limitations=limitations)
                state = state.model_copy(update={"blockers": tuple(dict.fromkeys(blockers))})
            states.append(state)
            # Even a suspension can carry a basis-changing event. Never jump it.
            if state.market_open is not False:
                prior_session = day
        return [output[day] for day in sorted(output)], tuple(states)

    def outward_state_metadata(
        self,
        observation_ids: tuple[str, ...],
    ) -> dict[str, dict[str, object | None]]:
        row_ids: list[int] = []
        for observation_id in observation_ids:
            if not observation_id.startswith("market_daily_price:"):
                continue
            try:
                row_ids.append(int(observation_id.rsplit(":", 1)[1]))
            except ValueError:
                continue
        if not row_ids:
            return {}
        price = self._price_rows(row_ids=row_ids)
        rows = (
            self._db.query(price)
            .filter(price.id.in_(row_ids))
            .all()
        )
        reconciliations = (
            self._db.query(MarketDailyPriceReconciliation)
            .filter(MarketDailyPriceReconciliation.daily_price_id.in_(row_ids))
        )
        if self._available_at is not None:
            reconciliations = reconciliations.filter(MarketDailyPriceReconciliation.checked_at <= self._available_at)
        reconciliations = (
            reconciliations
            .order_by(
                MarketDailyPriceReconciliation.checked_at.desc(),
                MarketDailyPriceReconciliation.id.desc(),
            )
            .all()
        )
        latest_by_row: dict[int, MarketDailyPriceReconciliation] = {}
        for item in reconciliations:
            latest_by_row.setdefault(item.daily_price_id, item)
        return {
            f"market_daily_price:{row.id}": {
                "official": row.official,
                "release_status": row.release_status,
                "reconciliation_status": (
                    latest_by_row[row.id].status
                    if row.id in latest_by_row
                    else row.reconciliation_status
                ),
                "persisted": True,
                "source_interval": "1d",
            }
            for row in rows
        }

    def load_market_universe(
        self, *, trade_date: date, include_etf: bool = False,
        venue: str | None = None, symbols: tuple[str, ...] | None = None,
        max_rows: int = 5000,
    ) -> TaiwanOfficialDailyUniverseRead:
        return self.load_market_universe_history(
            trade_dates=(trade_date,), include_etf=include_etf,
            venue=venue, symbols=symbols, max_rows=max_rows,
        )[trade_date]

    def load_market_universe_history(
        self,
        *,
        trade_dates: tuple[date, ...],
        include_etf: bool = False,
        venue: str | None = None,
        symbols: tuple[str, ...] | None = None,
        max_rows: int = 5000,
    ) -> dict[date, TaiwanOfficialDailyUniverseRead]:
        """Load an exact completed-session universe through official lineage.

        The repository applies the same source identity, receipt release and
        required-OHLC gates as the per-instrument candidate path, then selects
        one deterministic provider candidate per stock.  Consumers therefore
        never interpret raw duplicate rows as separate market observations.
        """

        trade_dates = tuple(sorted(set(trade_dates)))
        if not 1 <= len(trade_dates) <= 61:
            raise ValueError("Taiwan universe history requires 1 to 61 exact dates")
        if max_rows < 1 or max_rows > 20_000:
            raise ValueError("Taiwan universe read max_rows must be between 1 and 20000")
        normalized_venue = str(venue or "").strip().upper() or None
        if normalized_venue not in {None, "TWSE", "TPEX"}:
            raise ValueError("Taiwan universe venue must be TWSE or TPEX")
        normalized_symbols = tuple(
            dict.fromkeys(
                value.strip().upper()
                for value in (symbols or ())
                if value and value.strip()
            )
        )
        if len(normalized_symbols) > 500:
            raise ValueError("Taiwan bounded universe symbols cannot exceed 500")
        instrument_types = ["stock"]
        if include_etf:
            instrument_types.extend(("etf", "exchange_traded_fund"))
        universe_query = (
            self._db.query(StockMaster.stock_id, StockMaster.market)
            .filter(StockMaster.is_active.is_(True))
            .filter(func.upper(StockMaster.market).in_(("TWSE", "TPEX")))
            .filter(func.lower(StockMaster.instrument_type).in_(instrument_types))
        )
        if normalized_venue is not None:
            universe_query = universe_query.filter(
                func.upper(StockMaster.market) == normalized_venue
            )
        if symbols is not None:
            if not normalized_symbols:
                return {day: TaiwanOfficialDailyUniverseRead(
                    trade_date=day, limitations=("REQUESTED_STOCK_UNIVERSE_EMPTY",),
                ) for day in trade_dates}
            universe_query = universe_query.filter(
                StockMaster.stock_id.in_(normalized_symbols)
            )
        universe_rows = (
            universe_query.order_by(StockMaster.stock_id.asc())
            .limit(max_rows + 1)
            .all()
        )
        if len(universe_rows) > max_rows:
            raise CandidateReadLimitExceeded(
                "Taiwan universe instrument read exceeded max_rows"
            )
        universe_symbols = tuple(str(row.stock_id) for row in universe_rows)
        universe_counts: dict[str, int] = {"TWSE": 0, "TPEX": 0}
        for row in universe_rows:
            market = str(row.market or "").strip().upper()
            if market in universe_counts:
                universe_counts[market] += 1
        if not universe_symbols:
            return {day: TaiwanOfficialDailyUniverseRead(
                trade_date=day, limitations=("ACTIVE_STOCK_UNIVERSE_EMPTY",),
            ) for day in trade_dates}
        # For an explicit subset, keep symbol and date bounds in the PIT arms.
        # The exact session set below is also a partition-key predicate. Repeating
        # its IN-list inside both arms made SQLite scan the whole venue per day.
        price = self._price_rows(
            symbols=universe_symbols, start_date=trade_dates[0], end_date=trade_dates[-1],
            trade_dates=None if normalized_symbols else trade_dates,
        )
        # Many stocks share the same large raw receipt. SQLite must otherwise
        # decode its trailing lineage columns once per joined price row, even
        # though raw_text is deferred. Keep the exact PIT rows, then materialize
        # only their receipt metadata once inside this SELECT (no stored cache).
        visible_prices = select(*(getattr(price, column.name)
                                  for column in MarketDailyPrice.__table__.columns)).where(
            price.trade_date.in_(trade_dates), price.stock_id.in_(universe_symbols),
        ).cte("tw_visible_daily_prices").prefix_with("MATERIALIZED", dialect="sqlite")
        price = aliased(MarketDailyPriceRevision if self._available_at is not None else MarketDailyPrice,
                        visible_prices, adapt_on_names=True)
        receipts = select(*_RAW_FETCH_LINEAGE_COLUMNS).where(
            RawFetchResult.id.in_(select(price.raw_result_id)),
        ).cte("tw_daily_receipt_lineage").prefix_with("MATERIALIZED", dialect="sqlite")
        raw = aliased(RawFetchResult, receipts, adapt_on_names=True)
        query = (
            self._db.query(
                price,
                raw,
                SourceRegistry,
                StockMaster,
            )
            .options(
                load_only(*(getattr(raw, column.key) for column in _RAW_FETCH_LINEAGE_COLUMNS)),
                load_only(SourceRegistry.source_name, SourceRegistry.parser_type,
                          SourceRegistry.priority, SourceRegistry.reliability_level),
                load_only(StockMaster.stock_id, StockMaster.market, StockMaster.instrument_type, StockMaster.stock_name),
            )
            .outerjoin(raw, raw.id == price.raw_result_id)
            .outerjoin(SourceRegistry, SourceRegistry.id == price.source_id)
            .join(StockMaster, StockMaster.stock_id == price.stock_id)
            .filter(price.trade_date.in_(trade_dates))
            .filter(price.stock_id.in_(universe_symbols))
        )
        if self._available_at is not None:
            query = query.filter(raw.fetched_at <= self._available_at)
        rows = (
            query.order_by(
                price.trade_date.asc(),
                price.stock_id.asc(),
                SourceRegistry.priority.asc(),
                price.id.desc(),
            )
            .limit(max_rows * len(trade_dates) + 1)
            .yield_per(256)
        )
        # Materialize at most one date plus the driver's bounded batch. Keeping
        # the whole joined ORM history would multiply the old read's peak by 61.
        resolved = {}
        day_rows = []
        current_date = None
        for row in rows:
            row_date = row[0].trade_date
            if current_date is not None and row_date != current_date:
                resolved[current_date] = self._resolve_market_universe_rows(
                    trade_date=current_date, rows=day_rows, universe_symbols=universe_symbols,
                    universe_counts=universe_counts, max_rows=max_rows,
                )
                day_rows = []
            current_date = row_date
            day_rows.append(row)
            if len(day_rows) > max_rows:
                raise CandidateReadLimitExceeded("Taiwan universe daily read exceeded max_rows")
        if current_date is not None:
            resolved[current_date] = self._resolve_market_universe_rows(
                trade_date=current_date, rows=day_rows, universe_symbols=universe_symbols,
                universe_counts=universe_counts, max_rows=max_rows,
            )
        for day in trade_dates:
            if day not in resolved:
                resolved[day] = self._resolve_market_universe_rows(
                    trade_date=day, rows=(), universe_symbols=universe_symbols,
                    universe_counts=universe_counts, max_rows=max_rows,
                )
        return resolved

    def _resolve_market_universe_rows(self, *, trade_date, rows, universe_symbols, universe_counts, max_rows):
        if len(rows) > max_rows:
            raise CandidateReadLimitExceeded("Taiwan universe daily read exceeded max_rows")
        source_to_binding = {
            binding.source_name: binding
            for bindings in _SOURCES_BY_VENUE.values() for binding in bindings
        }
        candidates: dict[str, list[tuple[int, BarObservation]]] = {}
        rejected = 0
        rejection_reasons: list[tuple[str, str]] = []
        for row, raw_result, source, stock in rows:
            if source is None or raw_result is None or raw_result.source_id != row.source_id:
                rejected += 1
                rejection_reasons.append((row.stock_id, "DAILY_LINEAGE_IDENTITY_MISMATCH"))
                continue
            binding = source_to_binding.get(source.source_name)
            if binding is None or str(stock.market or "").strip().upper() != binding.venue:
                rejected += 1
                rejection_reasons.append((row.stock_id, "DAILY_SOURCE_NOT_QUALIFIED"))
                continue
            if not _receipt_is_release_qualified(
                trade_date=row.trade_date,
                fetched_at=raw_result.fetched_at,
                price=row, source_name=source.source_name, receipt=raw_result,
                allow_early_regular=self._allow_early_regular,
            ):
                rejected += 1
                reason = ("DAILY_RECEIPT_BEFORE_RELEASE" if _as_aware_utc(raw_result.fetched_at)
                          < taiwan_daily_price_release_at(row.trade_date) else "DAILY_FULL_SHARES_OR_RELEASE_UNQUALIFIED")
                rejection_reasons.append((row.stock_id, reason))
                continue
            if _missing_ohlc(row):
                rejected += 1
                rejection_reasons.append((row.stock_id, "DAILY_REQUIRED_OHLC_MISSING"))
                counts = (row.trade_volume, row.trade_value, row.transaction_count)
                if (len(_missing_ohlc(row)) == 4 and all(v is not None and v >= 0 for v in counts)
                        and str(source.reliability_level or "").strip().lower() in _TRUSTED_OFFICIAL_RELIABILITY):
                    rejection_reasons.append((row.stock_id, "TRADE_ACTIVITY_WITHOUT_PRICE"
                                              if any(counts) else "VERIFIED_NO_TRADE"))
                continue
            if str(source.reliability_level or "").strip().lower() not in (
                _TRUSTED_OFFICIAL_RELIABILITY
            ):
                rejected += 1
                rejection_reasons.append((row.stock_id, "DAILY_SOURCE_AUTHORITY_UNQUALIFIED"))
                continue
            instrument_type = (
                InstrumentType.ETF
                if str(stock.instrument_type or "").strip().lower() in {"etf", "exchange_traded_fund"}
                else InstrumentType.STOCK
            )
            currency = self._turnover_currency(instrument_type, row.stock_id, binding.venue, row.trade_date, row.stock_name)
            try:
                bar = BarObservation(
                    instrument=InstrumentKey(
                        market=Market.TW,
                        symbol=row.stock_id,
                        instrument_type=instrument_type,
                        venue=binding.venue,
                    ),
                    lineage=SourceLineage(
                        provider=binding.provider,
                        source=source.source_name,
                        authority=AuthorityClass.EXCHANGE,
                        raw_contract_version=raw_result.parser_version or source.parser_type,
                        event_at=datetime.combine(row.trade_date, time(13, 30), tzinfo=TAIWAN_TZ),
                        fetched_at=_as_aware_utc(raw_result.fetched_at),
                        cache_hit=True,
                        observation_id=f"market_daily_price:{row.id}",
                        raw_receipt_id=f"raw_fetch_result:{raw_result.id}",
                        content_hash=raw_result.content_hash,
                    ),
                    interval="1d",
                    start_at=datetime.combine(row.trade_date, time(9), tzinfo=TAIWAN_TZ),
                    end_at=datetime.combine(row.trade_date, time(13, 30), tzinfo=TAIWAN_TZ),
                    open_price=_decimal(row.open_price),
                    high_price=_decimal(row.high_price),
                    low_price=_decimal(row.low_price),
                    close_price=_decimal(row.close_price),
                    volume=(
                        Quantity(value=Decimal(row.trade_volume), unit=QuantityUnit.SHARE)
                        if row.trade_volume is not None
                        else None
                    ),
                    instrument_name=row.stock_name or stock.stock_name,
                    volume_status="observed" if row.trade_volume is not None else "missing",
                    price_basis="raw",
                    turnover_value=(
                        Decimal(row.trade_value) if row.trade_value is not None and currency else None
                    ),
                    turnover_currency=currency if row.trade_value is not None else None,
                    trade_count=row.transaction_count,
                    price_change=(
                        _decimal(row.price_change) if row.price_change is not None else None
                    ),
                    finalization=BarFinalization(row.finalization) if row.finalization else BarFinalization.UNKNOWN,
                    derivation_kind=row.derivation_kind,
                    limitations=TAIWAN_DAILY_REGULAR_LIMITATIONS if row.release_status == TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE else (
                        TAIWAN_DAILY_REGULAR_LIMITATIONS[-1:] if row.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE else ()
                    ),
                )
            except (TypeError, ValueError, ValidationError):
                rejected += 1
                rejection_reasons.append((row.stock_id, "DAILY_CANONICAL_VALUE_INVALID"))
                continue
            candidates.setdefault(row.stock_id, []).append(
                (max(int(source.priority), 0), bar)
            )

        selected = tuple(
            sorted(
                (
                    min(
                        values,
                        key=lambda item: (
                            regular_research_only(item[1]),
                            item[0],
                            item[1].lineage.provider,
                            item[1].lineage.source,
                            item[1].lineage.observation_id or "",
                        ),
                    )[1]
                    for values in candidates.values()
                ),
                key=lambda bar: bar.instrument.symbol,
            )
        )
        duplicate_count = sum(max(len(values) - 1, 0) for values in candidates.values())
        selected_counts: dict[str, int] = {"TWSE": 0, "TPEX": 0}
        for bar in selected:
            venue = str(bar.instrument.venue or "").strip().upper()
            if venue in selected_counts:
                selected_counts[venue] += 1
        limitations: list[str] = []
        if rejected:
            limitations.append("DAILY_UNIVERSE_CANDIDATES_REJECTED")
        if duplicate_count:
            limitations.append("DAILY_UNIVERSE_DUPLICATE_CANDIDATES_RECONCILED")
        return TaiwanOfficialDailyUniverseRead(
            trade_date=trade_date,
            bars=selected,
            universe_count=len(universe_symbols),
            universe_count_by_market=tuple(universe_counts.items()),
            selected_count_by_market=tuple(selected_counts.items()),
            rows_examined=len(rows),
            rows_rejected=rejected,
            rejection_reasons=tuple(rejection_reasons),
            duplicate_candidate_count=duplicate_count,
            limitations=tuple(limitations),
        )

    def _dated_activity_receipt(self, day, *, source, url, parser, as_of):
        query = self._db.query(RawFetchResult).join(SourceRegistry).filter(
            SourceRegistry.source_name == source, RawFetchResult.url == url,
            RawFetchResult.fetched_at >= taiwan_daily_price_release_at(day).astimezone(timezone.utc),
            RawFetchResult.parser_version == parser, RawFetchResult.status_code == 200)
        if as_of is not None:
            query = query.filter(RawFetchResult.fetched_at <= _as_aware_utc(as_of))
        if self._available_at is not None:
            query = query.filter(RawFetchResult.fetched_at <= self._available_at)
        raw = query.order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).first()
        if raw is None or raw.error_message or not verified_daily_receipt_content(raw):
            return None
        return raw

    def tpex_regular_activity(self, day, *, as_of, symbol=None):
        from app.market.providers.tw_official_daily import (
            TPEX_REGULAR_ACTIVITY_PARSER, TPEX_REGULAR_ACTIVITY_SOURCE,
            parse_tpex_regular_activity, tpex_regular_activity_url,
        )
        raw = self._dated_activity_receipt(
            day, source=TPEX_REGULAR_ACTIVITY_SOURCE, url=tpex_regular_activity_url(day),
            parser=TPEX_REGULAR_ACTIVITY_PARSER, as_of=as_of,
        )
        if raw is None or raw.method != "GET" or hashlib.sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash:
            return None
        try:
            activity = parse_tpex_regular_activity(raw.raw_text, day, symbol=symbol)
        except (ValueError, KeyError, IndexError, TypeError, InvalidOperation):
            return None
        return (raw.id, raw.content_hash, activity) if activity else None

    def odd_lot_activity(self, venue, day, lane, *, as_of=None):
        from app.market.providers.tw_official_daily import odd_lot_source, odd_lot_url, parse_odd_lot_activity
        raw = self._dated_activity_receipt(
            day, source=odd_lot_source(venue, lane), url=odd_lot_url(venue, lane, day),
            parser="tw_odd_lot_activity.v1", as_of=as_of,
        )
        if raw is None:
            return None
        try:
            return raw.id, raw.content_hash, parse_odd_lot_activity(raw.raw_text, venue, lane, day)
        except (ValueError, KeyError, IndexError, TypeError):
            return None

    def _stored_daily_report_rows(self, resource, trade_date, *, since, as_of):
        from app.market.providers.tw_official_daily import (
            TPEX_DATED_DAILY_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID, parser_version_for_resource, source_name_for_resource,
        )
        query = self._db.query(RawFetchResult).join(SourceRegistry).filter(
            SourceRegistry.source_name == source_name_for_resource(resource),
            RawFetchResult.fetched_at >= since, RawFetchResult.fetched_at <= _as_aware_utc(as_of))
        if resource not in {TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID}:
            next_session = taiwan_daily_price_release_at(next_taiwan_trading_day(trade_date))
            query = query.filter(RawFetchResult.fetched_at < next_session.astimezone(timezone.utc))
        return query.filter(RawFetchResult.url == _daily_report_url(resource, trade_date), RawFetchResult.status_code == 200,
            RawFetchResult.parser_version == parser_version_for_resource(resource), RawFetchResult.error_message.is_(None)
        ).order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc())

    def twse_regular_close_receipt(self, symbol, trade_date, *, as_of):
        """Find the retained board-lot-only report, even after the full-market report arrived."""
        from app.market.providers.tw_official_daily import TWSE_RWD_DAILY_RESOURCE_ID, parse_twse_rwd_official_daily_payload
        since = taiwan_daily_regular_research_at(trade_date).astimezone(timezone.utc)
        if _as_aware_utc(as_of) < since:
            return None
        reports = self._stored_daily_report_rows(TWSE_RWD_DAILY_RESOURCE_ID, trade_date, since=since, as_of=as_of).filter(
            RawFetchResult.fetched_at < taiwan_daily_price_release_at(trade_date).astimezone(timezone.utc))
        for (identity,) in reports.with_entities(RawFetchResult.id):
            raw = self._db.get(RawFetchResult, identity)
            if not verified_daily_receipt_content(raw):
                return None
            try:
                report = parse_twse_rwd_official_daily_payload(raw.raw_text, target_symbols=frozenset({symbol}))
            except (ValueError, TypeError):
                return None
            if report.matched_row_count != 1 or len(report.records) != 1 or report.records[0].trade_date != trade_date:
                return None
            row = report.records[0]
            if row.trading_scope == "regular_session":
                return raw.id, row
        return None

    def traded_listing_identities(self, venue, names, trade_date, *, as_of):
        """Positive same-name trades can settle a historical symbol/venue reuse."""
        from app.market.providers.tw_official_daily import (
            TPEX_DATED_DAILY_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID,
            parse_tpex_dated_daily_payload, parse_twse_rwd_official_daily_payload,
        )
        resource = TWSE_RWD_DAILY_RESOURCE_ID if venue == "TWSE" else TPEX_DATED_DAILY_RESOURCE_ID
        raw = self._stored_daily_report_rows(resource, trade_date,
            since=taiwan_daily_regular_research_at(trade_date).astimezone(timezone.utc), as_of=as_of).first()
        if raw is None or not self.verifies_report(raw, resource, trade_date):
            return set()
        targets = frozenset(names)
        try:
            report = (parse_twse_rwd_official_daily_payload(raw.raw_text, target_symbols=targets)
                      if venue == "TWSE" else parse_tpex_dated_daily_payload(
                          raw.raw_text, target_symbols=targets, expected_date=trade_date))
        except (ValueError, TypeError):
            return set()
        return {r.symbol for r in report.records if r.venue == venue and r.trade_date == trade_date
                and r.trade_volume > 0 and r.instrument_name == names.get(r.symbol)}

    def stored_daily_repair_receipt(self, route, trade_date, *, as_of):
        """Locate an immutable venue report for missing daily bars; parser verifies its session."""
        from app.market.daily_ohlcv_acquisition import StoredDailyReceipt
        from app.market.providers.tw_official_daily import (
            TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID,
            source_name_for_resource,
        )
        resource = route.resource_id
        if resource not in {TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID}:
            return None
        source_name = source_name_for_resource(resource)
        raw = self._stored_daily_report_rows(resource, trade_date,
            since=taiwan_daily_price_release_at(trade_date).astimezone(timezone.utc), as_of=as_of).first()
        if raw is None or not verified_daily_receipt_content(raw):
            return None
        return StoredDailyReceipt(raw_result_id=raw.id, provider=route.provider_key, source=source_name,
            resource_id=resource, fetched_at=_as_aware_utc(raw.fetched_at), method=raw.method,
            url=raw.url, status_code=raw.status_code, content_type=raw.content_type,
            content_hash=raw.content_hash, raw_text=raw.raw_text, parser_version=raw.parser_version)

    def load_official_daily_receipts(
        self, *, trade_date: date, as_of: datetime, max_receipts_per_source: int = 3,
    ) -> tuple[tuple[RawFetchResult, SourceRegistry], ...]:
        """Bounded diagnostic receipts, independent of canonical bar qualification."""
        if not 1 <= max_receipts_per_source <= 8:
            raise ValueError("daily diagnostic receipt bound must be between 1 and 8")
        from app.market.providers.tw_official_daily import (
            TW_OFFICIAL_DAILY_DESCRIPTORS, TPEX_DATED_DAILY_RESOURCE_ID, TWSE_RWD_DAILY_RESOURCE_ID,
            TWSE_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID,
            parser_version_for_resource, source_name_for_resource,
        )
        rows = []
        end = taiwan_daily_price_release_at(next_taiwan_trading_day(trade_date)).astimezone(timezone.utc)
        for descriptor in TW_OFFICIAL_DAILY_DESCRIPTORS:
            resource = descriptor.resource_id
            query = self._db.query(RawFetchResult, SourceRegistry).join(
                SourceRegistry, SourceRegistry.id == RawFetchResult.source_id
            ).filter(SourceRegistry.source_name == source_name_for_resource(resource),
                     RawFetchResult.fetched_at >= taiwan_daily_price_release_at(trade_date).astimezone(timezone.utc),
                     RawFetchResult.fetched_at <= _as_aware_utc(as_of))
            url = _daily_report_url(resource, trade_date)
            later_snapshot = None
            if resource in {TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID}:
                # Older normalized receipts sometimes omitted query parameters.
                # Expose these for diagnostics but only the exact URL certifies absence.
                query = query.filter(or_(RawFetchResult.url == url, RawFetchResult.fetched_at < end))
            else:
                if resource in {TWSE_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID} and _as_aware_utc(as_of) >= end:
                    later_snapshot = query.filter(RawFetchResult.fetched_at >= end, RawFetchResult.url == url,
                        RawFetchResult.parser_version == parser_version_for_resource(resource), RawFetchResult.status_code == 200, RawFetchResult.error_message.is_(None)).order_by(
                        RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).first()
                query = query.filter(RawFetchResult.fetched_at < end)
            exact_order = (case((RawFetchResult.url == url, 0), else_=1),) if resource in {
                TWSE_RWD_DAILY_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID} else ()
            rows.extend(query.filter(RawFetchResult.parser_version == parser_version_for_resource(resource)).order_by(
                        *exact_order, RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc())
                        .limit(max_receipts_per_source).all())
            if later_snapshot is not None:
                rows.append(later_snapshot)
        return tuple(rows)

    @staticmethod
    def verifies_report(raw, resource: str, trade_date: date) -> bool:
        return raw.url == _daily_report_url(resource, trade_date) and verified_daily_receipt_content(raw)

    def latest_market_contribution_date(
        self,
        *,
        venue: str,
        expected_date: date,
    ) -> date | None:
        """Return the newest release-qualified official stock session."""

        normalized_venue = str(venue or "").strip().upper()
        bindings = _SOURCES_BY_VENUE.get(normalized_venue)
        if bindings is None:
            raise ValueError("Taiwan contribution read requires venue=TWSE or TPEX")
        available_at = self._available_at or datetime.now(timezone.utc).replace(
            tzinfo=None
        )
        session_day = aliased(MarketDailyPrice)
        qualifying_row = (
            self._db.query(MarketDailyPrice.id)
            .join(RawFetchResult, RawFetchResult.id == MarketDailyPrice.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == MarketDailyPrice.source_id)
            .join(StockMaster, StockMaster.stock_id == MarketDailyPrice.stock_id)
            .filter(MarketDailyPrice.trade_date == session_day.trade_date)
            .filter(MarketDailyPrice.canonical_market == Market.TW.value)
            .filter(MarketDailyPrice.venue == normalized_venue)
            .filter(MarketDailyPrice.instrument_type == InstrumentType.STOCK.value)
            .filter(MarketDailyPrice.authority == AuthorityClass.EXCHANGE.value)
            .filter(MarketDailyPrice.official.is_(True))
            .filter(MarketDailyPrice.release_status == "released")
            .filter(MarketDailyPrice.finalization.in_(("final", "corrected")))
            .filter(MarketDailyPrice.open_price.isnot(None))
            .filter(MarketDailyPrice.high_price.isnot(None))
            .filter(MarketDailyPrice.low_price.isnot(None))
            .filter(MarketDailyPrice.close_price.isnot(None))
            .filter(
                SourceRegistry.source_name.in_(
                    tuple(binding.source_name for binding in bindings)
                )
            )
            .filter(
                func.lower(SourceRegistry.reliability_level).in_(
                    tuple(_TRUSTED_OFFICIAL_RELIABILITY)
                )
            )
            .filter(StockMaster.is_active.is_(True))
            .filter(func.upper(StockMaster.market) == normalized_venue)
            .filter(func.lower(StockMaster.instrument_type) == "stock")
            .filter(RawFetchResult.fetched_at <= available_at)
            .filter(taiwan_official_daily_release_qualified_filter())
            .correlate(session_day)
            .exists()
        )
        # Stream distinct dates newest first. The existence probe uses the
        # date/venue/stock index and stops at one qualified receipt for a day.
        row = (
            self._db.query(session_day.trade_date)
            .filter(session_day.trade_date <= expected_date)
            .group_by(session_day.trade_date)
            .having(qualifying_row)
            .order_by(session_day.trade_date.desc())
            .first()
        )
        return row.trade_date if row is not None else None

    def load_market_contribution_rows(
        self,
        *,
        trade_date: date,
        venue: str,
        max_rows: int = 5000,
    ) -> tuple[TaiwanOfficialDailyContributionRow, ...]:
        """Load a bounded stock-only close projection for contributions.

        This is the cache-only, read-optimized sibling of ``load_market_universe``.
        It keeps official source identity, release-qualified receipt, active-stock,
        finalization, reliability, and required-OHLC gates at the repository owner,
        while avoiding thousands of full ``BarObservation`` allocations for a
        consumer that only needs close, change, and turnover.
        """

        if max_rows < 1 or max_rows > 20_000:
            raise ValueError("Taiwan contribution read max_rows must be between 1 and 20000")
        normalized_venue = str(venue or "").strip().upper()
        bindings = _SOURCES_BY_VENUE.get(normalized_venue)
        if bindings is None:
            raise ValueError("Taiwan contribution read requires venue=TWSE or TPEX")
        source_names = tuple(binding.source_name for binding in bindings)

        rows = (
            self._db.query(
                MarketDailyPrice.id,
                MarketDailyPrice.stock_id,
                MarketDailyPrice.stock_name,
                StockMaster.stock_name,
                MarketDailyPrice.close_price,
                MarketDailyPrice.price_change,
                MarketDailyPrice.trade_value,
                MarketDailyPrice.trade_date,
                SourceRegistry.priority,
                SourceRegistry.source_name,
            )
            .join(RawFetchResult, RawFetchResult.id == MarketDailyPrice.raw_result_id)
            .join(SourceRegistry, SourceRegistry.id == MarketDailyPrice.source_id)
            .join(StockMaster, StockMaster.stock_id == MarketDailyPrice.stock_id)
            .filter(MarketDailyPrice.trade_date == trade_date)
            .filter(MarketDailyPrice.canonical_market == Market.TW.value)
            .filter(MarketDailyPrice.venue == normalized_venue)
            .filter(MarketDailyPrice.instrument_type == InstrumentType.STOCK.value)
            .filter(MarketDailyPrice.authority == AuthorityClass.EXCHANGE.value)
            .filter(MarketDailyPrice.official.is_(True))
            .filter(MarketDailyPrice.release_status == "released")
            .filter(MarketDailyPrice.finalization.in_(("final", "corrected")))
            .filter(MarketDailyPrice.open_price.isnot(None))
            .filter(MarketDailyPrice.high_price.isnot(None))
            .filter(MarketDailyPrice.low_price.isnot(None))
            .filter(MarketDailyPrice.close_price.isnot(None))
            .filter(SourceRegistry.source_name.in_(source_names))
            .filter(
                func.lower(SourceRegistry.reliability_level).in_(
                    tuple(_TRUSTED_OFFICIAL_RELIABILITY)
                )
            )
            .filter(StockMaster.is_active.is_(True))
            .filter(func.upper(StockMaster.market) == normalized_venue)
            .filter(func.lower(StockMaster.instrument_type) == "stock")
            .filter(taiwan_official_daily_release_qualified_filter())
            .order_by(
                MarketDailyPrice.stock_id.asc(),
                SourceRegistry.priority.asc(),
                MarketDailyPrice.id.desc(),
            )
            .limit(max_rows + 1)
            .all()
        )
        if len(rows) > max_rows:
            raise CandidateReadLimitExceeded(
                "Taiwan contribution daily read exceeded max_rows"
            )

        selected: dict[str, TaiwanOfficialDailyContributionRow] = {}
        for (
            _storage_row_id,
            stock_id,
            stored_stock_name,
            master_stock_name,
            close_price,
            price_change,
            trade_value,
            row_trade_date,
            _source_priority,
            _source_name,
        ) in rows:
            normalized_stock_id = str(stock_id)
            if normalized_stock_id in selected:
                continue
            selected[normalized_stock_id] = TaiwanOfficialDailyContributionRow(
                stock_id=normalized_stock_id,
                stock_name=(
                    str(stored_stock_name or master_stock_name)
                    if stored_stock_name or master_stock_name
                    else None
                ),
                close_price=float(close_price),
                price_change=(
                    float(price_change) if price_change is not None else None
                ),
                trade_value=int(trade_value) if trade_value is not None else None,
                trade_date=row_trade_date,
            )
        return tuple(selected.values())

    def lineage_metadata(
        self,
        observation_ids: tuple[str, ...],
    ) -> dict[str, dict[str, object]]:
        """Return compatibility-only storage identity for selected observations."""

        row_ids: list[int] = []
        for value in observation_ids:
            prefix, separator, raw_id = str(value or "").partition(":")
            if prefix != "market_daily_price" or not separator:
                continue
            try:
                row_ids.append(int(raw_id))
            except ValueError:
                continue
        if not row_ids:
            return {}
        price = self._price_rows(row_ids=row_ids)
        rows = (
            self._db.query(price, SourceRegistry)
            .join(SourceRegistry, SourceRegistry.id == price.source_id)
            .filter(price.id.in_(tuple(set(row_ids))))
            .all()
        )
        return {
            f"market_daily_price:{row.id}": {
                "id": row.id,
                "source_id": row.source_id,
                "source_name": source.source_name,
                "raw_result_id": row.raw_result_id,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
            for row, source in rows
        }


__all__ = [
    "TaiwanOfficialDailyBarRepository",
    "TaiwanOfficialDailyContributionRow",
    "TaiwanOfficialDailyUniverseRead",
]
