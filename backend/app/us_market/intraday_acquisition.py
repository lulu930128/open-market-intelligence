"""US-owned provider acquisition for quote snapshots and intraday bars.

This module performs bounded provider I/O plus pure canonical conversion. It
never selects final evidence and never writes the database.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from app.config import Settings, settings as application_settings
from app.market_data.contracts import (
    BarFinalization,
    ConnectionStatus,
    EntitlementStatus,
    EvidenceFreshness,
    OperationalStatus,
    ProviderResourceHealth,
)
from app.market_data.gateway import BarAcquisitionResult, QuoteAcquisitionResult
from app.market_data.integration_contracts import (
    AcquisitionResourceAttempt,
    AcquisitionStatus,
    AcquisitionSummary,
    BarCapabilityRequest,
    DataRequirementV2,
    EvidenceTarget,
    InstrumentTarget,
    ProviderTimeframe,
    RawFetchReceiptV1,
    SnapshotCapabilityRequest,
)
from app.market_data.provider_catalog import DataAcquisitionPlanV2, ProviderResourceRouteV2
from app.market_data.policies import DataPurpose, RealtimePolicy
from app.market_data.quality_policy import completed_bar_is_current
from app.us_market.daily_ohlcv_acquisition import _failure_health, _health, _unique
from app.us_market.market_data.descriptors import (
    ALPACA_MINUTE_RESOURCE_ID,
    MASSIVE_INDEX_INTRADAY_RESOURCE_ID,
    MASSIVE_INDEX_QUOTE_RESOURCE_ID,
    TWELVE_INTRADAY_RESOURCE_ID,
    TWELVE_QUOTE_RESOURCE_ID,
    YAHOO_INTRADAY_RESOURCE_ID,
    YAHOO_QUOTE_RESOURCE_ID,
)
from app.us_market.providers.canonical import (
    canonical_alpaca_stock_bars_payload,
    canonical_massive_index_aggregates_payload,
    canonical_massive_index_snapshot_payload,
    canonical_twelve_data_intraday_payload,
    canonical_twelve_data_quote_payload,
    canonical_yahoo_chart_payload,
)
from app.us_market.providers.errors import USProviderDataError
from app.observability.provider_http import provider_http_failure
from app.us_market.providers.massive import (
    fetch_massive_index_aggregates_payload,
    fetch_massive_index_snapshot_payload,
)
from app.us_market.providers.twelve_data import (
    fetch_twelve_data_quote_payload,
    fetch_twelve_data_time_series_payload,
)
from app.us_market.providers.yahoo import fetch_yahoo_chart_payload
from app.us_market.providers.alpaca import fetch_alpaca_stock_bars_payload
from app.us_market.trading_calendar import US_MARKET_TIMEZONE


_TWELVE_PROVIDER_INTERVALS = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "45m": "45min",
    "1h": "1h",
}


def _field_path_present(value: object, field_path: str) -> bool:
    current = value
    for part in field_path.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return False
    return True


def _required_fields_present(
    observations: tuple[object, ...],
    requirement: DataRequirementV2,
) -> bool:
    required_fields = requirement.quality.required_fields
    return bool(observations) and all(
        _field_path_present(observation, field_path)
        for observation in observations
        for field_path in required_fields
    )


class USIntradayAcquisitionExecutor:
    def __init__(
        self,
        *,
        fetchers: Mapping[str, Callable[[ProviderResourceRouteV2, DataRequirementV2], tuple[Mapping, str]]] | None = None,
        settings: Settings | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetchers = dict(fetchers or {})
        self._settings = application_settings if settings is None else settings
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic

    def _fetch(
        self,
        route: ProviderResourceRouteV2,
        requirement: DataRequirementV2,
    ) -> tuple[Mapping, str]:
        injected = self._fetchers.get(route.resource_id)
        if injected is not None:
            return injected(route, requirement)
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("US intraday acquisition requires instrument target")
        symbol = requirement.target.instrument.symbol
        if route.resource_id == ALPACA_MINUTE_RESOURCE_ID:
            request = requirement.request
            assert isinstance(request, BarCapabilityRequest)
            end = min(request.end_at - timedelta(microseconds=1), self._clock() - timedelta(minutes=15))
            if end <= request.start_at:
                raise ValueError("ALPACA_DELAYED_SIP_NOT_RELEASED")
            return fetch_alpaca_stock_bars_payload(
                symbol=symbol, timeframe="1Min", start=request.start_at, end=end, limit=10000,
                feed="sip", adjustment="raw", sort="asc", timeout_seconds=route.timeout_seconds,
                api_key_id=self._settings.alpaca_api_key_id, api_secret_key=self._settings.alpaca_api_secret_key,
            )
        if route.resource_id in {YAHOO_QUOTE_RESOURCE_ID, YAHOO_INTRADAY_RESOURCE_ID}:
            range_value = "1d"
            if isinstance(requirement.request, BarCapabilityRequest):
                if (
                    requirement.request.end_at - requirement.request.start_at
                    > timedelta(days=1, minutes=5)
                ):
                    range_value = "5d"
            elif requirement.purpose is DataPurpose.REPAIR:
                range_value = "5d"
            return fetch_yahoo_chart_payload(
                symbol=symbol,
                range_value=range_value,
                interval="1m",
                timeout_seconds=route.timeout_seconds,
                include_prepost=True,
                resource="us_intraday_shared_core",
                **({"start_at": requirement.request.start_at, "end_at": requirement.request.end_at}
                   if isinstance(requirement.request, BarCapabilityRequest) and requirement.request.completed_only else {}),
            )
        if route.resource_id in {
            MASSIVE_INDEX_QUOTE_RESOURCE_ID,
            MASSIVE_INDEX_INTRADAY_RESOURCE_ID,
        }:
            api_key = str(self._settings.massive_api_key or "").strip()
            if not api_key:
                raise USProviderDataError(
                    provider="massive",
                    code="MASSIVE_API_KEY_NOT_CONFIGURED",
                    category="configuration",
                    message="Massive API key is not configured.",
                )
            if route.resource_id == MASSIVE_INDEX_QUOTE_RESOURCE_ID:
                return fetch_massive_index_snapshot_payload(
                    symbol=symbol,
                    api_key=api_key,
                    timeout_seconds=route.timeout_seconds,
                )
            assert isinstance(requirement.request, BarCapabilityRequest)
            return fetch_massive_index_aggregates_payload(
                symbol=symbol,
                api_key=api_key,
                interval=requirement.request.interval,
                start_at=requirement.request.start_at,
                end_at=requirement.request.end_at,
                limit=requirement.request.max_bars,
                timeout_seconds=route.timeout_seconds,
            )
        api_key = str(self._settings.twelve_data_api_key or "").strip()
        if not api_key:
            raise USProviderDataError(
                provider="twelve_data",
                code="TWELVE_DATA_API_KEY_NOT_CONFIGURED",
                category="configuration",
                message="Twelve Data API key is not configured.",
            )
        if route.resource_id == TWELVE_QUOTE_RESOURCE_ID:
            return fetch_twelve_data_quote_payload(
                symbol=symbol,
                api_key=api_key,
                timeout_seconds=route.timeout_seconds,
            )
        if route.resource_id == TWELVE_INTRADAY_RESOURCE_ID:
            assert isinstance(requirement.request, BarCapabilityRequest)
            provider_interval = _TWELVE_PROVIDER_INTERVALS.get(
                requirement.request.interval
            )
            if provider_interval is None:
                raise ValueError("unsupported Twelve Data canonical interval")
            return fetch_twelve_data_time_series_payload(
                symbol=symbol,
                api_key=api_key,
                interval=provider_interval,
                outputsize=requirement.request.max_bars,
                timezone_name="America/New_York",
                timeout_seconds=route.timeout_seconds,
                **({
                    "start_date": requirement.request.start_at.astimezone(US_MARKET_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S"),
                    "end_date": (requirement.request.end_at - timedelta(seconds=1)).astimezone(US_MARKET_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S"),
                } if requirement.request.completed_only else {}),
            )
        raise ValueError(f"unsupported US intraday resource: {route.resource_id}")

    def _canonical(
        self,
        route: ProviderResourceRouteV2,
        requirement: DataRequirementV2,
        payload: Mapping,
        fetched_at: datetime,
    ):
        assert isinstance(requirement.target, InstrumentTarget)
        if route.resource_id == ALPACA_MINUTE_RESOURCE_ID:
            return canonical_alpaca_stock_bars_payload(instrument=requirement.target.instrument,
                payload=payload, fetched_at=fetched_at, interval="1m")
        if route.resource_id in {YAHOO_QUOTE_RESOURCE_ID, YAHOO_INTRADAY_RESOURCE_ID}:
            return canonical_yahoo_chart_payload(
                instrument=requirement.target.instrument,
                payload=payload,
                fetched_at=fetched_at,
                interval="1m",
                session_scope="all",
            )
        if route.resource_id == TWELVE_QUOTE_RESOURCE_ID:
            return canonical_twelve_data_quote_payload(
                instrument=requirement.target.instrument,
                payload=payload,
                fetched_at=fetched_at,
            )
        if route.resource_id == MASSIVE_INDEX_QUOTE_RESOURCE_ID:
            return canonical_massive_index_snapshot_payload(
                instrument=requirement.target.instrument,
                payload=payload,
                fetched_at=fetched_at,
            )
        if route.resource_id == MASSIVE_INDEX_INTRADAY_RESOURCE_ID:
            assert isinstance(requirement.request, BarCapabilityRequest)
            return canonical_massive_index_aggregates_payload(
                instrument=requirement.target.instrument,
                payload=payload,
                fetched_at=fetched_at,
                interval=requirement.request.interval,
            )
        assert isinstance(requirement.request, BarCapabilityRequest)
        provider_interval = _TWELVE_PROVIDER_INTERVALS.get(
            requirement.request.interval
        )
        if provider_interval is None:
            raise ValueError("unsupported Twelve Data canonical interval")
        return canonical_twelve_data_intraday_payload(
            instrument=requirement.target.instrument,
            payload=payload,
            fetched_at=fetched_at,
            interval=provider_interval,
        )

    @staticmethod
    def _receipt(
        route: ProviderResourceRouteV2,
        *,
        batch,
        raw_text: str,
        content_hash: str,
        fetched_at: datetime,
        url: str,
        source: str,
        parser_version: str,
    ) -> RawFetchReceiptV1:
        return RawFetchReceiptV1(
            provider=route.provider_key,
            source=source,
            resource_id=route.resource_id,
            fetched_at=fetched_at,
            method="GET",
            url=url,
            status_code=200,
            content_type="application/json",
            content_hash=content_hash,
            raw_text=raw_text,
            parser_version=parser_version,
            provider_timeframe=batch.provider_timeframe,
        )

    def _execute(self, requirement: DataRequirementV2, plan: DataAcquisitionPlanV2, *, quote: bool):
        if plan.requirement != requirement:
            raise ValueError("shared acquisition plan does not match requirement")
        started_at = self._monotonic()
        attempts: list[AcquisitionResourceAttempt] = []
        receipts: list[RawFetchReceiptV1] = []
        observations: list = []
        health: list[ProviderResourceHealth] = []
        limitations: list[str] = []
        failures = 0
        for route in plan.routes:
            if not quote and len(observations) >= requirement.bounds.max_rows:
                limitations.append("ACQUISITION_ROW_BOUND_REACHED")
                break
            attempts.append(AcquisitionResourceAttempt(provider=route.provider_key, resource_id=route.resource_id))
            checked_at = self._clock()
            try:
                payload, url = self._fetch(route, requirement)
                raw_text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
                fetched_at = self._clock()
                batch = self._canonical(route, requirement, payload, fetched_at)
                if quote:
                    canonical = batch.snapshot.quote if batch.snapshot is not None else None
                    current = (canonical,) if canonical is not None else ()
                else:
                    assert isinstance(requirement.request, BarCapabilityRequest)
                    # Defer only a valid Twelve 1m forming observation. Malformed
                    # identities/times remain visible to the canonical writer.
                    completed = []
                    for bar in batch.bars:
                        forming = (
                            route.provider_key == "twelve_data"
                            and requirement.request.interval == bar.interval == "1m"
                            and bar.instrument == requirement.target.instrument
                            and bar.start_at.second == bar.start_at.microsecond == 0
                            and bar.end_at - bar.start_at == timedelta(minutes=1)
                            and bar.lineage.event_at == bar.end_at
                            and bar.lineage.fetched_at == fetched_at
                            and bar.finalization is BarFinalization.PROVISIONAL
                            and bar.start_at <= fetched_at < bar.end_at
                        )
                        if forming:
                            limitations.append("INCOMPLETE_INTRADAY_BAR_DEFERRED")
                        else:
                            completed.append(bar)
                    bounded = sorted(
                        (
                            bar for bar in completed
                            if requirement.request.start_at <= bar.start_at <= requirement.request.end_at
                        ),
                        key=lambda bar: bar.start_at,
                    )
                    remaining_rows = max(
                        0,
                        requirement.bounds.max_rows - len(observations),
                    )
                    route_limit = min(
                        requirement.request.max_bars,
                        remaining_rows,
                    )
                    if len(bounded) > route_limit:
                        limitations.append(
                            "PROVIDER_RESPONSE_TRUNCATED_TO_REQUEST_BOUND"
                        )
                    current = tuple(bounded[-route_limit:]) if route_limit else ()
                receipt_evidence = current or (batch.bars if not quote else ())
                source = (
                    receipt_evidence[0].lineage.source if receipt_evidence else
                    "massive.indices.snapshot" if route.resource_id == MASSIVE_INDEX_QUOTE_RESOURCE_ID else
                    f"massive.indices.aggregates.{requirement.request.interval}" if route.resource_id == MASSIVE_INDEX_INTRADAY_RESOURCE_ID else
                    "yahoo.chart.1m" if route.provider_key == "yahoo_chart" else
                    ALPACA_MINUTE_RESOURCE_ID if route.resource_id == ALPACA_MINUTE_RESOURCE_ID else
                    "twelve_data.quote" if quote else
                    f"twelve_data.time_series.{requirement.request.interval}"
                )
                parser = (
                    receipt_evidence[0].lineage.raw_contract_version if receipt_evidence else
                    "massive.indices.snapshot.v3" if route.resource_id == MASSIVE_INDEX_QUOTE_RESOURCE_ID else
                    "massive.indices.aggregates.v2" if route.resource_id == MASSIVE_INDEX_INTRADAY_RESOURCE_ID else
                    "yahoo.chart.v8" if route.provider_key == "yahoo_chart" else
                    "alpaca.stock_bars.v2" if route.resource_id == ALPACA_MINUTE_RESOURCE_ID else
                    "twelve_data.quote.v1" if quote else
                    "twelve_data.time_series.v1"
                )
                current = tuple(
                    item.model_copy(update={"lineage": item.lineage.model_copy(update={"content_hash": content_hash})})
                    for item in current
                )
                receipts.append(self._receipt(route, batch=batch, raw_text=raw_text, content_hash=content_hash, fetched_at=fetched_at, url=url, source=source, parser_version=parser))
                observations.extend(current)
                limitations.extend(route.limitations)
                limitations.extend(batch.limitations)
                latest_event = (
                    current[-1].lineage.event_at
                    if current
                    else None
                )
                evidence_age_seconds = (
                    (requirement.requested_at - latest_event).total_seconds()
                    if latest_event is not None
                    else float("inf")
                )
                evidence_is_fresh = (
                    bool(current)
                    and -300
                    <= evidence_age_seconds
                    <= requirement.freshness.max_age_seconds
                )
                if not quote:
                    completed_current = completed_bar_is_current(
                        requirement.freshness, provider=route.provider_key,
                        observed_at=latest_event, now=max(requirement.requested_at, fetched_at),
                    )
                    if completed_current is not None:
                        evidence_is_fresh = bool(current) and completed_current
                snapshot_age_seconds = (
                    requirement.requested_at - fetched_at
                ).total_seconds()
                snapshot_is_fresh = (
                    -300
                    <= snapshot_age_seconds
                    <= requirement.freshness.max_age_seconds
                )
                required_fields_present = _required_fields_present(
                    current,
                    requirement,
                )
                provider_timeframe_unsatisfied = (
                    quote
                    and requirement.realtime_policy is RealtimePolicy.REQUIRE_LIVE
                    and batch.provider_timeframe is not ProviderTimeframe.REAL_TIME
                )
                target_satisfied = not provider_timeframe_unsatisfied and required_fields_present and (
                    (snapshot_is_fresh if quote else evidence_is_fresh)
                    or requirement.freshness.evidence_target
                    is EvidenceTarget.LATEST_AVAILABLE
                )
                if current and not evidence_is_fresh:
                    limitations.append(
                        "LAST_TRADE_OLD_BUT_PROVIDER_CURRENT"
                        if quote and snapshot_is_fresh
                        else "REQUESTED_EVIDENCE_STALE"
                    )
                if not target_satisfied:
                    failures += 1
                    if provider_timeframe_unsatisfied:
                        limitations.append("MASSIVE_REALTIME_ENTITLEMENT_UNSATISFIED")
                    elif not current:
                        limitations.append("REQUESTED_EVIDENCE_NOT_OBSERVED")
                    elif not required_fields_present:
                        limitations.append("REQUESTED_EVIDENCE_UNUSABLE")
                detail_code = (
                    "MASSIVE_REALTIME_ENTITLEMENT_UNSATISFIED"
                    if provider_timeframe_unsatisfied
                    else
                    "US_QUOTE_OBSERVED"
                    if quote and evidence_is_fresh
                    else "US_INTRADAY_OBSERVED"
                    if evidence_is_fresh
                    else "LAST_TRADE_OLD_BUT_PROVIDER_CURRENT"
                    if quote and current and snapshot_is_fresh
                    else "LATEST_AVAILABLE_EVIDENCE_OBSERVED"
                    if target_satisfied
                    else "REQUESTED_EVIDENCE_UNUSABLE"
                    if current and not required_fields_present
                    else "REQUESTED_EVIDENCE_STALE"
                    if current
                    else "REQUESTED_EVIDENCE_NOT_OBSERVED"
                )
                health.append(_health(
                    route,
                    checked_at=fetched_at,
                    connection=ConnectionStatus.CONNECTED,
                    operational=(
                        OperationalStatus.HEALTHY
                        if target_satisfied
                        else OperationalStatus.DEGRADED
                    ),
                    freshness=(
                        EvidenceFreshness.FRESH
                        if current
                        and (snapshot_is_fresh if quote else evidence_is_fresh)
                        else EvidenceFreshness.STALE
                        if current
                        else EvidenceFreshness.MISSING
                    ),
                    detail_code=detail_code,
                    entitlement=(
                        EntitlementStatus.PLAN_RESTRICTED
                        if provider_timeframe_unsatisfied
                        else EntitlementStatus.ENTITLED
                    ),
                ))
                if target_satisfied:
                    break
            except Exception as exc:
                failures += 1
                failure_health, code = _failure_health(route, checked_at=checked_at, error=exc)
                health.append(failure_health)
                limitations.append(code)
                if not quote:
                    http_failure = provider_http_failure(exc)
                    if isinstance(exc, TimeoutError) or (http_failure is not None and http_failure.status == "timeout"):
                        limitations.append("INTRADAY_PROVIDER_TIMEOUT")
        deferred_only = bool(receipts) and "INCOMPLETE_INTRADAY_BAR_DEFERRED" in limitations
        status = AcquisitionStatus.PARTIAL if (observations or deferred_only) and failures else AcquisitionStatus.COMPLETED if observations else AcquisitionStatus.FAILED if attempts else AcquisitionStatus.NOT_ATTEMPTED
        summary = AcquisitionSummary(
            attempted=bool(attempts),
            status=status,
            providers_attempted=tuple(dict.fromkeys(item.provider for item in attempts)),
            resource_attempts=tuple(attempts),
            external_calls=len(attempts),
            subscriptions_created=0,
            elapsed_ms=max(0, int((self._monotonic() - started_at) * 1000)),
            limitations=_unique(limitations),
        )
        result_type = QuoteAcquisitionResult if quote else BarAcquisitionResult
        return result_type(summary=summary, observations=tuple(observations), receipts=tuple(receipts), provider_health=tuple(health))

    def acquire_quote_observations(self, requirement: DataRequirementV2, plan: DataAcquisitionPlanV2) -> QuoteAcquisitionResult:
        if not isinstance(requirement.request, SnapshotCapabilityRequest) or requirement.request.capability_id != "quote.snapshot":
            raise ValueError("US quote acquisition capability mismatch")
        return self._execute(requirement, plan, quote=True)

    def acquire_bar_observations(self, requirement: DataRequirementV2, plan: DataAcquisitionPlanV2) -> BarAcquisitionResult:
        if not isinstance(requirement.request, BarCapabilityRequest) or requirement.request.capability_id != "intraday.bars":
            raise ValueError("US intraday acquisition capability mismatch")
        return self._execute(requirement, plan, quote=False)


__all__ = ["USIntradayAcquisitionExecutor"]
