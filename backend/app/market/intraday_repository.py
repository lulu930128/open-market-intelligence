"""Cache-only canonical repository for Taiwan intraday bars."""

from __future__ import annotations

from collections import defaultdict, namedtuple
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

from pydantic import ValidationError
from sqlalchemy import case, func, inspect, select, text
from sqlalchemy.orm import Bundle, Session, load_only

from app.db.models import (
    MarketIntradayBar,
    MarketIntradayBarLineage,
    RawFetchResult,
    SourceRegistry,
    TaiwanTechnicalInputRevision,
)
from app.market.trading_calendar import is_taiwan_trading_day
from app.market.tw_bar_contracts import (
    TAIWAN_INDEX_MINUTE_MATERIALIZATION_VERSION,
    TAIWAN_INDEX_MINUTE_RAW_CONTRACT,
    TAIWAN_INDEX_OPENING_MINUTE_RAW_CONTRACT,
)
from app.market.tw_current_market_capabilities import (
    TW_CURRENT_INDEX_CAPABILITY_ID, TW_CURRENT_BREADTH_CAPABILITY_ID,
    current_source_binding,
)
from app.market.tw_dataset_lifecycle import evaluate_taiwan_candidate_dataset_health
from app.market.tw_intraday_capabilities import intraday_source_binding
from app.market.tw_current_market_repository import read_qualified_index_opening
from app.market_data.candidate_repository import CandidateRowRejection
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    EvidenceFreshness,
    InstrumentType,
    Market,
    Quantity,
    QuantityUnit,
    SourceLineage,
)
from app.market_data.gateway import BarCandidateBatch
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    DataRequirementV2,
    InstrumentTarget,
)
from app.market_data.resolution import BarSeriesCandidate


TAIPEI_TZ = timezone(timedelta(hours=8))

_RAW_FETCH_LINEAGE_COLUMNS = (
    RawFetchResult.id,
    RawFetchResult.source_id,
    RawFetchResult.content_hash,
    RawFetchResult.parser_version,
)


# The SQLite driver steps each returned row across the Python/GIL boundary.
# Encode one bounded session in a single result while preserving nulls and
# exact round-trip binary64 prices. All validation remains in read_bar_candidates.
_BAR_FIELDS = ("id", "provider", "source", "source_id", "symbol", "instrument_type", "interval",
               "bar_time", "open_price", "high_price", "low_price", "close_price", "trade_volume", "trade_value")
_LINEAGE_FIELDS = ("bar_id", "provider", "source", "source_id", "raw_result_id", "raw_contract_version",
                   "authority", "event_at", "received_at", "fetched_at", "finalization",
                   "component_raw_result_ids_json", "calculation_version")
_BarFields = namedtuple("_BarFields", _BAR_FIELDS)
_LineageFields = namedtuple("_LineageFields", _LINEAGE_FIELDS)
_SourceFields = namedtuple("_SourceFields", ("id", "source_name"))


def _sqlite_session_rows(db, query, bar_columns, lineage_columns):
    price_fields = {"open_price", "high_price", "low_price", "close_price"}
    bar_values = [case((col.is_not(None), func.printf("%!.26g", col))) if col.key in price_fields else col
                  for col in bar_columns]
    record = func.json_array(func.json_array(*bar_values), func.json_array(*lineage_columns),
                             func.json_array(SourceRegistry.id, SourceRegistry.source_name))
    selected = query.with_entities(record.label("payload")).subquery()
    packed = db.execute(select(func.json_group_array(func.json(selected.c.payload)))).scalar_one()
    result = []
    for raw_bar, raw_lineage, raw_source in json.loads(packed):
        bar = _BarFields(*raw_bar)
        lineage = _LineageFields(*raw_lineage)
        bar = bar._replace(bar_time=datetime.fromisoformat(bar.bar_time),
                           **{field: float(value) for field in price_fields if (value := getattr(bar, field)) is not None})
        lineage = lineage._replace(**{field: datetime.fromisoformat(value) for field in
                                      ("event_at", "received_at", "fetched_at") if (value := getattr(lineage, field))})
        result.append((bar, lineage, _SourceFields(*raw_source)))
    return result


def _as_taipei(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=TAIPEI_TZ)
    return value.astimezone(TAIPEI_TZ)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _interval_delta(interval: str) -> timedelta:
    if interval.endswith("m") and interval[:-1].isdigit():
        return timedelta(minutes=int(interval[:-1]))
    if interval.endswith("h") and interval[:-1].isdigit():
        return timedelta(hours=int(interval[:-1]))
    raise ValueError("unsupported persisted intraday interval")


def _reconciled_session_gaps(instrument, start, close, receipts, bars, *, closing_total_proof=None):
    from app.market.providers.tw_intraday_bars import _nstock_time, NSTOCK_MINUTE_URL
    from app.market.trading_calendar import TAIWAN_CLOSING_AUCTION_TIME, TAIWAN_CLOSE_RESOLUTION_TIME
    from urllib.parse import urlsplit, parse_qs
    from decimal import InvalidOperation
    first, second = receipts
    symbol, venue = instrument.symbol, instrument.venue
    cutoff = start.replace(hour=TAIWAN_CLOSING_AUCTION_TIME.hour, minute=TAIWAN_CLOSING_AUCTION_TIME.minute)
    try:
        fugle, nstock = json.loads(first.raw_text), json.loads(second.raw_text)["data"]
        url = urlsplit(first.url)
        if (url.scheme != "https" or url.netloc != "api.fugle.tw"
                or url.path != f"/marketdata/v1.0/stock/intraday/candles/{symbol}"
                or any(key not in {"timeframe", "sort"} for key in parse_qs(url.query, keep_blank_values=True))
                or second.url != f"{NSTOCK_MINUTE_URL}?stock_id={symbol}"
                or fugle["date"] != start.date().isoformat() or fugle["symbol"] != symbol
                or fugle["type"] not in {"EQUITY", "ETF"} or str(fugle["timeframe"]) != "1"
                or fugle["market"] != {"TWSE": "TSE", "TPEX": "OTC"}[venue]
                or fugle["exchange"] not in ({"TWSE"} if venue == "TWSE" else {"TPEx", "TPEX"})
                or len(nstock) != 1 or nstock[0]["股票代號"] != symbol
                or nstock[0]["交易日"] != start.strftime("%Y%m%d")):
            return {}
        data = nstock[0]
        left, right = {}, {}
        for row in fugle["data"]:
            at = datetime.fromisoformat(row["date"])
            if at.utcoffset() is None or at in left:
                return {}
            left[at] = tuple(Decimal(str(row[key])) for key in ("open", "high", "low", "close", "volume"))
        for row in data["分K"]:
            at = _nstock_time(row["交易日"], row["交易時間"])
            if at is None or at in right:
                return {}
            right[at] = tuple(Decimal(str(row[key])) for key in ("開盤價", "最高價", "最低價", "收盤價", "成交量"))
        # Some NStock reports timestamp the sole closing print at exchange
        # confirmation (13:33). Compare it separately from the continuous
        # stream. Neither closing timestamp creates a regular minute.
        confirmation = datetime.combine(start.date(), TAIWAN_CLOSE_RESOLUTION_TIME, start.tzinfo)
        if confirmation in right:
            if (close in right or close not in left or right[confirmation] != left[close]
                    or _as_utc(second.fetched_at) < confirmation):
                return {}
            right[close] = right.pop(confirmation)
        if not right or not right.keys() <= left.keys():
            return {}
        extra_minutes = left.keys() - right.keys()
        # Both reports may name exactly the same positive minutes, but NStock
        # can omit executions within a minute. Only reconcile absent minutes
        # when all prices agree, the secondary volumes are strict lower bounds
        # and the complete primary total also matches the exchange close.
        smaller_volumes = {at for at, values in right.items() if values != left[at]}
        if smaller_volumes and (extra_minutes or close not in right or close in smaller_volumes or any(
                left[at][:4] != right[at][:4] or not right[at][-1].is_finite()
                or right[at][-1] != right[at][-1].to_integral_value()
                or not 0 < right[at][-1] < left[at][-1] for at in smaller_volumes)):
            return {}
        if extra_minutes and (close not in right or not extra_minutes <= {bar.start_at for bar in bars}):
            return {}
        if (not left or any(
                not (start <= at < cutoff or at == close) or at.second or at.microsecond
                or any(not n.is_finite() or n <= 0 for n in values)
                or values[-1] != values[-1].to_integral_value() for at, values in left.items())
                or sum(row[-1] for row in left.values()) != Decimal(str(data["總成交量"]))):
            return {}
        # Validate canonical quantities against the primary receipt, without
        # upgrading the qualification of disputed positive buckets.
        stored_primary = set()
        for bar in bars:
            if (bar.instrument != instrument or bar.start_at not in left or bar.volume is None
                    or bar.volume.unit is not QuantityUnit.SHARE or bar.interval != "1m"):
                return {}
            values = (bar.open_price, bar.high_price, bar.low_price, bar.close_price, bar.volume.value / 1000)
            if values == left[bar.start_at]:
                stored_primary.add(bar.start_at)
            elif (bar.start_at not in smaller_volumes or values != right[bar.start_at] or
                  bar.lineage.raw_receipt_id != f"raw_fetch_result:{second.id}"):
                return {}
        if smaller_volumes and not (left.keys() - {close}) <= stored_primary:
            return {}
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, InvalidOperation):
        return {}
    refs = tuple(f"raw_fetch_result:{raw.id}" for raw in receipts)
    if close not in left or extra_minutes or smaller_volumes:
        if closing_total_proof is None:
            return {}
        last = max(left)
        proof_id = closing_total_proof(last, left[last][3], sum(values[-1] for values in left.values()))
        if proof_id is None:
            return {}
        refs += (f"raw_fetch_result:{proof_id}",)
    return {start + timedelta(minutes=i): refs for i in range((cutoff-start) // timedelta(minutes=1))
            if start + timedelta(minutes=i) not in left}


def _verified_closing_total(payload, row, instrument, close, confirmed_at, fetched_at, last, price, lots):
    receipt_time = row.get("observation_received_at")
    batches = [b for b in payload["acquisition_diagnostics"]["batches"]
               if b.get("receipt_at") == receipt_time and b.get("phase") == "scan"
               and b.get("response_status_code") == 200 and not b.get("error")
               and all(isinstance(b.get(key), str) and len(b[key]) == 64 for key in
                       ("message_digest_sha256", "response_digest_sha256"))]
    return (payload.get("scope") == "full_market_registered_stock_universe" and not payload.get("acquisition_fallback")
            and len(batches) == 1 and row.get("market") == instrument.venue and row.get("code") == instrument.symbol
            and row.get("trade_date") == close.date().isoformat() and row.get("market_session") == "closing_auction"
            and row.get("price_source") in {"z", "trade.z"} and row.get("price_semantics") == "actual_trade"
            and row.get("has_actual_trade") is True and type(row.get("cumulative_volume_lots")) is int
            and row["cumulative_volume_lots"] == lots and Decimal(str(row["current_price"])) == price
            and datetime.fromisoformat(row["snapshot_as_of"]) == close
            and datetime.fromisoformat(row["price_as_of"]) <= close
            and datetime.fromisoformat(row["price_as_of"]).replace(second=0, microsecond=0) == last
            and confirmed_at <= datetime.fromisoformat(receipt_time) <= fetched_at)


def _verified_intraday_prefix(instrument, start, as_of, bars, exchange, vendor):
    """Conserve regular-lot volume through the exchange's actual last print."""
    from app.market.providers.tw_intraday_bars import _nstock_time, NSTOCK_MINUTE_URL
    from app.market.providers.twse_mis import STOCK_INFO_URL
    from decimal import InvalidOperation
    try:
        if (exchange.url != STOCK_INFO_URL or vendor.url != f"{NSTOCK_MINUTE_URL}?stock_id={instrument.symbol}"
                or any(not raw.raw_text or raw.status_code != 200 or raw.error_message or _as_utc(raw.fetched_at) > as_of
                       or sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash for raw in (exchange, vendor))):
            return {}
        snapshot = json.loads(exchange.raw_text)
        if (snapshot.get("scope") != "full_market_registered_stock_universe" or snapshot.get("acquisition_fallback")
                or snapshot["market"] != instrument.venue or snapshot["trade_date"] != start.date().isoformat()):
            return {}
        row, = [r for r in snapshot["component_stock_rows"] if r["code"] == instrument.symbol]
        batch, = [b for b in snapshot["acquisition_diagnostics"]["batches"]
                  if b.get("receipt_at") == row.get("observation_received_at") and b.get("phase") == "scan"
                  and not b.get("error") and b.get("response_status_code") == 200
                  and all(isinstance(b.get(k), str) and len(b[k]) == 64
                          for k in ("response_digest_sha256", "message_digest_sha256"))]
        trade = datetime.fromisoformat(row["price_as_of"])
        last = trade.replace(second=0, microsecond=0)
        if (row["market"] != instrument.venue or row["trade_date"] != start.date().isoformat()
                or row["market_session"] != "regular" or row["has_actual_trade"] is not True
                or row["price_source"] not in ("trade.z", "z") or row["price_semantics"] != "actual_trade"
                or type(row["cumulative_volume_lots"]) is not int or row["cumulative_volume_lots"] <= 0
                or not start <= trade <= datetime.fromisoformat(row["snapshot_as_of"])
                <= datetime.fromisoformat(batch["receipt_at"]) <= _as_utc(exchange.fetched_at)
                or last + timedelta(minutes=1) > _as_utc(vendor.fetched_at)):
            return {}
        report, = json.loads(vendor.raw_text)["data"]
        if (report["股票代號"] != instrument.symbol or report["交易日"] != start.strftime("%Y%m%d")
                or Decimal(str(report["參考價"])) != Decimal(str(row["previous_close"]))):
            return {}
        traded = {}
        for point in report["分K"]:
            stamp = _nstock_time(point["交易日"], point["交易時間"])
            if stamp is None or stamp.date() != start.date() or stamp < start or stamp.second:
                return {}
            if stamp > last:
                continue
            values = tuple(Decimal(str(point[k])) for k in ("開盤價", "最高價", "最低價", "收盤價", "成交量"))
            if (stamp in traded or not all(v.is_finite() and v > 0 for v in values)
                    or values[-1] != values[-1].to_integral_value()):
                return {}
            traded[stamp] = values
        if (last not in traded or traded[last][3] != Decimal(str(row["current_price"]))
                or sum(v[-1] for v in traded.values()) != row["cumulative_volume_lots"]):
            return {}
        seen = set()
        for bar in bars:
            if bar.start_at > last:
                continue
            if (bar.instrument != instrument or bar.interval != "1m" or bar.end_at != bar.start_at + timedelta(minutes=1)
                    or bar.finalization not in (BarFinalization.FINAL, BarFinalization.CORRECTED)
                    or not bar.lineage.raw_receipt_id or not bar.lineage.content_hash
                    or not bar.lineage.fetched_at or _as_utc(bar.lineage.fetched_at) > as_of
                    or not bar.volume or bar.volume.unit is not QuantityUnit.SHARE
                    or (bar.open_price, bar.high_price, bar.low_price, bar.close_price, bar.volume.value / 1000)
                    != traded.get(bar.start_at)):
                return {}
            seen.add(bar.start_at)
        if seen != traded.keys():
            return {}
        refs = (f"raw_fetch_result:{exchange.id}", f"raw_fetch_result:{vendor.id}")
        return {start + timedelta(minutes=i): refs for i in range((last-start) // timedelta(minutes=1))
                if start + timedelta(minutes=i) not in seen}
    except (TypeError, KeyError, ValueError, InvalidOperation):
        return {}


class TaiwanIntradayBarRepository:
    def __init__(self, db: Session) -> None:
        self._db = db
        self._schema_inspector = None

    def _reported_zero_session(self, instrument, start, close, as_of):
        """Corroborate an empty regular session with independent, dated venue evidence."""
        from app.db.models import TaiwanIntradayStockState, TaiwanStockQuoteSnapshot
        from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository, verified_daily_receipt_content
        from app.market.providers.tw_official_daily import (
            TPEX_OFFICIAL_DAILY_DESCRIPTOR, TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR,
            parse_tpex_official_daily_payload, parse_twse_rwd_official_daily_payload,
        )
        from app.market.providers.twse_mis import STOCK_INFO_URL
        from app.market.taiwan_rules import taiwan_daily_price_release_at
        from app.market.trading_calendar import TAIWAN_CLOSING_AUCTION_TIME

        if instrument.venue not in {"TWSE", "TPEX"} or as_of < taiwan_daily_price_release_at(start.date()):
            return {}
        state = self._db.query(TaiwanIntradayStockState).filter_by(market=instrument.venue,
            stock_id=instrument.symbol, trade_date=start.date(), provider="twse_mis").first()
        if state is not None:
            if not (state.lineage_complete and not state.has_actual_trade and state.quality_status == "valid_no_trade"
                    and state.cumulative_volume_lots == 0 and state.event_time == close.replace(tzinfo=None)):
                return {}
            try:
                refs = json.loads(state.component_raw_result_ids_json)
                if not isinstance(refs, list) or len(refs) != 1 or not refs[0].startswith("raw_fetch_result:"):
                    return {}
                raw_ids = [int(refs[0].removeprefix("raw_fetch_result:"))]
            except (ValueError, TypeError, AttributeError):
                return {}
        elif start.date() < as_of.astimezone(TAIPEI_TZ).date():
            # The current-state row rolls forward. The venue snapshots retain
            # the receipt bounds of the final acquisition cycle for this day.
            from app.db.models import TaiwanCurrentBreadthSnapshot as Snapshot
            snapshots = self._db.query(Snapshot.raw_result_id).filter_by(venue=instrument.venue,
                trade_date=start.date(), provider="twse_mis", source="twse_mis_live_breadth")
            local_close = close.replace(tzinfo=None)
            before = snapshots.filter(Snapshot.event_at < local_close).order_by(Snapshot.event_at.desc()).first()
            final = snapshots.filter(Snapshot.event_at == local_close, Snapshot.fetched_at <= _as_utc(as_of)).first()
            if before is None or final is None:
                return {}
            # Read the PK interval, never the source's entire raw history.
            raw_ids = [r.id for r in self._db.query(RawFetchResult.id).filter(
                RawFetchResult.id.between(before.raw_result_id, final.raw_result_id),
                RawFetchResult.url == STOCK_INFO_URL, RawFetchResult.fetched_at >= _as_utc(close),
                RawFetchResult.fetched_at <= _as_utc(as_of)).order_by(RawFetchResult.id).all()]
        else:
            return {}
        quote = TaiwanStockQuoteSnapshot
        if self._db.query(quote.id).filter(quote.stock_id == instrument.symbol, quote.market == instrument.venue,
                quote.trade_date == start.date(), quote.received_at <= _as_utc(as_of),
                (quote.total_volume_lots > 0) | quote.last_price.is_not(None)).first():
            return {}
        try:
            proof_id = None
            for raw_id in raw_ids:
                raw = self._db.get(RawFetchResult, raw_id)
                source = self._db.get(SourceRegistry, raw.source_id) if raw is not None else None
                binding = current_source_binding(provider="twse_mis", source=source.source_name) if source else None
                if (binding is None or binding.descriptor.capability_id != TW_CURRENT_BREADTH_CAPABILITY_ID
                        or raw.status_code != 200 or raw.error_message or raw.parser_version != binding.parser_version
                        or raw.url != STOCK_INFO_URL
                        or not close <= _as_utc(raw.fetched_at) <= as_of or not verified_daily_receipt_content(raw)):
                    continue
                payload = json.loads(raw.raw_text)
                rows = [row for row in payload.get("component_stock_rows", []) if row.get("code") == instrument.symbol]
                if payload.get("market") != instrument.venue or payload.get("trade_date") != start.date().isoformat() or not rows:
                    continue
                if len(rows) != 1:
                    return {}
                row = rows[0]
                prices = ("current_price", "open_price", "high_price", "low_price")
                if (not set(prices).issubset(row) or row.get("market") != instrument.venue or row.get("trade_date") != start.date().isoformat()
                        or row.get("market_session") != "closing_auction" or row.get("cache_rejection_reason")
                        or row.get("has_actual_trade") is not False or row.get("cumulative_volume_lots") != 0
                        or any(row[key] is not None for key in prices)
                        or datetime.fromisoformat(row["as_of"]) != close
                        or not close <= datetime.fromisoformat(row["observation_received_at"]) <= _as_utc(raw.fetched_at)):
                    return {}
                proof_id = raw.id
            if proof_id is None:
                return {}
            descriptor, parse = ((TPEX_OFFICIAL_DAILY_DESCRIPTOR, parse_tpex_official_daily_payload)
                if instrument.venue == "TPEX" else (TWSE_RWD_OFFICIAL_DAILY_DESCRIPTOR, parse_twse_rwd_official_daily_payload))
            report = TaiwanOfficialDailyBarRepository(self._db).stored_daily_repair_receipt(
                descriptor, start.date(), as_of=as_of)
            if report is None:
                return {}
            parsed = parse(report.raw_text, target_symbols=frozenset({instrument.symbol}))
            if (parsed.matched_row_count != 1 or len(parsed.rejected_rows) != 1 or parsed.records
                    or parsed.rejected_rows[0].trade_date != start.date() or parsed.rejected_rows[0].activity != (0, 0, 0)):
                return {}
        except (ValueError, TypeError, KeyError, AttributeError):
            return {}
        refs = (f"raw_fetch_result:{proof_id}", f"raw_fetch_result:{report.raw_result_id}")
        cutoff = datetime.combine(start.date(), TAIWAN_CLOSING_AUCTION_TIME, start.tzinfo)
        return {start + timedelta(minutes=i): refs for i in range((cutoff - start) // timedelta(minutes=1))}

    def _minute_report(self, instrument, start, end, as_of, *, provider, source, received_since):
        """One dated provider report linked to this instrument's actual persisted 1m bars."""
        binding = intraday_source_binding(provider=provider, source=source)
        bar, lineage, raw = MarketIntradayBar, MarketIntradayBarLineage, RawFetchResult
        return (self._db.query(raw).select_from(bar).join(lineage, lineage.bar_id == bar.id)
            .join(raw, raw.id == lineage.raw_result_id).join(SourceRegistry, SourceRegistry.id == raw.source_id)
            .filter(bar.provider == provider, bar.stock_id == instrument.symbol, bar.interval == "1m",
                    bar.market == instrument.venue,
                    bar.bar_time >= start.replace(tzinfo=None), bar.bar_time <= end.replace(tzinfo=None),
                    bar.source == source, lineage.provider == provider, lineage.source == source,
                    bar.source_id == raw.source_id, lineage.source_id == raw.source_id,
                    SourceRegistry.source_name == source, raw.parser_version == binding.parser_version,
                    raw.fetched_at >= _as_utc(received_since).replace(tzinfo=None),
                    raw.fetched_at <= _as_utc(as_of).replace(tzinfo=None), raw.status_code == 200,
                    raw.error_message.is_(None))
            .order_by(bar.bar_time.desc()).first())

    def _reconciled_intraday_prefix(self, instrument, start, close, as_of, bars):
        if not bars or as_of <= start or instrument.instrument_type is not InstrumentType.STOCK:
            return {}
        from app.market.tw_current_market_repository import read_breadth_price_states
        from app.market.tw_intraday_capabilities import NSTOCK_INTRADAY_PROVIDER, NSTOCK_INTRADAY_SOURCE
        sources = [b for b in bars if b.lineage.source == NSTOCK_INTRADAY_SOURCE and b.lineage.raw_receipt_id]
        if len({b.start_at for b in bars}) >= (min(as_of, close) - start) // timedelta(minutes=1):
            return {}
        if sources:
            source = max(sources, key=lambda b: (b.start_at, b.lineage.fetched_at)).lineage
            received, vendor_id, vendor_hash = source.fetched_at, source.raw_receipt_id, source.content_hash
        else:
            # The canonical series can select Fugle for every price bar. Its
            # independent NStock corroboration remains in the original receipt store.
            report = self._minute_report(instrument, start, min(as_of, close), as_of,
                provider=NSTOCK_INTRADAY_PROVIDER, source=NSTOCK_INTRADAY_SOURCE, received_since=start)
            if report is None:
                return {}
            received, vendor_id, vendor_hash = _as_utc(report.fetched_at), f"raw_fetch_result:{report.id}", report.content_hash
        states = read_breadth_price_states(self._db, venue=instrument.venue, trade_date=start.date(),
                                           symbols=(instrument.symbol,), requested_at=as_of)
        value = states.get(instrument.symbol)
        if not value or value["lineage"]["source"] != "twse_mis_live_breadth" or not received:
            return {}
        if value["price_as_of"] > received:
            # A later print cannot reconcile a minute report already received.
            # Retrieve the exchange evidence visible when that report arrived.
            earlier = read_breadth_price_states(self._db, venue=instrument.venue, trade_date=start.date(),
                symbols=(instrument.symbol,), requested_at=received).get(instrument.symbol)
            if (not earlier or value.get("previous_close") is None or
                    value["previous_close"] != earlier.get("previous_close") or
                    value.get("cumulative_volume_lots") is None or earlier.get("cumulative_volume_lots") is None or
                    value["cumulative_volume_lots"] <= earlier["cumulative_volume_lots"]):
                return {}
            value = earlier
        if not value or value["lineage"]["source"] != "twse_mis_live_breadth":
            return {}
        identities = [value["lineage"]["raw_receipt_id"], vendor_id]
        if not all(ref and ref.startswith("raw_fetch_result:") and ref.partition(":")[2].isdecimal()
                   for ref in identities):
            return {}
        raw = [self._db.get(RawFetchResult, int(ref.partition(":")[2])) for ref in identities]
        if (not all(raw) or raw[0].content_hash != value["lineage"]["content_hash"]
                or raw[1].content_hash != vendor_hash):
            return {}
        return _verified_intraday_prefix(instrument, start, as_of, bars, *raw)

    def reconciled_empty_minutes(self, instrument, trade_date, as_of, bars):
        """Verify the complete regular-lot stream against an independent session total.

        Read only receipts tied to actual bars through the provider/symbol/minute
        index. Closing-match shares reconcile the total but never become a
        continuous-session bar. A partial venue response cannot certify a gap.
        """
        from app.market.trading_calendar import TAIWAN_SESSION_OPEN_TIME, TAIWAN_SESSION_CLOSE_TIME
        from app.market.tw_intraday_capabilities import (
            FUGLE_INTRADAY_PROVIDER, FUGLE_HTTP_INTRADAY_SOURCE, NSTOCK_INTRADAY_PROVIDER, NSTOCK_INTRADAY_SOURCE,
        )
        if instrument.instrument_type.value not in {"stock", "etf"}:
            return {}
        start = datetime.combine(trade_date, TAIWAN_SESSION_OPEN_TIME, TAIPEI_TZ)
        close = datetime.combine(trade_date, TAIWAN_SESSION_CLOSE_TIME, TAIPEI_TZ)
        if as_of < close:
            return self._reconciled_intraday_prefix(instrument, start, close, as_of, bars)
        if not bars:
            return self._reported_zero_session(instrument, start, close, as_of)
        receipts = []
        for provider, source in ((FUGLE_INTRADAY_PROVIDER, FUGLE_HTTP_INTRADAY_SOURCE),
                                 (NSTOCK_INTRADAY_PROVIDER, NSTOCK_INTRADAY_SOURCE)):
            candidate = self._minute_report(instrument, start, close, as_of, provider=provider, source=source,
                                            received_since=close)
            if candidate is None:
                return self._reconciled_intraday_prefix(instrument, start, close, as_of, bars)
            if not candidate.raw_text or sha256(candidate.raw_text.encode()).hexdigest() != candidate.content_hash:
                return {}
            receipts.append(candidate)
        return _reconciled_session_gaps(instrument, start, close, receipts, bars,
            closing_total_proof=lambda last, price, lots: self._closing_total_receipt(
                instrument, close, as_of, max(raw.id for raw in receipts), last, price, lots))

    def _closing_total_receipt(self, instrument, close, as_of, upper_id, last, price, lots):
        """Check the dated last print and board-lot total against the exchange receipt."""
        from app.db.models import TaiwanCurrentBreadthSnapshot as Snapshot
        from app.market.providers.twse_mis import STOCK_INFO_URL
        from app.market.providers.tw_current_market import CurrentMarketProviderPayload, parse_current_breadth_observation
        from app.market.trading_calendar import TAIWAN_CLOSE_RESOLUTION_TIME

        confirmed_at = datetime.combine(close.date(), TAIWAN_CLOSE_RESOLUTION_TIME, close.tzinfo)
        if as_of < confirmed_at:
            return None
        # The bulk MIS stock roster excludes ETFs. TWSE's separately published
        # regular-session report corroborates the actual closing match in shares.
        if instrument.venue == "TWSE" and instrument.instrument_type is InstrumentType.ETF and last == close:
            from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
            regular = TaiwanOfficialDailyBarRepository(self._db).twse_regular_close_receipt(
                instrument.symbol, close.date(), as_of=as_of)
            if regular is not None:
                raw_id, row = regular
                return raw_id if row.close_price == price and row.trade_volume == lots * 1000 else None
        venue_receipts = self._db.query(Snapshot.source_id, Snapshot.raw_result_id).filter_by(
            venue=instrument.venue, provider="twse_mis", source="twse_mis_live_breadth")
        prior = venue_receipts.filter(Snapshot.trade_date == close.date(),
            Snapshot.event_at <= close.replace(tzinfo=None), Snapshot.fetched_at <= _as_utc(close)
        ).order_by(Snapshot.event_at.desc(), Snapshot.id.desc()).first()
        if prior is None:
            return None
        source = self._db.get(SourceRegistry, prior.source_id)
        binding = current_source_binding(provider="twse_mis", source=source.source_name) if source else None
        if binding is None or binding.descriptor.capability_id != TW_CURRENT_BREADTH_CAPABILITY_ID:
            return None
        # A confirming receipt may follow both candle responses.
        if close.date() == as_of.astimezone(TAIPEI_TZ).date():
            upper_id = max(upper_id, self._db.query(func.max(RawFetchResult.id))
                           .filter_by(source_id=prior.source_id).scalar() or upper_id)
        else:
            following = venue_receipts.filter(Snapshot.event_at > close.replace(hour=23, minute=59, tzinfo=None)
                                              ).order_by(Snapshot.event_at).first()
            if following:
                upper_id = max(upper_id, following.raw_result_id)
        # Use the dated venue anchors and actual candle receipts to bound PKs.
        # Do not scan the full raw history or load a venue's bodies at once.
        ids = self._db.query(RawFetchResult.id).filter(
            RawFetchResult.id.between(prior.raw_result_id, upper_id), RawFetchResult.source_id == prior.source_id,
            RawFetchResult.url == STOCK_INFO_URL, RawFetchResult.parser_version == binding.parser_version,
            RawFetchResult.fetched_at.between(_as_utc(confirmed_at), _as_utc(as_of)),
            RawFetchResult.status_code == 200,
        ).order_by(RawFetchResult.id.desc()).all()
        for (raw_id,) in ids:
            raw = self._db.get(RawFetchResult, raw_id)
            if not raw.raw_text or sha256(raw.raw_text.encode()).hexdigest() != raw.content_hash:
                return None
            try:
                payload = json.loads(raw.raw_text)
                if payload.get("market") != instrument.venue or payload.get("trade_date") != close.date().isoformat():
                    continue
                if raw.error_message:
                    signature = "1 validation error for MarketBreadthObservation\n  Value error, completed-session breadth cannot be provisional ["
                    if not raw.error_message.startswith(signature):
                        return None
                    # Only this superseded aggregate validation may be
                    # reconsidered. Reparse the same bytes, cutoff and venue.
                    parse_current_breadth_observation(binding=binding, venue=instrument.venue,
                        payload=CurrentMarketProviderPayload(payload=payload, status="ok", raw_text=raw.raw_text,
                                                             url=raw.url, external_calls=0),
                        fetched_at=_as_utc(raw.fetched_at), content_hash=raw.content_hash)
                rows = [row for row in payload["component_stock_rows"] if row.get("code") == instrument.symbol]
                if not rows:
                    continue
                if len(rows) == 1 and _verified_closing_total(payload, rows[0], instrument, close, confirmed_at,
                        _as_utc(raw.fetched_at), last, price, lots):
                    return raw.id
            except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
                pass
            return None
        return None

    def current_session_storage_revision(
        self, *, instrument_id: str, from_time: datetime, to_time: datetime,
    ) -> str | None:
        """Read the write-owned generation, never materialize bars to validate cache.

        It covers all sessions for this instrument (conservative invalidation).
        Old/unmigrated stores disable snapshot reuse, without a read-time repair.
        """
        inspector = inspect(self._db.connection())
        table = TaiwanTechnicalInputRevision.__tablename__
        if not inspector.has_table(table):
            return None
        if "intraday_generation" not in {item["name"] for item in inspector.get_columns(table)}:
            return None
        if self._db.get_bind().dialect.name == "sqlite" and self._db.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' "
            "AND name='tr_tw_intraday_revision_market_intraday_bar_update'"
        )).first() is None:
            return None
        generation = self._db.execute(select(TaiwanTechnicalInputRevision.intraday_generation).where(
            TaiwanTechnicalInputRevision.stock_id == instrument_id,
        )).scalar_one_or_none()
        return f"tw.intraday.g1:{generation or 0}"

    def has_bars_entering_window(
        self, *, instrument_id: str, from_time: datetime, to_time: datetime,
    ) -> bool:
        """A pre-persisted future bucket may become eligible without a write."""
        return self._db.query(MarketIntradayBar.id).filter(
            MarketIntradayBar.stock_id == instrument_id,
            MarketIntradayBar.interval == "1m",
            MarketIntradayBar.bar_time >= from_time,
            MarketIntradayBar.bar_time < to_time,
        ).first() is not None

    @staticmethod
    def _validate(requirement: DataRequirementV2) -> tuple[InstrumentTarget, BarCapabilityRequest]:
        if not isinstance(requirement.target, InstrumentTarget) or not isinstance(
            requirement.request,
            BarCapabilityRequest,
        ):
            raise ValueError("intraday repository requires instrument bar request")
        if requirement.target.instrument.market is not Market.TW:
            raise ValueError("intraday repository requires market=TW")
        if requirement.request.interval != "1m":
            raise ValueError("TW_BASE_BAR_INTERVAL_REQUIRED")
        return requirement.target, requirement.request

    def _rows(
        self,
        requirement: DataRequirementV2,
    ) -> list[
        tuple[
            MarketIntradayBar,
            MarketIntradayBarLineage,
            RawFetchResult | None,
            SourceRegistry,
        ]
    ]:
        target, request = self._validate(requirement)
        if self._schema_inspector is None:
            self._schema_inspector = inspect(self._db.connection())
        inspector = self._schema_inspector
        if not inspector.has_table(MarketIntradayBar.__tablename__):
            return []
        columns = {
            item["name"]
            for item in inspector.get_columns(MarketIntradayBar.__tablename__)
        }
        if not {
            "source_id",
            "canonical_market",
            "venue",
            "instrument_type",
        }.issubset(columns):
            return []
        # Project only the fields the canonical validator reads. Several hundred
        # bars often refer to the same receipt. Read that metadata once per id.
        bar = MarketIntradayBar
        lineage = MarketIntradayBarLineage
        bar_columns = [getattr(bar, key) for key in _BAR_FIELDS]
        lineage_columns = [getattr(lineage, key) for key in _LINEAGE_FIELDS]
        query = (
            self._db.query(
                Bundle("bar", *bar_columns),
                Bundle("lineage", *lineage_columns),
                Bundle("source", SourceRegistry.id, SourceRegistry.source_name),
            )
            .join(
                MarketIntradayBarLineage,
                MarketIntradayBarLineage.bar_id == MarketIntradayBar.id,
            )
            .join(
                SourceRegistry,
                SourceRegistry.id == MarketIntradayBarLineage.source_id,
            )
            .filter(MarketIntradayBar.stock_id == target.instrument.symbol)
            .filter(MarketIntradayBar.market == target.instrument.venue)
            .filter(MarketIntradayBar.canonical_market == Market.TW.value)
            .filter(MarketIntradayBar.venue == target.instrument.venue)
            .filter(
                MarketIntradayBar.instrument_type
                == target.instrument.instrument_type.value
            )
            .filter(MarketIntradayBar.interval == "1m")
            .filter(MarketIntradayBar.bar_time >= request.start_at)
            .filter(MarketIntradayBar.bar_time <= request.end_at)
            .order_by(
                MarketIntradayBar.provider.asc(),
                MarketIntradayBar.bar_time.desc(),
                MarketIntradayBar.id.desc(),
            )
            .limit(request.max_bars * requirement.bounds.max_candidates + 1)
        )
        rows = (_sqlite_session_rows(self._db, query, bar_columns, lineage_columns)
                if self._db.get_bind().dialect.name == "sqlite" else query.all())
        if len(rows) > request.max_bars * requirement.bounds.max_candidates:
            raise ValueError("intraday repository read exceeded bounded candidate rows")
        receipt_ids = sorted({lineage.raw_result_id for _, lineage, _ in rows if lineage.raw_result_id is not None})
        receipts = self._receipt_metadata(receipt_ids)
        return [(bar, lineage, receipts.get(lineage.raw_result_id), source) for bar, lineage, source in rows]

    def _materialized_index_content_hash(
        self,
        *,
        row: MarketIntradayBar,
        lineage: MarketIntradayBarLineage,
        source: SourceRegistry,
        component_rows_by_id: dict[int, RawFetchResult],
    ) -> tuple[str, tuple[str, ...]] | None:
        if (
            row.instrument_type != InstrumentType.INDEX.value
            or lineage.raw_result_id is not None
            or lineage.calculation_version
            != TAIWAN_INDEX_MINUTE_MATERIALIZATION_VERSION
            or lineage.raw_contract_version not in {TAIWAN_INDEX_MINUTE_RAW_CONTRACT,
                TAIWAN_INDEX_OPENING_MINUTE_RAW_CONTRACT}
        ):
            return None
        binding = current_source_binding(
            provider=row.provider,
            source=row.source,
            capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        )
        if (
            binding is None
            or binding.descriptor.authority.value != lineage.authority
            or source.id != lineage.source_id
            or source.source_name != row.source
        ):
            return None
        try:
            component_ids = tuple(
                int(value)
                for value in json.loads(
                    lineage.component_raw_result_ids_json or "[]"
                )
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not component_ids or len(component_ids) != len(set(component_ids)):
            return None
        ordered = tuple(
            component_rows_by_id.get(component_id) for component_id in component_ids
        )
        if any(item is None for item in ordered):
            return None
        opening_contract = lineage.raw_contract_version == TAIWAN_INDEX_OPENING_MINUTE_RAW_CONTRACT
        if opening_contract:
            opening = read_qualified_index_opening(self._db, raw=ordered[0],
                provider=row.provider, index_id=row.symbol, trade_date=row.bar_time.date())
            if (opening is None or opening.value != Decimal(str(row.open_price))
                    or not _as_taipei(row.bar_time) <= opening.lineage.event_at < _as_taipei(row.bar_time) + timedelta(minutes=1)
                    or opening.lineage.fetched_at > _as_utc(lineage.fetched_at)):
                return None
        if any(
            item.source_id != source.id
            or item.parser_version != binding.parser_version
            or not item.content_hash
            for item in (ordered[1:] if opening_contract else ordered)
        ):
            return None
        payload = [
            {"source_id": item.source_id, "content_hash": str(item.content_hash)}
            for item in ordered
        ]
        hashes = tuple(str(item.content_hash) for item in ordered)
        digest = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        return digest, hashes

    def _load_materialized_component_rows(
        self,
        rows: list[
            tuple[
                MarketIntradayBar,
                MarketIntradayBarLineage,
                RawFetchResult | None,
                SourceRegistry,
            ]
        ],
    ) -> dict[int, RawFetchResult]:
        """Batch-load component receipts used by materialized index Bars.

        A full index session contains roughly 265 Bars.  Loading the component
        receipt inside the per-Bar loop turns one cache read into hundreds of
        SQL statements.  Keep the same validation while reading bounded chunks
        once per repository call.
        """

        component_ids: set[int] = set()
        for row, lineage, _raw, _source in rows:
            if (
                row.instrument_type != InstrumentType.INDEX.value
                or lineage.raw_result_id is not None
                or lineage.calculation_version
                != TAIWAN_INDEX_MINUTE_MATERIALIZATION_VERSION
                or lineage.raw_contract_version not in {TAIWAN_INDEX_MINUTE_RAW_CONTRACT,
                    TAIWAN_INDEX_OPENING_MINUTE_RAW_CONTRACT}
            ):
                continue
            try:
                parsed = json.loads(lineage.component_raw_result_ids_json or "[]")
                values = tuple(int(value) for value in parsed)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if values and len(values) == len(set(values)):
                component_ids.update(values)

        return self._receipt_metadata(sorted(component_ids))

    def _receipt_metadata(self, ordered_ids: list[int]) -> dict[int, RawFetchResult]:
        by_id: dict[int, RawFetchResult] = {}
        for offset in range(0, len(ordered_ids), 500):
            batch = ordered_ids[offset : offset + 500]
            component_rows = (
                self._db.query(RawFetchResult)
                .options(load_only(*_RAW_FETCH_LINEAGE_COLUMNS))
                .filter(RawFetchResult.id.in_(batch))
                .all()
            )
            by_id.update({item.id: item for item in component_rows})
        return by_id

    def read_bar_candidates(self, requirement: DataRequirementV2) -> BarCandidateBatch:
        target, request = self._validate(requirement)
        rows = self._rows(requirement)
        component_rows_by_id = self._load_materialized_component_rows(rows)
        by_provider: dict[tuple[str, str], list[BarObservation]] = defaultdict(list)
        priorities: dict[tuple[str, str], int] = {}
        limitations_by_provider: dict[tuple[str, str], tuple[str, ...]] = {}
        rejections: list[CandidateRowRejection] = []
        accepted_counts: dict[tuple[str, str], int] = defaultdict(int)
        for row, lineage_row, raw, source in rows:
            identity = (row.provider, row.source)
            if accepted_counts[identity] >= request.max_bars:
                continue
            materialized_lineage = self._materialized_index_content_hash(
                row=row,
                lineage=lineage_row,
                source=source,
                component_rows_by_id=component_rows_by_id,
            )
            materialized_hash = (
                materialized_lineage[0]
                if materialized_lineage is not None
                else None
            )
            binding = intraday_source_binding(provider=row.provider, source=row.source)
            acquired_identity_valid = bool(
                binding is not None
                and raw is not None
                and lineage_row.provider == row.provider
                and lineage_row.source == row.source
                and row.source_id == lineage_row.source_id
                and source.id == lineage_row.source_id
                and source.source_name == row.source
                and raw.id == lineage_row.raw_result_id
                and raw.source_id == source.id
                and raw.parser_version == binding.parser_version
                and raw.content_hash is not None
                and lineage_row.authority == binding.descriptor.authority.value
                and (
                    lineage_row.raw_contract_version == binding.parser_version
                    or lineage_row.raw_contract_version.startswith(
                        f"{binding.parser_version}+"
                    )
                )
            )
            invalid_identity = not acquired_identity_valid and materialized_hash is None
            if invalid_identity:
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=lineage_row.raw_result_id,
                        event_date=_as_taipei(row.bar_time).date(),
                        reason_code="INTRADAY_LINEAGE_IDENTITY_MISMATCH",
                    )
                )
                continue
            missing = tuple(
                name
                for name in (
                    "open_price",
                    "high_price",
                    "low_price",
                    "close_price",
                )
                if getattr(row, name) is None
            )
            if missing:
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=(raw.id if raw is not None else None),
                        event_date=_as_taipei(row.bar_time).date(),
                        reason_code="MISSING_REQUIRED_OHLC",
                        missing_fields=missing,
                    )
                )
                continue
            if (row.provider == "fugle_marketdata" and row.instrument_type in {"stock", "etf"}
                    and (row.trade_volume is None or row.trade_volume <= 0)):
                rejections.append(CandidateRowRejection(
                    provider=row.provider, source=row.source, storage_row_id=row.id,
                    raw_result_id=lineage_row.raw_result_id, event_date=_as_taipei(row.bar_time).date(),
                    reason_code="INTRADAY_TRADE_VOLUME_UNCONFIRMED",
                ))
                continue
            start_at = _as_taipei(row.bar_time)
            if start_at.second != 0 or start_at.microsecond != 0:
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=(raw.id if raw is not None else None),
                        event_date=start_at.date(),
                        reason_code="INTRADAY_BUCKET_NOT_MINUTE_ALIGNED",
                    )
                )
                continue
            try:
                bar = BarObservation(
                    instrument=target.instrument,
                    lineage=SourceLineage(
                        provider=row.provider,
                        source=row.source,
                        authority=AuthorityClass(lineage_row.authority),
                        raw_contract_version=lineage_row.raw_contract_version,
                        event_at=_as_taipei(lineage_row.event_at),
                        received_at=_as_utc(lineage_row.received_at),
                        fetched_at=_as_utc(lineage_row.fetched_at),
                        cache_hit=True,
                        observation_id=f"market_intraday_bar:{row.id}",
                        raw_receipt_id=(
                            f"raw_fetch_result:{raw.id}"
                            if raw is not None
                            else None
                        ),
                        content_hash=(
                            materialized_hash
                            if materialized_hash is not None
                            else raw.content_hash if raw is not None else None
                        ),
                        component_content_hashes=(
                            materialized_lineage[1]
                            if materialized_lineage is not None
                            else ()
                        ),
                        materialization_version=(
                            TAIWAN_INDEX_MINUTE_MATERIALIZATION_VERSION
                            if materialized_lineage is not None
                            else None
                        ),
                    ),
                    interval=row.interval,
                    start_at=start_at,
                    end_at=start_at + _interval_delta(row.interval),
                    open_price=Decimal(str(row.open_price)),
                    high_price=Decimal(str(row.high_price)),
                    low_price=Decimal(str(row.low_price)),
                    close_price=Decimal(str(row.close_price)),
                    volume=(
                        Quantity(
                            value=Decimal(row.trade_volume),
                            unit=QuantityUnit.SHARE,
                        )
                        if row.trade_volume is not None
                        else None
                    ),
                    volume_status=(
                        "not_applicable"
                        if target.instrument.instrument_type is InstrumentType.INDEX
                        else "observed"
                        if row.trade_volume is not None
                        else "missing"
                    ),
                    price_basis=(
                        "raw"
                        if materialized_hash is not None
                        else "provider_default"
                    ),
                    turnover_value=(
                        Decimal(row.trade_value)
                        if row.trade_value is not None
                        else None
                    ),
                    turnover_currency=("TWD" if row.trade_value is not None else None),
                    finalization=BarFinalization(lineage_row.finalization),
                )
            except (TypeError, ValueError, ValidationError):
                rejections.append(
                    CandidateRowRejection(
                        provider=row.provider,
                        source=row.source,
                        storage_row_id=row.id,
                        raw_result_id=(raw.id if raw is not None else None),
                        event_date=start_at.date(),
                        reason_code="INVALID_CANONICAL_INTRADAY_BAR",
                    )
                )
                continue
            by_provider[identity].append(bar)
            descriptor = (
                binding.descriptor
                if binding is not None
                else current_source_binding(
                    provider=row.provider,
                    source=row.source,
                    capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
                ).descriptor
            )
            priorities[identity] = descriptor.priority
            limitations_by_provider[identity] = descriptor.limitations
            accepted_counts[identity] += 1

        candidates: list[BarSeriesCandidate] = []
        event_times: list[datetime] = []
        freshness_values: list[EvidenceFreshness] = []
        for identity, reverse_bars in by_provider.items():
            bars = tuple(sorted(reverse_bars, key=lambda item: item.start_at))
            if not bars:
                continue
            latest_event = bars[-1].lineage.event_at
            age = (
                (requirement.requested_at - latest_event).total_seconds()
                if latest_event is not None
                else float("inf")
            )
            freshness = (
                EvidenceFreshness.LIVE
                if -300 <= age <= requirement.freshness.max_age_seconds
                else EvidenceFreshness.STALE
            )
            if latest_event is not None:
                event_times.append(latest_event)
            freshness_values.append(freshness)
            candidates.append(
                BarSeriesCandidate(
                    bars=bars,
                    freshness=freshness,
                    provider_priority=priorities[identity],
                    session=requirement.session,
                    limitations=limitations_by_provider[identity],
                )
            )
        candidates.sort(key=lambda item: item.provider_priority)
        limitations = (
            ()
            if candidates
            else ("TW_INTRADAY_CANONICAL_CACHE_MISSING",)
        )
        return BarCandidateBatch(
            candidates=tuple(candidates[: requirement.bounds.max_candidates]),
            dataset_health=evaluate_taiwan_candidate_dataset_health(
                requirement,
                dataset_id="tw.intraday.bars",
                eligible=is_taiwan_trading_day(
                    requirement.requested_at.astimezone(TAIPEI_TZ).date()
                ),
                event_times=event_times,
                freshness_values=freshness_values,
                partial=bool(rejections),
            ),
            rejections=tuple(rejections),
            limitations=limitations,
        )

    def lineage_metadata(
        self,
        observation_ids: tuple[str, ...],
    ) -> dict[str, dict[str, object | None]]:
        row_ids: list[int] = []
        for observation_id in observation_ids:
            prefix = "market_intraday_bar:"
            if observation_id.startswith(prefix):
                try:
                    row_ids.append(int(observation_id.removeprefix(prefix)))
                except ValueError:
                    continue
        if not row_ids:
            return {}
        rows = (
            self._db.query(MarketIntradayBarLineage)
            .filter(MarketIntradayBarLineage.bar_id.in_(row_ids))
            .all()
        )
        return {
            f"market_intraday_bar:{row.bar_id}": {
                "source_interval": row.source_interval,
                "calculation_version": row.calculation_version,
                "component_raw_result_ids": row.component_raw_result_ids_json,
            }
            for row in rows
        }


__all__ = ["TaiwanIntradayBarRepository"]
