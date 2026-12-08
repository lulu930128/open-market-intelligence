"""Market-owned execution of shared plans for official Taiwan daily bars."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Annotated, Any, Protocol

from pydantic import StringConstraints

from app.market.providers import tpex, twse
from app.market.providers.tw_etf import EtfTurnoverReferences, daily_turnover_currency
from app.observability.provider_http import ProviderHttpError, retry_after_seconds
from app.market.providers.tw_official_daily import (
    TPEX_DAILY_CLOSE_RESOURCE_ID,
    TPEX_DATED_DAILY_RESOURCE_ID,
    TPEX_DAILY_RESOURCE_ID,
    TPEX_HIGHLIGHT_RESOURCE_ID,
    TWSE_DAILY_RESOURCE_ID,
    TWSE_RWD_DAILY_RESOURCE_ID,
    endpoint_for_resource,
    official_daily_record_to_bar,
    parse_tpex_official_daily_payload,
    parse_tpex_dated_daily_payload,
    parse_twse_rwd_official_daily_payload,
    parse_twse_official_daily_payload,
    parser_version_for_resource,
    source_name_for_resource,
    satisfies_daily_volume_request,
)
from app.market_data.contracts import (
    BarFinalization,
    BarObservation,
    ConnectionStatus,
    EnablementStatus,
    EntitlementStatus,
    EvidenceFreshness,
    InstrumentKey,
    OperationalStatus,
    ProviderResourceHealth,
)
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import (
    AcquisitionResourceAttempt,
    AcquisitionStatus,
    AcquisitionSummary,
    DataRequirementV2,
    InstrumentTarget,
    RawFetchReceiptV1,
)
from app.market_data.provider_catalog import (
    DataAcquisitionPlanV2,
    ProviderResourceRouteV2,
)
from app.market.taiwan_rules import taiwan_published_breadth_observation_at
from app.parsers.twse_published_breadth import PublishedBreadthNoData, parse_tpex_published_breadth, parse_twse_published_breadth


class HttpResponseLike(Protocol):
    status_code: int
    text: str
    headers: Mapping[str, str]
    url: Any


class OfficialDailyReceipt(RawFetchReceiptV1):
    # Hash and persistence refer to the same original response text, including its newline.
    raw_text: Annotated[str, StringConstraints(strip_whitespace=False, max_length=20_000_000)] | None = None


class StoredDailyReceipt(OfficialDailyReceipt):
    raw_result_id: int


RouteFetcher = Callable[[ProviderResourceRouteV2], HttpResponseLike]


@dataclass(frozen=True, slots=True)
class _RouteOutcome:
    receipt: RawFetchReceiptV1 | None
    bars: tuple[BarObservation, ...]
    health: ProviderResourceHealth
    limitations: tuple[str, ...]
    success: bool
    external_calls: int = 1


def _unique(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


def _default_fetch(
    route: ProviderResourceRouteV2,
    *,
    trade_date: date | None,
) -> HttpResponseLike:
    if route.resource_id == TWSE_DAILY_RESOURCE_ID:
        return twse.get_response(
            twse.DAILY_QUOTES_URL,
            timeout_seconds=route.timeout_seconds,
            allow_redirects=False,
        )
    if route.resource_id == TWSE_RWD_DAILY_RESOURCE_ID:
        if trade_date is None:
            raise ValueError("TWSE RWD official daily acquisition requires trade_date")
        return twse.get_response(
            twse.RWD_MI_INDEX_URL,
            timeout_seconds=route.timeout_seconds,
            allow_redirects=False,
            params={
                "date": trade_date.strftime("%Y%m%d"),
                "type": "ALLBUT0999",
                "response": "json",
            },
        )
    if route.resource_id == TPEX_DAILY_RESOURCE_ID:
        return tpex.get_response(
            tpex.DAILY_QUOTES_URL,
            timeout_seconds=route.timeout_seconds,
            allow_redirects=False,
        )
    if route.resource_id == TPEX_DAILY_CLOSE_RESOURCE_ID:
        return tpex.get_response(
            tpex.DAILY_CLOSE_QUOTES_URL,
            timeout_seconds=route.timeout_seconds,
            allow_redirects=False,
        )
    if route.resource_id in {TPEX_HIGHLIGHT_RESOURCE_ID, TPEX_DATED_DAILY_RESOURCE_ID}:
        if trade_date is None:
            raise ValueError("TPEx dated resource requires trade_date")
        return tpex.get_response(
            endpoint_for_resource(route.resource_id),
            timeout_seconds=route.timeout_seconds,
            allow_redirects=False,
            params={"date": trade_date.strftime("%Y/%m/%d"), "response": "json"},
        )
    raise ValueError(f"unsupported Taiwan official daily resource: {route.resource_id}")


def _header(response: HttpResponseLike, name: str) -> str | None:
    for key, value in response.headers.items():
        if str(key).lower() == name.lower():
            return str(value)
    return None


def _health(
    route: ProviderResourceRouteV2,
    *,
    checked_at: datetime,
    connection: ConnectionStatus,
    operational: OperationalStatus,
    freshness: EvidenceFreshness,
    detail_code: str,
    retry_after: int | None = None,
) -> ProviderResourceHealth:
    return ProviderResourceHealth(
        provider=route.provider_key,
        market=route.market,
        capability=route.capability_id,
        enablement=EnablementStatus.ENABLED,
        connection=connection,
        entitlement=EntitlementStatus.ENTITLED,
        operational=operational,
        freshness=freshness,
        checked_at=checked_at,
        detail_code=detail_code,
        retry_after_seconds=retry_after,
    )


class TaiwanOfficialDailyAcquisitionExecutor:
    """Execute only routes selected by the shared planner; never persist or resolve."""

    def __init__(
        self,
        *,
        fetchers: Mapping[str, RouteFetcher] | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        stored_receipt: Callable[[ProviderResourceRouteV2, date], StoredDailyReceipt | None] | None = None,
        trading_units: Mapping[str, tuple[str, int]] | EtfTurnoverReferences | None = None,
    ) -> None:
        self._stored_receipt = stored_receipt
        self._trading_units = trading_units or {}
        self._fetchers = dict(fetchers or {})
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic

    def _fetch(
        self,
        route: ProviderResourceRouteV2,
        *,
        trade_date: date | None,
    ) -> HttpResponseLike:
        fetcher = self._fetchers.get(route.resource_id)
        if fetcher is not None:
            return fetcher(route)
        return _default_fetch(route, trade_date=trade_date)

    def _run_route(
        self,
        route: ProviderResourceRouteV2,
        *,
        instruments: Mapping[str, InstrumentKey],
        trade_date: date | None,
        published_only: bool = False,
    ) -> _RouteOutcome:
        checked_at = self._clock()
        if (route.resource_id == TPEX_HIGHLIGHT_RESOURCE_ID or published_only) and (
            trade_date is None or checked_at < taiwan_published_breadth_observation_at(trade_date)
        ):
            return _RouteOutcome(receipt=None, bars=(),
                health=_health(route, checked_at=checked_at, connection=ConnectionStatus.UNKNOWN,
                    operational=OperationalStatus.DEGRADED, freshness=EvidenceFreshness.MISSING,
                    detail_code="OFFICIAL_AGGREGATE_NOT_RELEASED"),
                limitations=("OFFICIAL_AGGREGATE_NOT_RELEASED",), success=False, external_calls=0)
        if self._stored_receipt and trade_date and instruments and not published_only:
            stored = self._stored_receipt(route, trade_date)
            if stored is not None:
                parsed = self._parse_receipt(route, stored, instruments, trade_date, False)
                if (parsed.bars or "DATED_REPORT_NO_QUALIFIED_TARGET" in parsed.limitations
                        or "PAYLOAD_PARSE_FAILED" in parsed.limitations):
                    return replace(parsed, external_calls=0)
        try:
            response = self._fetch(route, trade_date=trade_date)
        except PermissionError:
            raise
        except Exception as exc:
            if isinstance(exc, ProviderHttpError) and exc.response is not None:
                # The HTTP owner already received this response (including
                # non-2xx). Preserve it in the normal dated receipt path.
                response = exc.response
            else:
                reasons = ["PROVIDER_REQUEST_FAILED", f"PROVIDER_ERROR_{type(exc).__name__.upper()}"]
                if isinstance(exc, ProviderHttpError):
                    failure = exc.failure
                    if failure.exception_type:
                        reasons.append(f"PROVIDER_TRANSPORT_{failure.exception_type.upper()}")
                    if failure.timeout_stage:
                        reasons.append(f"PROVIDER_TIMEOUT_{failure.timeout_stage.upper()}")
                return _RouteOutcome(
                    receipt=None, bars=(), success=False, limitations=tuple(reasons),
                    health=_health(route, checked_at=checked_at, connection=ConnectionStatus.DISCONNECTED,
                        operational=OperationalStatus.FAILED, freshness=EvidenceFreshness.MISSING,
                        detail_code="PROVIDER_REQUEST_FAILED"))

        raw_text = str(response.text or "")
        content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        fetched_at = self._clock()
        status_code = int(response.status_code)
        receipt = OfficialDailyReceipt(
            provider=route.provider_key,
            source=source_name_for_resource(route.resource_id),
            resource_id=route.resource_id,
            fetched_at=fetched_at,
            method="GET",
            url=str(response.url or endpoint_for_resource(route.resource_id)),
            status_code=status_code,
            content_type=_header(response, "content-type"),
            content_hash=content_hash,
            raw_text=raw_text,
            parser_version=parser_version_for_resource(route.resource_id),
            error_message=(
                None if 200 <= status_code < 300 else f"HTTP {status_code}"
            ),
        )
        if not 200 <= status_code < 300:
            return _RouteOutcome(
                receipt=receipt,
                bars=(),
                health=_health(
                    route,
                    checked_at=fetched_at,
                    connection=ConnectionStatus.CONNECTED,
                    operational=(
                        OperationalStatus.RATE_LIMITED
                        if status_code == 429
                        else OperationalStatus.FAILED
                    ),
                    freshness=EvidenceFreshness.MISSING,
                    detail_code=f"HTTP_{status_code}",
                    retry_after=retry_after_seconds(_header(response, "Retry-After")),
                ),
                limitations=(f"HTTP_{status_code}",),
                success=False,
            )

        return self._parse_receipt(route, receipt, instruments, trade_date, published_only)

    def _parse_receipt(self, route, receipt, instruments, trade_date, published_only):
        raw_text = receipt.raw_text
        fetched_at = receipt.fetched_at
        try:
            if route.resource_id == TPEX_HIGHLIGHT_RESOURCE_ID or published_only:
                parser = (parse_tpex_published_breadth if route.resource_id == TPEX_HIGHLIGHT_RESOURCE_ID
                          else parse_twse_published_breadth)
                parser(raw_text, trade_date=trade_date)
                return _RouteOutcome(receipt=receipt, bars=(),
                    health=_health(route, checked_at=fetched_at, connection=ConnectionStatus.CONNECTED,
                        operational=OperationalStatus.HEALTHY, freshness=EvidenceFreshness.FRESH,
                        detail_code="OFFICIAL_AGGREGATE_OBSERVED"), limitations=(), success=True)
            target_symbols = frozenset(instruments)
            if route.resource_id == TWSE_DAILY_RESOURCE_ID:
                parsed = parse_twse_official_daily_payload(
                    raw_text,
                    target_symbols=target_symbols,
                )
            elif route.resource_id == TWSE_RWD_DAILY_RESOURCE_ID:
                parsed = parse_twse_rwd_official_daily_payload(
                    raw_text,
                    target_symbols=target_symbols,
                )
            elif route.resource_id == TPEX_DATED_DAILY_RESOURCE_ID:
                parsed = parse_tpex_dated_daily_payload(raw_text, target_symbols=target_symbols, expected_date=trade_date)
            elif route.resource_id in {TPEX_DAILY_RESOURCE_ID, TPEX_DAILY_CLOSE_RESOURCE_ID}:
                parsed = parse_tpex_official_daily_payload(
                    raw_text,
                    target_symbols=target_symbols,
                )
            else:
                raise ValueError(
                    f"unsupported Taiwan official daily resource: {route.resource_id}"
                )
            date_records = tuple(
                record
                for record in parsed.records
                if trade_date is None or record.trade_date == trade_date
            )
            unpriced_currency = {r.symbol for r in date_records if r.trade_value is not None
                and not daily_turnover_currency(instruments[r.symbol].instrument_type, r.symbol,
                                                self._trading_units, instrument_name=r.instrument_name)}
            bars = tuple(
                official_daily_record_to_bar(
                    record,
                    instrument=instruments[record.symbol],
                    provider=route.provider_key,
                    source=receipt.source,
                    parser_version=receipt.parser_version,
                    fetched_at=receipt.fetched_at,
                    content_hash=receipt.content_hash,
                    trading_units=self._trading_units,
                )
                for record in date_records
            )
            unqualified = tuple(bar for bar in bars if bar.finalization is BarFinalization.PROVISIONAL)
            bars = tuple(bar for bar in bars if bar.finalization is not BarFinalization.PROVISIONAL)
            limitations = _unique(
                (
                    *tuple(issue.reason_code for issue in parsed.issues),
                    *(("ETF_TRADING_CURRENCY_UNCONFIRMED",) if unpriced_currency else ()),
                    *(("DATED_REPORT_NO_QUALIFIED_TARGET",) if route.resource_id == TPEX_DATED_DAILY_RESOURCE_ID
                      and trade_date and parsed.input_row_count and not date_records
                      and parsed.issues and all(issue.reason_code in {"TARGET_SYMBOL_NOT_FOUND", "REQUIRED_OHLC_MISSING"}
                              for issue in parsed.issues) else ()),
                    *(limitation for bar in bars for limitation in bar.limitations),
                    *(limitation for bar in unqualified for limitation in bar.limitations),
                    *(("DAILY_REGULAR_SCOPE_UNVERIFIED",) if any("OFFICIAL_FINAL_PENDING" not in bar.limitations
                                                               for bar in unqualified) else ()),
                    *(("OFFICIAL_PAYLOAD_PREDATES_EXPECTED_DATE",)
                      if trade_date is not None and parsed.records
                      and all(record.trade_date < trade_date for record in parsed.records) else ()),
                    *(
                        ("EXPECTED_TRADE_DATE_NOT_OBSERVED",)
                        if trade_date is not None and not date_records
                        else ()
                    ),
                )
            )
        except PublishedBreadthNoData as exc:
            code = str(exc)
            return _RouteOutcome(receipt=receipt, bars=(), success=False, limitations=(code,),
                health=_health(route, checked_at=fetched_at, connection=ConnectionStatus.CONNECTED,
                    operational=OperationalStatus.DEGRADED, freshness=EvidenceFreshness.MISSING, detail_code=code))
        except Exception as exc:
            return _RouteOutcome(
                receipt=receipt.model_copy(update={"error_message": str(exc)[:2048]}),
                bars=(),
                health=_health(
                    route,
                    checked_at=fetched_at,
                    connection=ConnectionStatus.CONNECTED,
                    operational=OperationalStatus.FAILED,
                    freshness=EvidenceFreshness.MISSING,
                    detail_code="PAYLOAD_PARSE_FAILED",
                ),
                limitations=(
                    "PAYLOAD_PARSE_FAILED",
                    f"PARSER_ERROR_{type(exc).__name__.upper()}",
                ),
                success=False,
            )

        success = bool(bars)
        return _RouteOutcome(
            receipt=receipt,
            bars=bars,
            health=_health(
                route,
                checked_at=fetched_at,
                connection=ConnectionStatus.CONNECTED,
                operational=(
                    OperationalStatus.HEALTHY
                    if success
                    else OperationalStatus.DEGRADED
                ),
                freshness=(
                    EvidenceFreshness.FRESH if success else EvidenceFreshness.MISSING
                ),
                detail_code=(
                    "OFFICIAL_DAILY_OBSERVED"
                    if success
                    else "TARGET_SYMBOL_NOT_OBSERVED"
                ),
            ),
            limitations=limitations,
            success=success,
        )

    def acquire_routes(
        self,
        instrument: InstrumentKey,
        routes: Sequence[ProviderResourceRouteV2],
        *,
        trade_date: date | None = None,
    ) -> BarAcquisitionResult:
        return self.acquire_dataset_routes(
            {instrument.symbol: instrument},
            routes,
            trade_date=trade_date,
            **({"timeout_seconds": routes[0].timeout_seconds}
               if len(routes) == 1 and routes[0].resource_id == TPEX_DATED_DAILY_RESOURCE_ID else {}),
        )

    def acquire_dataset_routes(
        self,
        instruments: Mapping[str, InstrumentKey],
        routes: Sequence[ProviderResourceRouteV2],
        *,
        trade_date: date | None,
        companion_routes: Sequence[ProviderResourceRouteV2] = (),
        timeout_seconds: float = 30,
        max_external_calls: int = 2,
        published_only: bool = False,
    ) -> BarAcquisitionResult:
        if not instruments and not published_only:
            raise ValueError("official daily dataset acquisition requires instruments")
        started_at = self._monotonic()
        # Admission deadline, not cancellation of an in-flight OS/socket request.
        # Parsing time also consumes the same budget; no detached worker/retry.
        dated_only = len(routes) == 1 and routes[0].resource_id == TPEX_DATED_DAILY_RESOURCE_ID and not companion_routes
        ceiling = routes[0].timeout_seconds if dated_only else 30
        deadline = started_at + min(max(timeout_seconds, 0), ceiling)
        attempts: list[AcquisitionResourceAttempt] = []
        receipts: list[RawFetchReceiptV1] = []
        bars: list[BarObservation] = []
        health: list[ProviderResourceHealth] = []
        limitations: list[str] = []
        had_failure = False
        external_calls = 0
        published_success = False
        remaining_instruments = dict(instruments)
        # Planner-selected daily and companion routes share this acquisition's
        # time/call budget and the same persistence batch.
        if len(companion_routes) > 1 or any(
            route.resource_id != TPEX_HIGHLIGHT_RESOURCE_ID
            or route.provider_key != tpex.PROVIDER or route.capability_id != "market.breadth"
            or route.max_external_calls != 1
            or any(instrument.venue != "TPEX" for instrument in instruments.values())
            for route in companion_routes
        ):
            raise ValueError("unsupported official daily companion route")
        if published_only and any(route.resource_id != TWSE_RWD_DAILY_RESOURCE_ID for route in routes):
            raise ValueError("unsupported published-only daily route")

        def admitted_route(route):
            remaining = int(deadline - self._monotonic())
            reason = ("ACQUISITION_DEADLINE_EXHAUSTED" if remaining < 1 else
                      "ACQUISITION_CALL_BUDGET_EXHAUSTED" if external_calls >= max_external_calls else None)
            if reason:
                limitations.append(reason)
                health.append(_health(route, checked_at=self._clock(),
                    connection=ConnectionStatus.UNKNOWN, operational=OperationalStatus.DEGRADED,
                    freshness=EvidenceFreshness.MISSING, detail_code=reason))
                return None
            return route.model_copy(update={"timeout_seconds": min(route.timeout_seconds, remaining)})

        for route in routes:
            route = admitted_route(route)
            if route is None:
                had_failure = True
                break
            attempts.append(
                AcquisitionResourceAttempt(
                    provider=route.provider_key,
                    resource_id=route.resource_id,
                )
            )
            outcome = self._run_route(
                route,
                instruments=remaining_instruments,
                trade_date=trade_date,
                published_only=published_only,
            )
            external_calls += outcome.external_calls
            if outcome.receipt is not None:
                receipts.append(outcome.receipt)
            bars.extend(outcome.bars)
            for bar in outcome.bars:
                if satisfies_daily_volume_request(bar):
                    remaining_instruments.pop(bar.instrument.symbol, None)
            health.append(outcome.health)
            limitations.extend(route.limitations)
            limitations.extend(outcome.limitations)
            if outcome.limitations:
                had_failure = True
            if outcome.success and (published_only or not remaining_instruments):
                published_success = published_only
                break
            had_failure = had_failure or not outcome.success

        for route in companion_routes:
            if trade_date is None or self._clock() < taiwan_published_breadth_observation_at(trade_date):
                outcome = self._run_route(route, instruments=instruments, trade_date=trade_date)
                health.append(outcome.health)
                limitations.extend(outcome.limitations)
                had_failure = True
                continue
            route = admitted_route(route)
            if route is None:
                had_failure = True
                break
            attempts.append(AcquisitionResourceAttempt(provider=route.provider_key, resource_id=route.resource_id))
            outcome = self._run_route(route, instruments=instruments, trade_date=trade_date)
            external_calls += outcome.external_calls
            if outcome.receipt is not None:
                receipts.append(outcome.receipt)
            health.append(outcome.health)
            limitations.extend(route.limitations)
            limitations.extend(outcome.limitations)
            had_failure = had_failure or not outcome.success
            published_success = published_success or outcome.success

        if remaining_instruments and not published_only:
            limitations.append("ELIGIBLE_DAILY_TARGETS_MISSING")
            had_failure = True
        if bars or published_success:
            status = AcquisitionStatus.PARTIAL if had_failure else AcquisitionStatus.COMPLETED
        elif attempts:
            status = AcquisitionStatus.FAILED if had_failure else AcquisitionStatus.UNAVAILABLE
        else:
            status = AcquisitionStatus.UNAVAILABLE
        providers = tuple(dict.fromkeys(item.provider for item in attempts))
        return BarAcquisitionResult(
            summary=AcquisitionSummary(
                attempted=bool(attempts),
                status=(status if attempts else AcquisitionStatus.NOT_ATTEMPTED),
                providers_attempted=providers,
                resource_attempts=tuple(attempts),
                external_calls=external_calls,
                subscriptions_created=0,
                elapsed_ms=max(
                    0,
                    int((self._monotonic() - started_at) * 1000),
                ),
                limitations=_unique(limitations),
            ),
            observations=tuple(bars),
            receipts=tuple(receipts),
            provider_health=tuple(health),
        )

    def acquire_bar_observations(
        self,
        requirement: DataRequirementV2,
        plan: DataAcquisitionPlanV2,
    ) -> BarAcquisitionResult:
        if plan.requirement != requirement:
            raise ValueError("shared acquisition plan does not match requirement")
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("official daily acquisition requires an instrument target")
        return self.acquire_routes(
            requirement.target.instrument,
            plan.routes,
            trade_date=requirement.request.end_at.date(),
        )


__all__ = [
    "HttpResponseLike",
    "RouteFetcher",
    "TaiwanOfficialDailyAcquisitionExecutor",
]
