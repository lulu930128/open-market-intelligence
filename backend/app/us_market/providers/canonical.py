"""Pure canonical conversion for already-acquired US provider payloads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    CanonicalMarketSnapshot,
    InstrumentKey,
    InstrumentType,
    Market,
    MarketSession,
    MarketSessionContext,
    ObservationState,
    Quantity,
    QuantityUnit,
    QuoteObservation,
    SourceLineage,
    TradeObservationState,
)
from app.market_data.integration_contracts import ProviderTimeframe
from app.us_market.market_data.massive_symbols import massive_index_provider_symbol
from app.us_market.symbols import yahoo_chart_symbol
from app.us_market.trading_calendar import (
    is_us_historical_daily_receipt,
    us_session_close_time,
)
from app.us_market.session_policy import us_session_for_timestamp
from app.us_market.volume_semantics import normalize_yahoo_intraday_volume


US_EASTERN = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class MassiveGroupedDailyBatch:
    bars: tuple[BarObservation, ...]
    diagnostics: dict


def canonical_massive_grouped_daily_payload(
    *, payload: Mapping[str, Any], instruments: Mapping[str, InstrumentKey],
    trade_date: date, fetched_at: datetime,
) -> MassiveGroupedDailyBatch:
    """Exact-date, raw-only conversion; universe admission belongs to StockMaster."""
    from collections import Counter
    from app.us_market.providers.massive import require_grouped_daily_available

    require_grouped_daily_available(trade_date=trade_date, now=fetched_at)
    if payload.get("adjusted") is not False:
        raise ValueError("MASSIVE_GROUPED_RAW_BASIS_REQUIRED")
    if payload.get("status") != "OK":
        raise ValueError("MASSIVE_GROUPED_STATUS_NOT_OK")
    results = payload.get("results")
    if not isinstance(results, list) or len(results) > 20_000:
        raise ValueError("MASSIVE_GROUPED_RESULTS_INVALID_OR_OVERSIZE")
    symbols = Counter(row.get("T") for row in results if isinstance(row, dict) and isinstance(row.get("T"), str))
    rejected = Counter()
    bars = []
    for row in results:
        if not isinstance(row, dict) or not isinstance(row.get("T"), str):
            rejected["MALFORMED_ROW"] += 1
            continue
        symbol = row["T"]
        instrument = instruments.get(symbol)
        if instrument is None:
            rejected["OUTSIDE_ELIGIBLE_STOCKMASTER_UNIVERSE"] += 1
            continue
        if symbols[symbol] != 1:
            rejected["DUPLICATE_SYMBOL"] += 1
            continue
        if instrument.instrument_type is not InstrumentType.STOCK or instrument.market is not Market.US:
            raise ValueError("MASSIVE_GROUPED_REQUIRES_ADMITTED_US_STOCKS")
        try:
            if isinstance(row.get("t"), bool):
                raise ValueError("invalid timestamp")
            event_at = _massive_unix_datetime(row.get("t"))
            if event_at.astimezone(US_EASTERN).date() != trade_date:
                raise ValueError("wrong ET session")
        except (ValueError, TypeError, OverflowError):
            rejected["INVALID_ET_SESSION_TIMESTAMP"] += 1
            continue
        prices = _positive_ohlc(*(row.get(key) for key in ("o", "h", "l", "c")))
        volume = _decimal(row.get("v"))
        if prices is None or volume is None or volume < 0 or isinstance(row.get("v"), bool):
            rejected["INVALID_OHLC_OR_SHARES"] += 1
            continue
        if len(format(volume, "f")) > 64:
            rejected["SHARES_PRECISION_STORAGE_BOUND"] += 1
            continue
        bars.append(BarObservation(
            instrument=instrument,
            lineage=_lineage(provider="massive", source="massive.stocks.grouped.1d",
                             event_at=event_at, fetched_at=fetched_at,
                             raw_contract_version="massive.stocks.grouped.v2"),
            interval="1d", start_at=datetime.combine(trade_date, time(9, 30), tzinfo=US_EASTERN),
            end_at=datetime.combine(trade_date, us_session_close_time(trade_date), tzinfo=US_EASTERN),
            open_price=prices[0], high_price=prices[1], low_price=prices[2], close_price=prices[3],
            volume=Quantity(value=volume, unit=QuantityUnit.SHARE), volume_status="observed",
            price_basis="raw", finalization=BarFinalization.FINAL,
            limitations=("RAW_PRICE_RETURN_CORPORATE_ACTION_UNVERIFIED",),
        ))
    admitted = {bar.instrument.symbol for bar in bars}
    count_matches = type(payload.get("resultsCount")) is int and payload["resultsCount"] == len(results)
    incomplete = bool(set(instruments) - admitted) or not count_matches or bool(payload.get("next_url"))
    incomplete = incomplete or any(k != "OUTSIDE_ELIGIBLE_STOCKMASTER_UNIVERSE" for k in rejected)
    return MassiveGroupedDailyBatch(tuple(bars), {
        "status": "partial" if incomplete or not instruments else "complete",
        "trade_date": trade_date.isoformat(), "price_basis": "raw", "volume_unit": "shares",
        "eligible_count": len(instruments), "received_count": len(results), "accepted_count": len(bars),
        "missing_count": len(set(instruments) - admitted), "rejected_counts": dict(rejected),
        "provider_count_matches": count_matches, "pagination_unfollowed": bool(payload.get("next_url")),
        "turnover_status": "unavailable", "turnover_reason": "VWAP_TIMES_VOLUME_IS_NOT_REPORTED_TURNOVER",
    })
_INTERVAL_DURATION = {
    "1m": timedelta(minutes=1),
    "1d": timedelta(days=1),
}
_TWELVE_INTERVALS = {
    "1min": ("1m", timedelta(minutes=1)),
    "5min": ("5m", timedelta(minutes=5)),
    "15min": ("15m", timedelta(minutes=15)),
    "30min": ("30m", timedelta(minutes=30)),
    "45min": ("45m", timedelta(minutes=45)),
    "1h": ("1h", timedelta(hours=1)),
}


@dataclass(frozen=True, slots=True)
class CanonicalUSMarketData:
    instrument: InstrumentKey
    provider: str
    interval: str
    price_basis: str
    snapshot: CanonicalMarketSnapshot | None
    bars: tuple[BarObservation, ...]
    skipped_bar_count: int = 0
    limitations: tuple[str, ...] = ()
    provider_timeframe: ProviderTimeframe | None = None

    def __post_init__(self) -> None:
        if self.instrument.market is not Market.US:
            raise ValueError("canonical US market data requires a US instrument")
        if self.snapshot is not None and self.snapshot.instrument != self.instrument:
            raise ValueError("snapshot identity does not match the canonical batch")
        if any(bar.instrument != self.instrument for bar in self.bars):
            raise ValueError("bar identity does not match the canonical batch")
        if any(bar.interval != self.interval for bar in self.bars):
            raise ValueError("bar interval does not match the canonical batch")


def _require_aware(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _value(values: Any, index: int) -> Any:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return None
    return values[index] if 0 <= index < len(values) else None


def _positive_ohlc(
    open_value: Any,
    high_value: Any,
    low_value: Any,
    close_value: Any,
) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
    values = tuple(_decimal(value) for value in (open_value, high_value, low_value, close_value))
    if any(value is None or value <= 0 for value in values):
        return None
    open_price, high_price, low_price, close_price = values
    if high_price < max(open_price, low_price, close_price):
        return None
    if low_price > min(open_price, high_price, close_price):
        return None
    return open_price, high_price, low_price, close_price


def _session_in_scope(session: MarketSession, session_scope: str) -> bool:
    if session_scope == "all":
        return session in {
            MarketSession.PRE_OPEN,
            MarketSession.CONTINUOUS,
            MarketSession.CLOSING_AUCTION,
            MarketSession.POST_CLOSE,
        }
    if session_scope == "extended":
        return session in {MarketSession.PRE_OPEN, MarketSession.POST_CLOSE}
    if session_scope == "regular":
        return session in {
            MarketSession.CONTINUOUS,
            MarketSession.CLOSING_AUCTION,
        }
    raise ValueError("session_scope must be one of: regular, extended, all")


def _lineage(
    *,
    provider: str,
    source: str,
    event_at: datetime,
    fetched_at: datetime,
    raw_contract_version: str,
) -> SourceLineage:
    return SourceLineage(
        provider=provider,
        source=source,
        authority=AuthorityClass.VENDOR,
        raw_contract_version=raw_contract_version,
        event_at=event_at,
        fetched_at=fetched_at,
    )


def _quantity(value: Any) -> Quantity | None:
    parsed = _decimal(value)
    if parsed is None or parsed < 0:
        return None
    return Quantity(value=parsed, unit=QuantityUnit.SHARE)


def _snapshot_from_bars(
    *,
    instrument: InstrumentKey,
    bars: tuple[BarObservation, ...],
    previous_close: Decimal | None,
    currency: str | None,
) -> CanonicalMarketSnapshot | None:
    if not bars:
        return None
    latest = bars[-1]
    session = (
        MarketSession.POST_CLOSE
        if latest.interval == "1d"
        else us_session_for_timestamp(latest.start_at)
    )
    quote = QuoteObservation(
        instrument=instrument,
        lineage=latest.lineage,
        trade_date=latest.start_at.astimezone(US_EASTERN).date(),
        currency=currency,
        state=ObservationState.AVAILABLE,
        trade_state=TradeObservationState.TRADE_OBSERVED,
        last_trade_price=latest.close_price,
        open_price=latest.open_price,
        high_price=latest.high_price,
        low_price=latest.low_price,
        previous_close=previous_close,
    )
    return CanonicalMarketSnapshot(
        instrument=instrument,
        session=MarketSessionContext(
            market=Market.US,
            session=session,
            observed_at=latest.lineage.event_at or latest.end_at,
            trade_date=quote.trade_date,
        ),
        quote=quote,
    )


def replay_equity_history_start(*, instrument, provider, body, url, fetched_at, first, start):
    """Recheck the first session of an already acquired, unpaginated daily response."""
    from urllib.parse import parse_qs, quote
    from .alpaca import ALPACA_STOCK_BARS_URL
    from .yahoo import YAHOO_CHART_URL

    symbol = instrument.symbol
    endpoint, _, query = url.partition("?")
    params = parse_qs(query, strict_parsing=True, keep_blank_values=True)
    if provider == "yahoo_chart":
        # Old receipts can use the exact listing spelling. The URL and
        # metadata must always attest the same share class and spelling.
        wire_symbol = (symbol if endpoint == YAHOO_CHART_URL.format(symbol=quote(symbol, safe=""))
                       else yahoo_chart_symbol(symbol))
        if (endpoint != YAHOO_CHART_URL.format(symbol=quote(wire_symbol, safe=""))
                or params != {"range": ["10y"], "interval": ["1d"], "includePrePost": ["false"]}
                or body["chart"].get("error") is not None or len(body["chart"]["result"]) != 1):
            return None
        result = body["chart"]["result"][0]
        meta = result["meta"]
        stamp = meta["firstTradeDate"]
        if (meta["symbol"] != wire_symbol or meta["currency"] != "USD" or meta["instrumentType"] != "EQUITY"
                or meta["exchangeTimezoneName"] != "America/New_York" or type(stamp) is not int
                or datetime.fromtimestamp(stamp, US_EASTERN).date() != first
                or min(result["timestamp"]) != result["timestamp"][0]
                or datetime.fromtimestamp(result["timestamp"][0], US_EASTERN).date() != first):
            return None
        batch = canonical_yahoo_chart_payload(instrument=instrument, payload=body, fetched_at=fetched_at,
                                             interval="1d", provider_symbol=wire_symbol)
    elif provider == "alpaca":
        if (endpoint != ALPACA_STOCK_BARS_URL.format(symbol=quote(symbol, safe=""))
                or set(params) != {"timeframe", "start", "end", "limit", "feed", "adjustment", "sort"}
                or any(len(values) != 1 for values in params.values())
                or params["timeframe"] != ["1Day"] or params["feed"] != ["sip"]
                or params["adjustment"] != ["raw"] or params["sort"] != ["asc"]
                or body["symbol"] != symbol or body["next_page_token"] is not None):
            return None
        since, until = (datetime.fromisoformat(params[key][0]) for key in ("start", "end"))
        if (since.utcoffset() is None or until.utcoffset() is None
                or since > datetime.combine(start, time(9, 30), US_EASTERN)
                or until < datetime.combine(first, us_session_close_time(first), US_EASTERN)):
            return None
        batch = canonical_alpaca_stock_bars_payload(instrument=instrument, payload=body, fetched_at=fetched_at, interval="1d")
    else:
        return None
    if (batch.skipped_bar_count or not batch.bars
            or min(bar.end_at for bar in batch.bars).astimezone(US_EASTERN).date() != first
            or batch.bars[0].end_at.astimezone(US_EASTERN).date() != first):
        return None
    return batch.bars[0]


def canonical_yahoo_chart_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    interval: str,
    session_scope: str = "all",
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert one already-acquired Yahoo chart payload without IO or persistence."""

    if instrument.market is not Market.US:
        raise ValueError("Yahoo US adapter requires a US instrument")
    _require_aware(fetched_at, "fetched_at")
    duration = _INTERVAL_DURATION.get(interval)
    if duration is None:
        raise ValueError("Yahoo canonical adapter supports only 1m and 1d")
    result_rows = payload.get("chart", {}).get("result") if isinstance(payload, Mapping) else None
    result = result_rows[0] if isinstance(result_rows, list) and result_rows else None
    if not isinstance(result, Mapping):
        raise ValueError("Yahoo chart payload has no result")
    meta = result.get("meta") if isinstance(result.get("meta"), Mapping) else {}
    chart_symbol = yahoo_chart_symbol(instrument.symbol)
    expected_symbol = str(provider_symbol or chart_symbol).strip().upper()
    mapped = chart_symbol != instrument.symbol
    payload_symbol = str(meta.get("symbol") or ("" if mapped else expected_symbol)).strip().upper()
    if payload_symbol != expected_symbol or (mapped and expected_symbol not in (instrument.symbol, chart_symbol)):
        raise ValueError("Yahoo payload symbol does not match the provider symbol")
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    quote_rows = indicators.get("quote") if isinstance(indicators, Mapping) else None
    quote = quote_rows[0] if isinstance(quote_rows, list) and quote_rows else None
    if not isinstance(timestamps, list) or not isinstance(quote, Mapping):
        raise ValueError("Yahoo chart payload has no timestamp/quote series")

    bars: list[BarObservation] = []
    minute_bars: dict[datetime, tuple[datetime, BarObservation]] = {}
    future_event_count = 0
    skipped = 0
    extended_zero_volume_count = 0
    duplicate_minute_count = 0
    for index, raw_timestamp in enumerate(timestamps):
        try:
            provider_event_at = datetime.fromtimestamp(
                int(raw_timestamp),
                tz=US_EASTERN,
            )
        except (OSError, OverflowError, TypeError, ValueError):
            skipped += 1
            continue
        # Compare the original exchange tick before picking the latest tick for
        # its minute. A future duplicate must not displace an observed price.
        if interval == "1m" and provider_event_at > fetched_at:
            future_event_count += 1
            continue
        start_at = (
            provider_event_at.replace(second=0, microsecond=0)
            if interval == "1m"
            else provider_event_at
        )
        session = (
            MarketSession.POST_CLOSE
            if interval == "1d"
            else us_session_for_timestamp(start_at)
        )
        if interval == "1m" and not _session_in_scope(session, session_scope):
            continue
        ohlc = _positive_ohlc(
            _value(quote.get("open"), index),
            _value(quote.get("high"), index),
            _value(quote.get("low"), index),
            _value(quote.get("close"), index),
        )
        if ohlc is None:
            skipped += 1
            continue
        if interval == "1d":
            trade_date = start_at.astimezone(US_EASTERN).date()
            start_at = datetime.combine(trade_date, time(9, 30), tzinfo=US_EASTERN)
            end_at = datetime.combine(
                trade_date,
                us_session_close_time(trade_date),
                tzinfo=US_EASTERN,
            )
        else:
            end_at = start_at + duration
        finalization = (
            BarFinalization.FINAL
            if (is_us_historical_daily_receipt(trade_date=trade_date, fetched_at=fetched_at)
                if interval == "1d" else fetched_at.astimezone(US_EASTERN) >= end_at)
            else BarFinalization.PROVISIONAL
        )
        open_price, high_price, low_price, close_price = ohlc
        raw_volume = _value(quote.get("volume"), index)
        index_volume_not_applicable = (
            instrument.instrument_type is InstrumentType.INDEX
        )
        parsed_volume = (
            None
            if index_volume_not_applicable
            else _quantity(raw_volume)
        )
        if interval == "1m" and not index_volume_not_applicable:
            normalized_volume, volume_status = normalize_yahoo_intraday_volume(
                int(parsed_volume.value) if parsed_volume is not None else None,
                session=(
                    "pre_market"
                    if session is MarketSession.PRE_OPEN
                    else "after_hours"
                    if session is MarketSession.POST_CLOSE
                    else "regular"
                ),
            )
            if volume_status == "provider_unavailable":
                extended_zero_volume_count += 1
            parsed_volume = _quantity(normalized_volume)
        bar = BarObservation(
            instrument=instrument,
            lineage=_lineage(
                provider="yahoo_chart",
                source=f"yahoo.chart.{interval}",
                event_at=(provider_event_at if interval == "1m" else end_at),
                fetched_at=fetched_at,
                raw_contract_version="yahoo.chart.v8",
            ),
            interval=interval,
            start_at=start_at,
            end_at=end_at,
            open_price=open_price,
            high_price=high_price,
            low_price=low_price,
            close_price=close_price,
            volume=parsed_volume,
            volume_status=(
                "not_applicable"
                if index_volume_not_applicable
                else "observed"
                if parsed_volume is not None
                else "missing"
            ),
            price_basis="raw",
            finalization=finalization,
        )
        if interval == "1m":
            existing = minute_bars.get(start_at)
            if existing is not None:
                duplicate_minute_count += 1
            if existing is None or provider_event_at >= existing[0]:
                minute_bars[start_at] = (provider_event_at, bar)
        else:
            bars.append(bar)
    if interval == "1m":
        bars.extend(bar for _, bar in minute_bars.values())
    bars.sort(key=lambda item: item.start_at)
    limitations = tuple(
        code
        for code, present in (
            ("YAHOO_FUTURE_INTRADAY_EVENT_DEFERRED", future_event_count > 0),
            ("MALFORMED_BARS_SKIPPED", skipped > 0),
            (
                "YAHOO_DUPLICATE_MINUTE_BARS_DEDUPLICATED",
                duplicate_minute_count > 0,
            ),
            (
                "YAHOO_EXTENDED_VOLUME_ZERO_FILLED",
                extended_zero_volume_count > 0,
            ),
            (
                "US_INDEX_VOLUME_NOT_APPLICABLE",
                instrument.instrument_type is InstrumentType.INDEX,
            ),
        )
        if present
    )
    canonical_bars = tuple(bars)
    currency = str(meta.get("currency") or "USD").strip().upper()
    previous_close = _decimal(meta.get("chartPreviousClose") or meta.get("previousClose"))
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="yahoo_chart",
        interval=interval,
        price_basis="raw",
        snapshot=_snapshot_from_bars(
            instrument=instrument,
            bars=canonical_bars,
            previous_close=previous_close,
            currency=currency,
        ),
        bars=canonical_bars,
        skipped_bar_count=skipped + future_event_count,
        limitations=limitations,
    )


def canonical_alphavantage_daily_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert one already-acquired Alpha Vantage daily payload."""

    if instrument.market is not Market.US:
        raise ValueError("Alpha Vantage US adapter requires a US instrument")
    _require_aware(fetched_at, "fetched_at")
    metadata = payload.get("Meta Data")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    expected_symbol = str(provider_symbol or instrument.symbol).strip().upper()
    payload_symbol = str(metadata.get("2. Symbol") or expected_symbol).strip().upper()
    if payload_symbol != expected_symbol:
        raise ValueError("Alpha Vantage payload symbol does not match the provider symbol")
    series_key = next(
        (
            key
            for key, value in payload.items()
            if str(key).startswith("Time Series (Daily)") and isinstance(value, Mapping)
        ),
        None,
    )
    if series_key is None:
        raise ValueError("Alpha Vantage payload has no daily time series")
    series = payload[series_key]
    bars: list[BarObservation] = []
    skipped = 0
    adjusted_available = False
    for raw_date, row in series.items():
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        try:
            trade_date = date.fromisoformat(str(raw_date))
        except ValueError:
            skipped += 1
            continue
        ohlc = _positive_ohlc(
            row.get("1. open"),
            row.get("2. high"),
            row.get("3. low"),
            row.get("4. close"),
        )
        if ohlc is None:
            skipped += 1
            continue
        adjusted_available = adjusted_available or _decimal(row.get("5. adjusted close")) is not None
        start_at = datetime.combine(trade_date, time(9, 30), tzinfo=US_EASTERN)
        end_at = datetime.combine(
            trade_date,
            us_session_close_time(trade_date),
            tzinfo=US_EASTERN,
        )
        open_price, high_price, low_price, close_price = ohlc
        bars.append(
            BarObservation(
                instrument=instrument,
                lineage=_lineage(
                    provider="alphavantage",
                    source="alphavantage.time_series_daily",
                    event_at=end_at,
                    fetched_at=fetched_at,
                    raw_contract_version="alphavantage.daily.v1",
                ),
                interval="1d",
                start_at=start_at,
                end_at=end_at,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=_quantity(row.get("6. volume", row.get("5. volume"))),
                volume_status=(
                    "observed"
                    if _quantity(row.get("6. volume", row.get("5. volume"))) is not None
                    else "not_applicable"
                    if instrument.instrument_type is InstrumentType.INDEX
                    else "missing"
                ),
                price_basis="raw",
                finalization=(
                    BarFinalization.FINAL
                    if trade_date < fetched_at.astimezone(US_EASTERN).date()
                    else BarFinalization.PROVISIONAL
                ),
            )
        )
    bars.sort(key=lambda item: item.start_at)
    limitations: list[str] = []
    if skipped:
        limitations.append("MALFORMED_BARS_SKIPPED")
    if adjusted_available:
        limitations.append("ADJUSTED_CLOSE_AVAILABLE_BUT_BARS_REMAIN_RAW")
    canonical_bars = tuple(bars)
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="alphavantage",
        interval="1d",
        price_basis="raw",
        snapshot=_snapshot_from_bars(
            instrument=instrument,
            bars=canonical_bars,
            previous_close=None,
            currency="USD",
        ),
        bars=canonical_bars,
        skipped_bar_count=skipped,
        limitations=tuple(limitations),
    )


def _provider_datetime(
    value: Any,
    *,
    default_timezone: ZoneInfo,
) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value or "").strip()
    if not text:
        raise ValueError("provider timestamp is missing")
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("provider timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=default_timezone)
    return parsed


def canonical_alpaca_stock_bars_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    provider_symbol: str | None = None,
    interval: str = "1d",
) -> CanonicalUSMarketData:
    """Convert one already-acquired Alpaca SIP stock-bar response."""
    if interval not in {"1d", "1m"}:
        raise ValueError("Unsupported Alpaca stock-bar interval")

    if instrument.market is not Market.US:
        raise ValueError("Alpaca US adapter requires a US instrument")
    if instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
        raise ValueError("Alpaca stock bars support only US stocks and ETFs")
    _require_aware(fetched_at, "fetched_at")
    expected_symbol = str(provider_symbol or instrument.symbol).strip().upper()
    payload_symbol = str(payload.get("symbol") or expected_symbol).strip().upper()
    if payload_symbol != expected_symbol:
        raise ValueError("Alpaca payload symbol does not match the provider symbol")
    raw_bars = payload.get("bars")
    if (interval == "1m" and "bars" in payload and raw_bars is None and payload.get("symbol") == expected_symbol
            and "next_page_token" in payload and payload["next_page_token"] is None):
        raw_bars = []
    if isinstance(raw_bars, Mapping):
        raw_bars = raw_bars.get(expected_symbol)
    if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
        raise ValueError("Alpaca payload has no stock bars")

    bars: list[BarObservation] = []
    skipped = 0
    for row in raw_bars:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        try:
            provider_at = _provider_datetime(
                row.get("t"),
                default_timezone=US_EASTERN,
            )
        except ValueError:
            skipped += 1
            continue
        trade_date = provider_at.astimezone(US_EASTERN).date()
        ohlc = _positive_ohlc(
            row.get("o"),
            row.get("h"),
            row.get("l"),
            row.get("c"),
        )
        if ohlc is None:
            skipped += 1
            continue
        start_at = datetime.combine(trade_date, time(9, 30), tzinfo=US_EASTERN)
        end_at = datetime.combine(
            trade_date,
            us_session_close_time(trade_date),
            tzinfo=US_EASTERN,
        )
        open_price, high_price, low_price, close_price = ohlc
        if interval == "1m":
            start_at = provider_at
            end_at = provider_at + timedelta(minutes=1)
        volume = _quantity(row.get("v"))
        bars.append(
            BarObservation(
                instrument=instrument,
                lineage=_lineage(
                    provider="alpaca",
                    source=f"alpaca.sip.stock_bars.{interval}",
                    event_at=end_at,
                    fetched_at=fetched_at,
                    raw_contract_version="alpaca.stock_bars.v2",
                ),
                interval=interval,
                start_at=start_at,
                end_at=end_at,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                volume_status="observed" if volume is not None else "missing",
                price_basis="raw",
                finalization=(
                    BarFinalization.FINAL
                    if fetched_at.astimezone(US_EASTERN) >= end_at
                    else BarFinalization.PROVISIONAL
                ),
            )
        )
    bars.sort(key=lambda item: item.start_at)
    if any(
        current.start_at == following.start_at
        for current, following in zip(bars, bars[1:])
    ):
        raise ValueError("Alpaca payload contains duplicate daily bar timestamps")
    limitations = ["ALPACA_SIP_DELAYED_EVIDENCE"]
    if skipped:
        limitations.append("MALFORMED_BARS_SKIPPED")
    if payload.get("next_page_token"):
        limitations.append("ALPACA_PAGINATION_TRUNCATED")
    canonical_bars = tuple(bars)
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="alpaca",
        interval=interval,
        price_basis="raw",
        provider_timeframe=ProviderTimeframe.DELAYED if interval == "1m" else None,
        snapshot=_snapshot_from_bars(
            instrument=instrument,
            bars=canonical_bars,
            previous_close=None,
            currency="USD",
        ),
        bars=canonical_bars,
        skipped_bar_count=skipped,
        limitations=tuple(limitations),
    )


def canonical_twelve_data_quote_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert a Twelve Data quote response without provider IO."""

    if instrument.market is not Market.US:
        raise ValueError("Twelve Data US adapter requires a US instrument")
    _require_aware(fetched_at, "fetched_at")
    expected_symbol = str(provider_symbol or instrument.symbol).strip().upper()
    payload_symbol = str(payload.get("symbol") or expected_symbol).strip().upper()
    if payload_symbol != expected_symbol:
        raise ValueError("Twelve Data payload symbol does not match the provider symbol")
    price = _decimal(payload.get("close") or payload.get("price"))
    if price is None or price <= 0:
        raise ValueError("Twelve Data quote has no valid last price")
    event_at = _provider_datetime(
        payload.get("timestamp", payload.get("datetime", fetched_at)),
        default_timezone=US_EASTERN,
    )
    lineage = _lineage(
        provider="twelve_data",
        source="twelve_data.quote",
        event_at=event_at,
        fetched_at=fetched_at,
        raw_contract_version="twelve_data.quote.v1",
    )
    cumulative_quantity = _quantity(payload.get("volume"))
    quote = QuoteObservation(
        instrument=instrument,
        lineage=lineage,
        trade_date=event_at.astimezone(US_EASTERN).date(),
        currency=str(payload.get("currency") or "USD"),
        state=ObservationState.AVAILABLE,
        trade_state=TradeObservationState.TRADE_OBSERVED,
        last_trade_price=price,
        cumulative_quantity=cumulative_quantity,
        open_price=_decimal(payload.get("open")),
        high_price=_decimal(payload.get("high")),
        low_price=_decimal(payload.get("low")),
        previous_close=_decimal(payload.get("previous_close")),
    )
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="twelve_data",
        interval="quote",
        price_basis="raw",
        snapshot=CanonicalMarketSnapshot(
            instrument=instrument,
            session=MarketSessionContext(
                market=Market.US,
                session=us_session_for_timestamp(event_at),
                observed_at=event_at,
                trade_date=quote.trade_date,
            ),
            quote=quote,
        ),
        bars=(),
        limitations=("PARTIAL_US_MARKET_VOLUME",),
    )


def canonical_twelve_data_intraday_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    interval: str,
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert a Twelve Data time_series response into canonical intraday bars."""

    if instrument.market is not Market.US:
        raise ValueError("Twelve Data US adapter requires a US instrument")
    _require_aware(fetched_at, "fetched_at")
    interval_contract = _TWELVE_INTERVALS.get(interval)
    if interval_contract is None:
        raise ValueError("unsupported Twelve Data intraday interval")
    canonical_interval, duration = interval_contract
    metadata = payload.get("meta")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    expected_symbol = str(provider_symbol or instrument.symbol).strip().upper()
    payload_symbol = str(metadata.get("symbol") or expected_symbol).strip().upper()
    if payload_symbol != expected_symbol:
        raise ValueError("Twelve Data payload symbol does not match the provider symbol")
    timezone_name = str(metadata.get("exchange_timezone") or "America/New_York")
    try:
        exchange_timezone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError("Twelve Data exchange timezone is invalid") from exc
    values = payload.get("values")
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise ValueError("Twelve Data payload has no time-series values")

    bars: list[BarObservation] = []
    skipped = 0
    for row in values:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        try:
            start_at = _provider_datetime(
                row.get("datetime"),
                default_timezone=exchange_timezone,
            )
        except ValueError:
            skipped += 1
            continue
        ohlc = _positive_ohlc(
            row.get("open"),
            row.get("high"),
            row.get("low"),
            row.get("close"),
        )
        if ohlc is None:
            skipped += 1
            continue
        end_at = start_at + duration
        open_price, high_price, low_price, close_price = ohlc
        volume = _quantity(row.get("volume"))
        bars.append(
            BarObservation(
                instrument=instrument,
                lineage=_lineage(
                    provider="twelve_data",
                    source=f"twelve_data.time_series.{interval}",
                    event_at=end_at,
                    fetched_at=fetched_at,
                    raw_contract_version="twelve_data.time_series.v1",
                ),
                interval=canonical_interval,
                start_at=start_at,
                end_at=end_at,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                volume_status="observed" if volume is not None else "missing",
                price_basis="raw",
                finalization=(
                    BarFinalization.FINAL
                    if fetched_at >= end_at.astimezone(fetched_at.tzinfo)
                    else BarFinalization.PROVISIONAL
                ),
            )
        )
    bars.sort(key=lambda item: item.start_at)
    if any(
        current.start_at == following.start_at
        for current, following in zip(bars, bars[1:])
    ):
        raise ValueError("Twelve Data payload contains duplicate bar timestamps")
    canonical_bars = tuple(bars)
    limitations = ["PARTIAL_US_MARKET_VOLUME"]
    if skipped:
        limitations.append("MALFORMED_BARS_SKIPPED")
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="twelve_data",
        interval=canonical_interval,
        price_basis="raw",
        snapshot=_snapshot_from_bars(
            instrument=instrument,
            bars=canonical_bars,
            previous_close=None,
            currency=str(metadata.get("currency") or "USD"),
        ),
        bars=canonical_bars,
        skipped_bar_count=skipped,
        limitations=tuple(limitations),
    )


def _massive_unix_datetime(value: Any) -> datetime:
    try:
        raw = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Massive payload timestamp is invalid") from exc
    absolute = abs(raw)
    divisor = 1_000_000_000 if absolute >= 10**16 else 1_000 if absolute >= 10**11 else 1
    try:
        return datetime.fromtimestamp(raw / divisor, tz=timezone.utc)
    except (OSError, OverflowError, ValueError) as exc:
        raise ValueError("Massive payload timestamp is out of range") from exc


def _massive_timeframe(value: Any) -> ProviderTimeframe:
    normalized = str(value or "").strip().upper().replace("_", "-")
    if normalized in {"REAL-TIME", "REALTIME"}:
        return ProviderTimeframe.REAL_TIME
    if normalized == "DELAYED":
        return ProviderTimeframe.DELAYED
    if normalized in {"END-OF-DAY", "EOD"}:
        return ProviderTimeframe.END_OF_DAY
    return ProviderTimeframe.UNKNOWN


def _massive_optional_timeframe(value: Any) -> ProviderTimeframe | None:
    normalized = str(value or "").strip().upper().replace("_", "-")
    if normalized in {"REAL-TIME", "REALTIME", "DELAYED", "END-OF-DAY", "EOD"}:
        return _massive_timeframe(normalized)
    return None


def _massive_timeframe_limitations(
    timeframe: ProviderTimeframe,
) -> tuple[str, ...]:
    if timeframe is ProviderTimeframe.REAL_TIME:
        return ()
    if timeframe is ProviderTimeframe.DELAYED:
        return ("MASSIVE_PROVIDER_TIMEFRAME_DELAYED",)
    if timeframe is ProviderTimeframe.END_OF_DAY:
        return ("MASSIVE_PROVIDER_TIMEFRAME_END_OF_DAY",)
    return ("MASSIVE_PROVIDER_TIMEFRAME_UNKNOWN",)


def canonical_massive_index_snapshot_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert one Massive index snapshot without IO or persistence."""

    if instrument.market is not Market.US:
        raise ValueError("Massive adapter requires a US instrument")
    if instrument.instrument_type is not InstrumentType.INDEX:
        raise ValueError("Massive Indices supports only canonical index instruments")
    _require_aware(fetched_at, "fetched_at")
    expected_symbol = str(
        provider_symbol or massive_index_provider_symbol(instrument.symbol)
    ).strip().upper()
    results = payload.get("results") if isinstance(payload, Mapping) else None
    rows = (
        tuple(item for item in results if isinstance(item, Mapping))
        if isinstance(results, Sequence) and not isinstance(results, (str, bytes))
        else ()
    )
    matched = next(
        (
            item
            for item in rows
            if str(item.get("ticker") or "").strip().upper() == expected_symbol
        ),
        None,
    )
    if matched is None:
        raise ValueError("Massive snapshot payload has no matching index result")
    if matched.get("error"):
        raise ValueError("Massive snapshot result is not usable")
    value = _decimal(matched.get("value"))
    if value is None or value <= 0:
        raise ValueError("Massive snapshot has no valid index value")
    event_at = _massive_unix_datetime(matched.get("last_updated"))
    timeframe = _massive_timeframe(matched.get("timeframe"))
    session = matched.get("session")
    session = session if isinstance(session, Mapping) else {}
    lineage = _lineage(
        provider="massive",
        source="massive.indices.snapshot",
        event_at=event_at,
        fetched_at=fetched_at,
        raw_contract_version="massive.indices.snapshot.v3",
    )
    quote = QuoteObservation(
        instrument=instrument,
        lineage=lineage,
        trade_date=event_at.astimezone(US_EASTERN).date(),
        currency="USD",
        state=ObservationState.AVAILABLE,
        trade_state=TradeObservationState.TRADE_OBSERVED,
        last_trade_price=value,
        open_price=_decimal(session.get("open")),
        high_price=_decimal(session.get("high")),
        low_price=_decimal(session.get("low")),
        previous_close=_decimal(session.get("previous_close")),
    )
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="massive",
        interval="quote",
        price_basis="raw",
        snapshot=CanonicalMarketSnapshot(
            instrument=instrument,
            session=MarketSessionContext(
                market=Market.US,
                session=us_session_for_timestamp(event_at),
                observed_at=event_at,
                trade_date=quote.trade_date,
            ),
            quote=quote,
        ),
        bars=(),
        limitations=_massive_timeframe_limitations(timeframe),
        provider_timeframe=timeframe,
    )


def canonical_massive_index_aggregates_payload(
    *,
    instrument: InstrumentKey,
    payload: Mapping[str, Any],
    fetched_at: datetime,
    interval: str,
    provider_symbol: str | None = None,
) -> CanonicalUSMarketData:
    """Convert Massive index aggregates into canonical volume-less OHLC bars."""

    if instrument.market is not Market.US:
        raise ValueError("Massive adapter requires a US instrument")
    if instrument.instrument_type is not InstrumentType.INDEX:
        raise ValueError("Massive Indices supports only canonical index instruments")
    _require_aware(fetched_at, "fetched_at")
    duration = _INTERVAL_DURATION.get(interval)
    if interval not in {"1m", "1d"} or duration is None:
        raise ValueError("Massive index aggregates support only 1m and 1d")
    expected_symbol = str(
        provider_symbol or massive_index_provider_symbol(instrument.symbol)
    ).strip().upper()
    payload_symbol = str(payload.get("ticker") or expected_symbol).strip().upper()
    if payload_symbol != expected_symbol:
        raise ValueError("Massive aggregate ticker does not match the provider symbol")
    results = payload.get("results")
    if not isinstance(results, Sequence) or isinstance(results, (str, bytes)):
        raise ValueError("Massive aggregate payload has no results")

    bars: list[BarObservation] = []
    skipped = 0
    for row in results:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        try:
            provider_event_at = _massive_unix_datetime(row.get("t"))
        except ValueError:
            skipped += 1
            continue
        ohlc = _positive_ohlc(
            row.get("o"),
            row.get("h"),
            row.get("l"),
            row.get("c"),
        )
        if ohlc is None:
            skipped += 1
            continue
        if interval == "1d":
            trade_date = provider_event_at.astimezone(US_EASTERN).date()
            start_at = datetime.combine(
                trade_date,
                time(9, 30),
                tzinfo=US_EASTERN,
            )
            end_at = datetime.combine(
                trade_date,
                us_session_close_time(trade_date),
                tzinfo=US_EASTERN,
            )
        else:
            start_at = provider_event_at.replace(second=0, microsecond=0)
            end_at = start_at + duration
        open_price, high_price, low_price, close_price = ohlc
        bars.append(
            BarObservation(
                instrument=instrument,
                lineage=_lineage(
                    provider="massive",
                    source=f"massive.indices.aggregates.{interval}",
                    event_at=provider_event_at,
                    fetched_at=fetched_at,
                    raw_contract_version="massive.indices.aggregates.v2",
                ),
                interval=interval,
                start_at=start_at,
                end_at=end_at,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=None,
                volume_status="not_applicable",
                price_basis="raw",
                finalization=(
                    BarFinalization.FINAL
                    if fetched_at.astimezone(US_EASTERN) >= end_at
                    else BarFinalization.PROVISIONAL
                ),
            )
        )
    bars.sort(key=lambda item: item.start_at)
    if any(
        current.start_at == following.start_at
        for current, following in zip(bars, bars[1:])
    ):
        raise ValueError("Massive aggregate payload contains duplicate timestamps")
    provider_timeframe = _massive_optional_timeframe(payload.get("status"))
    limitations: list[str] = ["MASSIVE_INDEX_VOLUME_NOT_APPLICABLE"]
    if provider_timeframe is not None:
        limitations.extend(_massive_timeframe_limitations(provider_timeframe))
    if skipped:
        limitations.append("MALFORMED_BARS_SKIPPED")
    canonical_bars = tuple(bars)
    return CanonicalUSMarketData(
        instrument=instrument,
        provider="massive",
        interval=interval,
        price_basis="raw",
        snapshot=_snapshot_from_bars(
            instrument=instrument,
            bars=canonical_bars,
            previous_close=None,
            currency="USD",
        ),
        bars=canonical_bars,
        skipped_bar_count=skipped,
        limitations=tuple(limitations),
        provider_timeframe=provider_timeframe,
    )


__all__ = [
    "CanonicalUSMarketData",
    "US_EASTERN",
    "canonical_alpaca_stock_bars_payload",
    "canonical_alphavantage_daily_payload",
    "canonical_massive_index_aggregates_payload",
    "canonical_massive_index_snapshot_payload",
    "canonical_twelve_data_intraday_payload",
    "canonical_twelve_data_quote_payload",
    "canonical_yahoo_chart_payload",
    "us_session_for_timestamp",
]
