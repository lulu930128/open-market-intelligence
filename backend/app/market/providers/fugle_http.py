"""Bounded Fugle intraday HTTP acquisition; no persistence or fallback policy.

One shared transport. Intraday and historical endpoints have separate rate windows.
HTTP does not consume or alter the existing WebSocket subscription allocation.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from math import ceil
from threading import Event, Lock, Thread
from time import monotonic, sleep

from app.config import settings
from app.http_client import new_session
from app.market.providers._http import get
from app.market.trading_calendar import TAIWAN_SESSION_CLOSE_TIME
from app.market.providers.fugle_realtime import (
    FugleStreamRecord, TAIPEI_TZ, _decimal, _event_time, _iso_time, _microsecond_time, _lots,
    _validate_stock_payload_identity, fugle_opening_trade_at, fugle_quote_acquisition, is_fugle_stock_symbol,
)
from app.market.tw_intraday_capabilities import (
    FUGLE_HISTORY_SOURCE, FUGLE_HISTORY_RESOURCE_ID, FUGLE_HISTORY_PARSER_VERSION,
    FUGLE_HTTP_INTRADAY_PARSER_VERSION, FUGLE_HTTP_INTRADAY_RESOURCE_ID,
    FUGLE_HTTP_INTRADAY_SOURCE,
)
from app.market.tw_realtime_capabilities import (
    FUGLE_PROVIDER, FUGLE_HTTP_QUOTE_PARSER_VERSION,
    FUGLE_HTTP_QUOTE_RESOURCE_ID, FUGLE_HTTP_QUOTE_SOURCE,
)
from app.market_data.contracts import BarObservation, InstrumentType, ProviderResourceHealth, QuoteObservation, SourceLineage
from app.market_data.gateway import BarAcquisitionResult, QuoteAcquisitionResult
from app.market_data.integration_contracts import (
    AcquisitionResourceAttempt, AcquisitionSummary, BarCapabilityRequest,
    DataRequirementV2, InstrumentTarget, RawFetchReceiptV1,
)
from app.market_data.provider_catalog import ProviderResourceRouteV2
from app.observability.provider_http import ProviderHttpError

BASE_URL = "https://api.fugle.tw/marketdata/v1.0/stock/intraday"
_lock = Lock()
_transport = Lock()
_session = None  # Accessed only while this provider owns _transport.


@dataclass
class _RateWindow:
    calls: deque[float] = field(default_factory=deque)
    limit: int = 60
    cooldown_until: float = 0.0


_windows: dict[str, _RateWindow] = defaultdict(_RateWindow)


@dataclass(frozen=True)
class FugleHttpPayload:
    raw_text: str | None = None
    status_code: int | None = None
    error: str | None = None
    external_calls: int = 0
    retry_after_seconds: int | None = None
    admission_reason: str | None = None


def http_admission_status(*, historical: bool = False) -> dict:
    with _lock:
        now = monotonic()
        window = _windows["historical" if historical else "intraday"]
        return {"in_flight": _transport.locked(), "limit": window.limit,
                "calls_last_minute": sum(at > now - 60 for at in window.calls),
                "cooldown_seconds": max(0, window.cooldown_until - now)}


def read_fugle_http(kind: str, symbol: str, timeout_seconds: int, *,
                    from_date: date | None = None, to_date: date | None = None) -> FugleHttpPayload:
    """One request, no retry; timed-out transport retains ownership until exit."""
    # Canonical Taiwan stock/ETF codes can carry an uppercase suffix (00981A,
    # 00679B). Keep this a bounded ASCII path segment; instrument eligibility
    # still belongs to StockMaster and the canonical acquisition route.
    supported_symbol = isinstance(symbol, str) and (
        is_fugle_stock_symbol(symbol)
        or (kind in {"quote", "candles", "historical_index_candles"} and symbol in {"IX0001", "IX0043"})
        or (kind == "snapshot_quotes" and symbol in {"TSE", "OTC"})
    )
    historical = kind in {"historical_index_candles", "historical_candles"}
    if (kind not in {"quote", "candles", "snapshot_quotes"} and not historical) or not supported_symbol:
        raise ValueError("unsupported Fugle HTTP target")
    if kind == "historical_index_candles" and symbol not in {"IX0001", "IX0043"}:
        raise ValueError("Fugle historical index candles require an index and a sub-year window")
    if historical and (from_date is None or to_date is None or to_date < from_date
            or (to_date.year - from_date.year, to_date.month, to_date.day) >= (1, from_date.month, from_date.day)):
        raise ValueError("Fugle historical candles require a sub-year window")
    key = str(settings.fugle_api_key or "").strip()
    if not key:
        return FugleHttpPayload(error="FUGLE_CREDENTIAL_MISSING")
    deadline = monotonic() + max(0.1, min(float(timeout_seconds), 5.0))
    # One admission wait for stock quotes, never a second HTTP attempt. Leave
    # both locks available to other requests and recheck the shared window.
    for admission in range(2):
        if not _transport.acquire(timeout=max(0, deadline - monotonic())):
            return FugleHttpPayload(error="FUGLE_PREVIOUS_TRANSPORT_IN_FLIGHT")
        with _lock:
            now = monotonic()
            window = _windows["historical" if historical else "intraday"]
            while window.calls and window.calls[0] <= now - 60:
                window.calls.popleft()
            # A reduced quota may require more than one call to age out.
            rolling = window.calls[-window.limit] + 60 if len(window.calls) >= window.limit else now
            next_at = max(rolling, window.cooldown_until)
            budget = deadline - now
            if next_at <= now and budget > 0:
                window.calls.append(now)
                break
            _transport.release()
            if next_at <= now:
                return FugleHttpPayload(error="FUGLE_PREVIOUS_TRANSPORT_IN_FLIGHT")
            if admission or kind != "quote" or not is_fugle_stock_symbol(symbol) or next_at + 0.5 > deadline:
                return FugleHttpPayload(error="FUGLE_RATE_LIMITED", retry_after_seconds=ceil(next_at - now),
                    admission_reason="FUGLE_PROVIDER_COOLDOWN" if window.cooldown_until >= rolling
                    else "FUGLE_LOCAL_ROLLING_WINDOW")
        sleep(max(0, next_at - monotonic()))
    done = Event()
    outcome: list[FugleHttpPayload] = []

    def run() -> None:
        global _session
        try:
            if _session is None:
                _session = new_session()
            url = (f"{BASE_URL.rsplit('/', 1)[0]}/snapshot/quotes/{symbol}"
                   if kind == "snapshot_quotes" else f"{BASE_URL}/{kind}/{symbol}")
            if historical:
                url = f"{BASE_URL.rsplit('/', 1)[0]}/historical/candles/{symbol}"
            response = get(url, provider=FUGLE_PROVIDER, request_callable=_session.request,
                resource="historical.candles" if historical else f"intraday.{kind}", target=symbol, timeout_seconds=budget,
                headers={"X-API-KEY": key, "Accept": "application/json"},
                params={"timeframe": "1", "sort": "asc"} if kind == "candles" else
                    {"type": "COMMONSTOCK"} if kind == "snapshot_quotes" else
                    {"timeframe": "1", "from": from_date.isoformat(), "to": to_date.isoformat(),
                     "fields": "volume" if kind == "historical_index_candles" else "open,high,low,close,volume",
                     "sort": "asc"} if historical else None,
                allow_redirects=False)
            code = response.status_code
            headers = getattr(response, "headers", {})
            limit = str(headers.get("X-RateLimit-Limit", ""))
            if limit.isascii() and limit.isdigit() and int(limit) > 0:
                with _lock:
                    window.limit = int(limit)
                    if headers.get("X-RateLimit-Remaining") == "0":
                        try:
                            delay = float(headers["Retry-After"])
                        except (KeyError, TypeError, ValueError):
                            delay = 0
                        if 0 < delay < float("inf"):
                            window.cooldown_until = max(window.cooldown_until, monotonic() + delay)
            error = None if code == 200 else {
                401: "FUGLE_AUTH_FAILED", 403: "FUGLE_PLAN_RESTRICTED",
                429: "FUGLE_RATE_LIMITED",
            }.get(code, "FUGLE_HTTP_FAILED")
            if historical and code == 404:
                error = "FUGLE_HISTORY_NO_DATA"
            retry = None
            if code == 429:
                try:
                    delay = float(headers.get("Retry-After", 60))
                    retry = ceil(delay) if 0 < delay < float("inf") else 60
                except (TypeError, ValueError):
                    retry = 60
            outcome.append(FugleHttpPayload(response.text if code == 200 else None,
                code, error, 1, retry))
        except ProviderHttpError as exc:
            code = exc.http_status_code
            error = {401: "FUGLE_AUTH_FAILED", 403: "FUGLE_PLAN_RESTRICTED",
                     429: "FUGLE_RATE_LIMITED"}.get(code, "FUGLE_TRANSPORT_FAILED")
            if historical and code == 404:
                # A dated 404 means no data in this window. The associated
                # retry clock is not evidence of provider-wide rate limiting.
                error = "FUGLE_HISTORY_NO_DATA"
            outcome.append(FugleHttpPayload(status_code=code, error=error,
                external_calls=1, retry_after_seconds=exc.retry_after_seconds))
        except Exception as exc:
            # Never serialize exception text/headers containing an API key.
            outcome.append(FugleHttpPayload(error=f"FUGLE_TRANSPORT_{type(exc).__name__.upper()}", external_calls=1))
        finally:
            if outcome and outcome[0].status_code == 429:
                with _lock:
                    window.cooldown_until = max(window.cooldown_until, monotonic() + (outcome[0].retry_after_seconds or 60))
            _transport.release()
            done.set()

    Thread(target=run, name="fugle-http", daemon=True).start()
    if not done.wait(max(0, deadline - monotonic())):
        return FugleHttpPayload(error="FUGLE_TIMEOUT", external_calls=1)
    return outcome[0]


def index_opening_observation(data: dict, *, scope: str, lineage: SourceLineage):
    """Decode the explicit opening price and its own clock from a quote receipt."""
    from app.market_data.contracts import MarketIndexOpeningObservation
    expected = {"TAIEX": ("IX0001", "TWSE", "TSE"), "TPEX": ("IX0043", "TPEx", "OTC")}[scope]
    if (data.get("symbol"), data.get("exchange"), data.get("market")) != expected or data.get("type") != "INDEX":
        raise ValueError("FUGLE_INDEX_OPENING_SCOPE_MISMATCH")
    day = date.fromisoformat(data["date"])
    value = _decimal(data.get("openPrice"))
    event = _microsecond_time(data.get("openTime"))
    last = _microsecond_time(data.get("closeTime"))
    if (value is None or not value.is_finite() or value <= 0 or event is None
            or last is None or event > last or lineage.fetched_at is None
            or last > lineage.fetched_at or event.astimezone(TAIPEI_TZ).date() != day
            or event.astimezone(TAIPEI_TZ).strftime("%H:%M") != "09:00"):
        raise ValueError("FUGLE_INDEX_OPENING_INVALID")
    return MarketIndexOpeningObservation(market="TW", index_id=scope,
        trade_date=day, value=value, lineage=lineage.model_copy(update={"event_at": event}))


def index_trade_value_observation(data: dict, *, scope: str, lineage: SourceLineage):
    """Decode original HTTP receipt; total.time never borrows the price clock."""
    from app.market_data.contracts import MarketTradeValueObservation
    expected = {"TAIEX": ("IX0001", "TWSE", "TSE"), "TPEX": ("IX0043", "TPEx", "OTC")}[scope]
    if (data.get("symbol"), data.get("exchange"), data.get("market")) != expected or data.get("type") != "INDEX":
        raise ValueError("FUGLE_INDEX_SCOPE_MISMATCH")
    day = date.fromisoformat(data["date"])
    total = data.get("total") or {}
    amount = _decimal(total.get("tradeValue"))
    event = _microsecond_time(total.get("time"))
    if amount is None or amount < 0 or amount != amount.to_integral_value() or event is None:
        raise ValueError("FUGLE_INDEX_TURNOVER_INVALID")
    # Keep the source clock verbatim. Eligibility checks both event and receipt
    # against requested_at; a sub-second server/client skew is not a new clock.
    if event.astimezone(TAIPEI_TZ).date() != day:
        raise ValueError("FUGLE_INDEX_TURNOVER_CLOCK_INVALID")
    return MarketTradeValueObservation(market="TW", venue="TWSE" if scope == "TAIEX" else "TPEX",
        trade_date=day, value=amount, currency="TWD", scope="venue_regular_market",
        semantics="vendor_cumulative_trade_value", official=False, is_estimate=False,
        is_session_close=data.get("isClose") is True and event.astimezone(TAIPEI_TZ).time() == TAIWAN_SESSION_CLOSE_TIME,
        lineage=lineage.model_copy(update={"event_at": event}))


def read_fugle_current_index(scope: str, timeout_seconds: int):
    from app.market.providers.tw_current_market import CurrentMarketProviderPayload
    symbol = {"TAIEX": "IX0001", "TPEX": "IX0043"}[scope]
    result = read_fugle_http("quote", symbol, timeout_seconds)
    normalized = None
    error = result.error
    if error is None:
        try:
            data = json.loads(result.raw_text)
            # Validate scope and amount here, and again in the typed adapter and
            # persisted decoder. RawResult retains the exact original payload.
            lineage = SourceLineage(provider=FUGLE_PROVIDER, source="fugle_http_index_quote",
                authority="vendor", raw_contract_version="fugle.http.index.quote.v1",
                fetched_at=datetime.now(timezone.utc), content_hash=sha256(result.raw_text.encode()).hexdigest())
            amount = index_trade_value_observation(data, scope=scope, lineage=lineage)
            price_at = _microsecond_time(data.get("closeTime")) or _microsecond_time(data.get("lastUpdated"))
            if price_at is None or price_at > lineage.fetched_at or price_at.astimezone(TAIPEI_TZ).date() != amount.trade_date:
                raise ValueError("FUGLE_INDEX_PRICE_CLOCK_INVALID")
            normalized = dict(trade_date=data["date"], as_of=price_at.isoformat(),
                close=data.get("closePrice"), previous_close=data.get("previousClose"),
                trade_value=int(amount.value), transaction_count=(data.get("total") or {}).get("transaction"))
        except (ValueError, TypeError, KeyError):
            error = "FUGLE_INDEX_SCHEMA_INVALID"
    return CurrentMarketProviderPayload(payload=normalized, status="failed" if error else "available",
        url=f"{BASE_URL}/quote/{symbol}", status_code=result.status_code, error=error,
        detail_code=error, external_calls=result.external_calls, retry_after_seconds=result.retry_after_seconds,
        raw_text=result.raw_text)


def historical_candle_days(data, first: date, last: date) -> set[date]:
    """Validate every received timestamp before slicing a shared receipt by day."""
    from app.market.trading_calendar import is_taiwan_trading_day

    if (last < first or (last.year - first.year, last.month, last.day) >= (1, first.month, first.day)
            or (data.get("date") is not None and (first != last or data["date"] != first.isoformat()))
            or str(data.get("timeframe")) != "1" or data.get("adjusted") or not isinstance(data.get("data"), list)):
        raise ValueError("FUGLE_HISTORY_SCOPE_MISMATCH")
    days = set()
    for row in data["data"]:
        stamp = _iso_time(row.get("date")) if isinstance(row, dict) else None
        if stamp is None:
            raise ValueError("FUGLE_HISTORY_SCOPE_MISMATCH")
        days.add(stamp.astimezone(TAIPEI_TZ).date())
    if any(day < first or day > last or not is_taiwan_trading_day(day) for day in days):
        raise ValueError("FUGLE_HISTORY_SCOPE_MISMATCH")
    return days


def _identity(data: dict, requirement: DataRequirementV2, received: datetime, *, historical=False) -> date:
    if not isinstance(data, dict):
        raise ValueError("FUGLE_SCHEMA_OBJECT_REQUIRED")
    instrument = requirement.target.instrument
    if data.get("symbol") != instrument.symbol or data.get("type") not in {"EQUITY", "ETF"}:
        raise ValueError("FUGLE_INSTRUMENT_SCOPE_MISMATCH")
    _validate_stock_payload_identity(data, instrument)
    request = requirement.request
    if isinstance(request, BarCapabilityRequest) and request.acquisition_window == "dated":
        day = request.start_at.astimezone(TAIPEI_TZ).date()
        last = request.end_at.astimezone(TAIPEI_TZ).date()
        if not request.completed_only or (not historical and last != day) or request.end_at > received:
            raise ValueError("FUGLE_SESSION_SCOPE_MISMATCH")
        if historical:
            historical_candle_days(data, day, last)
        elif data.get("date") != day.isoformat():
            raise ValueError("FUGLE_CURRENT_DATE_MISMATCH")
        return day
    trade_date = date.fromisoformat(data["date"])
    if not isinstance(request, BarCapabilityRequest) and requirement.freshness.basis.value == "completed_session_date":
        from app.market.trading_calendar import taiwan_presentation_session
        from app.market.providers.fugle_realtime import confirmed_board_lot_total
        if (trade_date != taiwan_presentation_session(requirement.requested_at)["trade_date"]
                or trade_date != taiwan_presentation_session(received)["trade_date"]
                or not confirmed_board_lot_total(data, instrument=instrument,
                    trade_date=trade_date, received_at=received)):
            raise ValueError("FUGLE_SESSION_TOTAL_UNCONFIRMED")
        return trade_date
    if trade_date != requirement.requested_at.astimezone(TAIPEI_TZ).date() or trade_date != received.astimezone(TAIPEI_TZ).date():
        raise ValueError("FUGLE_CURRENT_DATE_MISMATCH")
    return trade_date


class FugleHttpAdapter:
    def __init__(self, *, clock=None, reader=read_fugle_http):
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.reader = reader

    def acquire_route(self, requirement: DataRequirementV2, route: ProviderResourceRouteV2):
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("Fugle HTTP requires an instrument")
        historical = route.resource_id == FUGLE_HISTORY_RESOURCE_ID
        is_bar = historical or route.resource_id == FUGLE_HTTP_INTRADAY_RESOURCE_ID
        if route.provider_key != FUGLE_PROVIDER or route.resource_id not in {
            FUGLE_HTTP_INTRADAY_RESOURCE_ID, FUGLE_HTTP_QUOTE_RESOURCE_ID, FUGLE_HISTORY_RESOURCE_ID,
        }:
            raise ValueError("unsupported Fugle HTTP route")
        if not route.fetch_allowed or route.subscription_allowed or route.max_external_calls != 1:
            raise ValueError("Fugle HTTP requires one FETCH route")
        kind = "candles" if is_bar else "quote"
        source = FUGLE_HTTP_INTRADAY_SOURCE if is_bar else FUGLE_HTTP_QUOTE_SOURCE
        parser = FUGLE_HTTP_INTRADAY_PARSER_VERSION if is_bar else FUGLE_HTTP_QUOTE_PARSER_VERSION
        symbol = requirement.target.instrument.symbol
        url = f"{BASE_URL}/{kind}/{symbol}"
        if historical:
            request = requirement.request
            if (not isinstance(request, BarCapabilityRequest) or request.acquisition_window != "dated"
                    or not request.completed_only or request.end_at > requirement.requested_at):
                raise ValueError("FUGLE_COMPLETED_SESSION_REQUIRED")
            day = request.start_at.astimezone(TAIPEI_TZ).date()
            last = request.end_at.astimezone(TAIPEI_TZ).date()
            if (last - day).days + 1 > route.max_range_days:
                raise ValueError("FUGLE_HISTORY_SCOPE_MISMATCH")
            source, parser = FUGLE_HISTORY_SOURCE, FUGLE_HISTORY_PARSER_VERSION
            url = f"{BASE_URL.rsplit('/', 1)[0]}/historical/candles/{symbol}?timeframe=1&from={day}&to={last}&fields=open,high,low,close,volume&sort=asc"
            payload = self.reader("historical_candles", symbol, route.timeout_seconds, from_date=day, to_date=last)
        else:
            payload = self.reader(kind, symbol, route.timeout_seconds)
        received = self.clock()
        if received.utcoffset() is None:
            raise ValueError("Fugle receipt clock must be aware")
        raw = payload.raw_text or ""
        digest = sha256(raw.encode()).hexdigest()
        observations = ()
        error = payload.error
        limits = ["ROUND_LOT_ONLY", "VENDOR_NOT_OFFICIAL", "CUMULATIVE_AVERAGE_NOT_MINUTE_TURNOVER"]
        if error is None:
            try:
                data = json.loads(raw)
                trade_date = _identity(data, requirement, received, historical=historical)
                if is_bar:
                    observations, rejected = self._bars(data, requirement, received, digest, trade_date, source, parser)
                    if rejected:
                        limits.append(f"FUGLE_REJECTED_BAR_COUNT:{rejected}")
                else:
                    at = _event_time("aggregates", data)
                    if at is None or at.date() != trade_date:
                        raise ValueError("FUGLE_QUOTE_EVENT_INVALID")
                    if at > received:
                        opened = fugle_opening_trade_at(data, trade_date=trade_date, received_at=received)
                        if opened is None:
                            raise ValueError("FUGLE_QUOTE_EVENT_INVALID")
                        limits.append("FUGLE_LAST_TRADE_CLOCK_AFTER_RECEIPT")
                        observations = (QuoteObservation(instrument=requirement.target.instrument,
                            trade_date=trade_date, currency="TWD", state="partial", trade_state="unknown",
                            open_price=_decimal(data["openPrice"], positive=True), first_trade_at=opened,
                            lineage=SourceLineage(provider=FUGLE_PROVIDER, source=source, authority="vendor",
                                event_at=opened, received_at=received, fetched_at=received,
                                raw_contract_version=parser, content_hash=digest)),)
                    else:
                        record = FugleStreamRecord("aggregates", data["symbol"], data, raw, digest, at, received, 0)
                        mapped = fugle_quote_acquisition(record, requirement).observations[0]
                        observations = (mapped.model_copy(update={"lineage": mapped.lineage.model_copy(update={
                            "source": source, "raw_contract_version": parser})}),)
            except (ValueError, TypeError, KeyError) as exc:
                error = str(exc) if str(exc).startswith("FUGLE_") else "FUGLE_SCHEMA_INVALID"
        status = ("failed" if error else "partial" if not observations or
                  "FUGLE_LAST_TRADE_CLOCK_AFTER_RECEIPT" in limits else "completed")
        if error:
            limits.append(error)
        elif not observations:
            limits.append("PROVIDER_RETURNED_NO_BARS" if is_bar else "PROVIDER_RETURNED_NO_QUOTE")
        receipt = RawFetchReceiptV1(provider=FUGLE_PROVIDER, source=source,
            resource_id=route.resource_id, fetched_at=received, method="GET",
            url=url,
            status_code=payload.status_code, content_type="application/json",
            content_hash=digest, raw_text=payload.raw_text, parser_version=parser, error_message=error)
        health = ProviderResourceHealth(provider=FUGLE_PROVIDER, market="TW",
            capability=requirement.request.capability_id, resource_id=route.resource_id,
            enablement="enabled", connection="connected" if payload.status_code else "disconnected",
            entitlement="auth_failed" if error in {"FUGLE_AUTH_FAILED", "FUGLE_CREDENTIAL_MISSING"}
                else "plan_restricted" if error == "FUGLE_PLAN_RESTRICTED" else "unknown" if error else "entitled",
            operational="rate_limited" if error == "FUGLE_RATE_LIMITED" else "failed" if error else "healthy",
            freshness="unknown" if observations else "missing", checked_at=received,
            detail_code=error or "FUGLE_HTTP_OBSERVATIONS_AVAILABLE",
            retry_after_seconds=payload.retry_after_seconds)
        if payload.retry_after_seconds is not None:
            limits.append(f"PROVIDER_RETRY_AFTER_SECONDS:{payload.retry_after_seconds}")
        if payload.admission_reason:
            limits.append(payload.admission_reason)
        if payload.status_code == 429:
            limits.append("FUGLE_UPSTREAM_HTTP_429")
        return (BarAcquisitionResult if is_bar else QuoteAcquisitionResult)(
            summary=AcquisitionSummary(attempted=True, status=status,
                providers_attempted=(FUGLE_PROVIDER,),
                resource_attempts=(AcquisitionResourceAttempt(provider=FUGLE_PROVIDER, resource_id=route.resource_id),),
                external_calls=payload.external_calls, limitations=tuple(limits)),
            observations=observations, receipts=(receipt,), provider_health=(health,))

    @staticmethod
    def _bars(data, requirement, received, digest, trade_date, source=FUGLE_HTTP_INTRADAY_SOURCE,
              parser=FUGLE_HTTP_INTRADAY_PARSER_VERSION):
        request = requirement.request
        if not isinstance(request, BarCapabilityRequest) or request.interval != "1m" or str(data.get("timeframe", "1")) != "1":
            raise ValueError("FUGLE_BASE_1M_REQUIRED")
        if not isinstance(data.get("data"), list):
            raise ValueError("FUGLE_CANDLES_DATA_MISSING")
        from app.market.tw_instrument_trading_policy import is_taiwan_continuous_time_bar_start
        from app.market.trading_calendar import TAIWAN_SESSION_CLOSE_TIME
        by_time = {}
        conflicts = set()
        rejected = 0
        for row in data["data"]:
            try:
                start = _iso_time(row.get("date"))
                if start is None or start > received or (source != FUGLE_HISTORY_SOURCE
                        and start.astimezone(TAIPEI_TZ).date() != trade_date):
                    raise ValueError("invalid event")
                if start.astimezone(TAIPEI_TZ).time() == TAIWAN_SESSION_CLOSE_TIME:
                    # A separate closing match can prove the regular-lot total.
                    # It is never a continuous minute or a malformed candle.
                    continue
                if start.second or start.microsecond or not is_taiwan_continuous_time_bar_start(start):
                    raise ValueError("not regular minute")
                if not request.start_at <= start <= request.end_at:
                    continue
                prices = [_decimal(row.get(k), positive=True) for k in ("open", "high", "low", "close")]
                if any(p is None for p in prices):
                    raise ValueError("OHLC missing")
                end = start + timedelta(minutes=1)
                volume = _lots(row.get("volume"))
                if requirement.target.instrument.instrument_type in {InstrumentType.STOCK, InstrumentType.ETF} and (
                        volume is None or volume.value <= 0):
                    raise ValueError("regular equity candle has no positive trade volume")
                bar = BarObservation(instrument=requirement.target.instrument,
                    lineage=SourceLineage(provider=FUGLE_PROVIDER, source=source,
                        authority="vendor", raw_contract_version=parser,
                        event_at=start, received_at=received, fetched_at=received, content_hash=digest),
                    interval="1m", start_at=start, end_at=end, open_price=prices[0], high_price=prices[1],
                    low_price=prices[2], close_price=prices[3], volume=volume,
                    volume_status="observed" if volume is not None else "missing", price_basis="raw",
                    finalization="final" if end <= received else "provisional")
                if start in by_time and by_time[start] != bar:
                    conflicts.add(start)
                by_time[start] = bar
            except (ValueError, TypeError, AttributeError):
                rejected += 1
        # Conflicting duplicates have no ordering/revision evidence: reject the bucket.
        if source == FUGLE_HISTORY_SOURCE and len(by_time) > request.max_bars:
            raise ValueError("FUGLE_HISTORY_ROW_BOUND_EXCEEDED")
        return tuple(by_time[t] for t in sorted(by_time) if t not in conflicts)[-request.max_bars:], rejected + len(conflicts)
