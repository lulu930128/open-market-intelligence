"""TWSE MIS provider IO and parsing for current-session market breadth."""

from __future__ import annotations

from math import ceil, isfinite
from functools import partial

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from uuid import uuid4

import requests

from app.http_client import new_session
from app.observability.provider_http import provider_http_failure
from app.market.index_parsers import as_float, as_int, parse_trade_date, regular_stock_code
from app.market.providers import http_get, twse_mis
from app.market.providers.tw_current_market import CurrentMarketProviderPayload, breadth_receipt_reference
from app.market.providers.twse_mis_canonical import published_price_bounds
from app.market.providers.twse_mis_breadth_evidence import (
    bounded_fetch, close_after_venue_transport, original_message_evidence, distribution,
    AcquisitionDeadlineExceeded, AcquisitionInFlight, reset_io_slots,
)
from app.market.tw_breadth_acquisition_contract import BreadthAcquisitionEvidence
from app.market.providers.twse_mis_guard import (
    TWSE_MIS_PROVIDER_GUARD,
    TwseMisGuardDecision,
    response_failure_metadata,
)
from app.market.tw_market_breadth_contract import (
    actual_quote_ohl,
    TW_MARKET_BREADTH_STOCK_STATE_VERSION,
    TW_MARKET_BREADTH_VERSION,
    classify_twse_mis_breadth_coverage,
    breadth_classification_diagnostics,
    resolve_twse_mis_breadth_price_state,
    taiwan_breadth_market_session,
)
from app.market_data.contracts import OperationalStatus
from app.market.trading_calendar import TAIWAN_SESSION_CLOSE_TIME, TAIWAN_CLOSE_RESOLUTION_TIME
from app.market.exchange_calendar_cache import exchange_calendar_read_scope


TAIPEI_TZ = timezone(timedelta(hours=8))
_CACHE_TTL_SECONDS = 30
_BATCH_SIZE = 100
_BATCH_MAX_WAIT_SECONDS = 4.0
_BATCH_SOCKET_TIMEOUT_SECONDS = twse_mis.STOCK_BATCH_TIMEOUT_SECONDS
_MAX_CODES = 2_000
_RESCUE_BACKOFF_SECONDS = 60
_FINALIZATION_ALLOWANCE_SECONDS = 2.0

UniverseReader = Callable[[str], list[str]]

_CACHE: dict[str, dict[str, object]] = {}
_LAST_GOOD: dict[str, dict[str, object]] = {}
_STOCK_ROWS: dict[str, list[dict[str, object]]] = {}
_REFRESH_LOCKS = {venue: Lock() for venue in ("TWSE", "TPEX")}


def _chunks(values: list[str], size: int) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _snapshot_time(message: dict[str, object]) -> datetime | None:
    trade_date = parse_trade_date(message.get("d") or message.get("^"))
    time_text = str(message.get("t") or message.get("%") or "")
    if trade_date is None or not time_text:
        return None
    try:
        hour, minute, second = (int(part) for part in time_text.split(":"))
        return datetime(
            trade_date.year,
            trade_date.month,
            trade_date.day,
            hour,
            minute,
            second,
            tzinfo=TAIPEI_TZ,
        )
    except (TypeError, ValueError):
        return None


def _prices_equal(left: float | None, right: float | None) -> bool:
    return left is not None and right is not None and abs(left - right) < 0.000001


def _classify_message(
    message: dict[str, object],
    market: str,
    *, cached_state: dict | None = None,
    observed_at: datetime | None = None,
) -> dict[str, object] | None:
    code = regular_stock_code(message.get("c"))
    if code is None:
        return None
    trade_date = parse_trade_date(message.get("d") or message.get("^"))
    snapshot_at = _snapshot_time(message)
    if cached_state is not None and snapshot_at is not None:
        prior_at = cached_state.get("price_as_of")
        if isinstance(prior_at, datetime) and prior_at > snapshot_at:
            # An out-of-order receipt cannot replace a newer actual trade.
            # Retain the prior companion, but do not count this as current receipt coverage.
            return None
    previous_close = as_float(message.get("y"))
    if previous_close is not None and (not isfinite(previous_close) or previous_close <= 0):
        previous_close = None
    price_state = resolve_twse_mis_breadth_price_state(
        trade_date=trade_date,
        snapshot_as_of=snapshot_at,
        last_trade_price=message.get("z"),
        cumulative_volume_lots=message.get("v"),
        last_trade_volume_lots=message.get("tv"),
        indicative_price=message.get("pz"),
        indicative_volume_lots=message.get("ps"),
        indicative_status=message.get("ts"),
        cached_state=cached_state,
        nested_trade=message.get("trade"),
        observed_at=observed_at or (
            datetime.fromisoformat(str(message["_omi_received_at"]))
            if message.get("_omi_received_at") else None
        ),
    )
    price_state.pop("cache_update", None)
    if cached_state is not None and price_state["price_source"] == "trade.z":
        prior_at = cached_state.get("price_as_of")
        if isinstance(prior_at, datetime) and prior_at > price_state["price_as_of"]:
            # Snapshot order alone cannot prove execution order for nested trade.
            return None
    latest_price = as_float(price_state.get("current_price"))
    direction: str | None = None
    if latest_price is not None and previous_close is not None:
        direction = (
            "advance"
            if latest_price > previous_close
            else "decline"
            if latest_price < previous_close
            else "unchanged"
        )
    cumulative_volume = as_int(price_state.get("cumulative_volume_lots"))
    estimated_trade_value = (
        int(latest_price * cumulative_volume * 1000)
        if latest_price is not None
        and cumulative_volume is not None
        and cumulative_volume >= 0
        else None
    )
    limit_up = as_float(message.get("u"))
    limit_down = as_float(message.get("w"))
    if limit_up is not None and (not isfinite(limit_up) or limit_up <= 0):
        limit_up = None
    if limit_down is not None and (not isfinite(limit_down) or limit_down <= 0):
        limit_down = None
    if limit_up is not None and limit_down is not None and limit_up < limit_down:
        limit_up = limit_down = None
    if latest_price is not None and (
        (limit_up is not None and latest_price > limit_up)
        or (limit_down is not None and latest_price < limit_down)
    ):
        limit_up = limit_down = None
    bounds = published_price_bounds(message)
    return {
        "code": code,
        "market": market,
        "trade_date": trade_date,
        "as_of": snapshot_at,
        "observation_received_at": message.get("_omi_received_at"),
        **price_state,
        "price_lineage": cached_state.get("lineage") if cached_state and price_state["price_source"] == "session_cache" else None,
        "current_price": latest_price,
        "previous_close": previous_close,
        "open_price": as_float(message.get("o")),
        "high_price": as_float(message.get("h")),
        "low_price": as_float(message.get("l")),
        "cumulative_volume_lots": cumulative_volume,
        "estimated_trade_value": estimated_trade_value,
        "published_bounds": bounds.model_dump(mode="json") if bounds else None,
        "direction": direction,
        "is_limit_up": (
            latest_price == limit_up
        ) if latest_price is not None and limit_up is not None and limit_up > 0 else None,
        "is_limit_down": (
            latest_price is not None
            and limit_down is not None
            and limit_down > 0 and latest_price == limit_down
        ) if latest_price is not None and limit_down is not None and limit_down > 0 else None,
    }


def _fetch_messages(
    codes: list[str],
    market: str,
    timeout_seconds: float,
    *,
    initial_decision: TwseMisGuardDecision | None = None,
    diagnostics: dict[str, object] | None = None,
    phase: str = "scan",
    deadline: float | None = None,
) -> tuple[list[dict[str, object]], int, int]:
    session = new_session()
    try:
        return _fetch_scan_batches(codes, market, timeout_seconds, initial_decision=initial_decision,
            diagnostics=diagnostics, phase=phase, deadline=deadline,
            request=partial(http_get, request_callable=session.request))
    finally:
        close_after_venue_transport("otc" if market == "TPEX" else "tse", session.close)


def _fetch_scan_batches(codes, market, timeout_seconds, *, initial_decision, diagnostics,
                        phase, deadline, request):
    batches = list(_chunks(codes, _BATCH_SIZE))
    messages: list[dict[str, object]] = []
    failed = 0
    skipped = 0
    failures = []
    external_calls = 0
    started_at = monotonic()
    deadline = started_at + timeout_seconds if deadline is None else deadline
    batch_evidence = []
    event_delays = []
    stop_reason = None
    next_code = codes[0] if codes else None
    deadline_failed_code = None
    for index, batch in enumerate(batches):
        batch_started = monotonic()
        remaining_seconds = deadline - batch_started
        evidence = dict(batch_index=index + 1, phase=phase, requested=len(batch), returned=0,
                        eligible_stock_rows=0, actual_z=0, missing_z=0, verified_no_trade=0,
                        duration_ms=0, receipt_at=None, event_min=None, event_max=None,
                        remaining_budget_at_start_seconds=max(0.0, remaining_seconds),
                        caller_wait_seconds=None,
                        attempted=False, error=None, timeout=False)
        batch_evidence.append(evidence)
        if stop_reason or remaining_seconds <= 0:
            if index == 0 and initial_decision and initial_decision.attempt:
                TWSE_MIS_PROVIDER_GUARD.cancel_attempt(initial_decision.attempt)
            reason = stop_reason or "budget_exhausted"
            evidence["error"] = reason
            skipped += 1
            failures.append({"batch_ordinal": index + 1, "reason": reason, "attempted": False})
            continue
        decision = (
            initial_decision
            if index == 0 and initial_decision is not None
            else TWSE_MIS_PROVIDER_GUARD.before_request()
        )
        if not decision.allowed:
            skipped += 1
            evidence["error"] = stop_reason = "guard_open"
            failures.append({"batch_ordinal": index + 1, "reason": "guard_open", "attempted": False})
            continue
        attempt = decision.attempt
        if attempt is None:
            raise RuntimeError("TWSE MIS guard allowed a request without an attempt token")
        external_calls += 1
        evidence["attempted"] = True
        # Advance past an attempted timeout as well: a slow prefix must not
        # permanently starve the tail on the next bounded acquisition.
        next_code = batches[(index + 1) % len(batches)][0]
        try:
            remaining_seconds = max(0.0, deadline - monotonic())
            batch_wait_seconds = min(remaining_seconds, _BATCH_MAX_WAIT_SECONDS)
            evidence["transport_budget_seconds"] = batch_wait_seconds
            # A completed batch reached 9.531s on 11/26. Use the stock batch
            # provider's transport contract, bounded by the venue's remaining
            # time. Polling or resuming never starts another socket.
            socket_timeout = min(remaining_seconds, _BATCH_SOCKET_TIMEOUT_SECONDS)
            evidence["socket_timeout_seconds"] = socket_timeout
            fetch_started = monotonic()
            phase_timing = {}
            # Time the bounded caller-side invocation, including caller deadline.
            # Unlike phase_timing, this receipt field cannot be mutated by a late worker.
            try:
                batch_messages = bounded_fetch(
                    twse_mis.fetch_stock_messages, batch_wait_seconds,
                    batch,
                    scan_remaining=remaining_seconds, admission_evidence=evidence,
                    guard_after_wait=TWSE_MIS_PROVIDER_GUARD.snapshot,
                    exchange="otc" if market == "TPEX" else "tse",
                    timeout_seconds=max(0.001, socket_timeout),
                    request=request,
                    phase_timing=phase_timing,
                )
            except AcquisitionDeadlineExceeded as exc:
                # A per-batch wait is not the scan deadline. Keep the same
                # worker and socket budget; spend only the scan's remainder.
                # Nothing is published after the absolute deadline, and no
                # completed rows from a previous scan are merged into this one.
                evidence["initial_wait_deadline_exceeded"] = True
                resume_started = monotonic()
                try:
                    batch_messages = exc.resume(max(0.0, deadline - resume_started))
                finally:
                    evidence["resumed_wait_seconds"] = max(0.0, monotonic() - resume_started)
            finally:
                evidence["caller_wait_seconds"] = max(0.0, monotonic() - fetch_started)
            fetch_finished = monotonic()
            evidence.update(fetch_decode_seconds=fetch_finished - fetch_started, **phase_timing)
            # Check IO/decode completion before classification and digest. An
            # admitted batch remains evidence even if bounded finalization runs
            # into the tail allowance; no further IO starts past the scan budget.
            evidence["fetch_completed_in_budget"] = fetch_finished <= deadline
            if fetch_finished > deadline:
                raise AcquisitionDeadlineExceeded("TWSE_MIS_ACQUISITION_DEADLINE")
            if len(batch_messages) > _BATCH_SIZE:
                raise ValueError("TWSE_MIS_BATCH_ROW_BOUND_EXCEEDED")
            received_at = datetime.now(TAIPEI_TZ)
            evidence["receipt_at"] = received_at.isoformat()
            eligible = [message for message in batch_messages if str(message.get("c")) in batch]
            with exchange_calendar_read_scope():
                rows = [row for message in eligible if (row := _classify_message(message, market, observed_at=received_at))]
            actual_codes = {str(row["code"]) for row in rows if row.get("has_actual_trade")}
            missing = [message for message in eligible if str(message.get("c")) not in actual_codes]
            times = [at for message in eligible if (at := _snapshot_time(message)) is not None]
            event_delays.extend((received_at - at).total_seconds() for at in times)
            evidence["classification_seconds"] = monotonic() - fetch_finished
            digest_started = monotonic()
            evidence.update(original_message_evidence(batch_messages, missing))
            evidence["digest_seconds"] = monotonic() - digest_started
            evidence.update(returned=len(batch_messages), eligible_stock_rows=len(rows),
                            actual_z=sum(bool(row.get("has_actual_trade")) for row in rows),
                            missing_z=len(missing),
                            verified_no_trade=classify_twse_mis_breadth_coverage(rows, universe_count=len(rows))["valid_no_trade"],
                            event_min=min(times).isoformat() if times else None,
                            event_max=max(times).isoformat() if times else None)
        except Exception as exc:
            caller_deadline = isinstance(exc, AcquisitionDeadlineExceeded)
            if caller_deadline:
                # No second transport after a caller timeout, even if the
                # retained worker happens to complete during finalization.
                stop_reason = "transport_in_flight"
            failure = provider_http_failure(exc)
            is_timeout = (
                caller_deadline
                or (failure is not None and failure.status == "timeout")
                or isinstance(exc, (TimeoutError, requests.Timeout))
            )
            # Completed failure timing is safe to snapshot. A timed-out worker
            # may still mutate its private dict; never attach that to a receipt.
            if not isinstance(exc, (AcquisitionDeadlineExceeded, AcquisitionInFlight)):
                evidence.update(phase_timing)
            if is_timeout:
                evidence.update(
                    timeout_origin="acquisition_deadline" if caller_deadline else "provider",
                    timeout_stage=failure.timeout_stage if failure and not caller_deadline else None,
                )
            if monotonic() >= deadline and not isinstance(exc, AcquisitionInFlight):
                deadline_failed_code = batch[0]
            status_code, headers = response_failure_metadata(exc)
            if isinstance(exc, AcquisitionInFlight):
                TWSE_MIS_PROVIDER_GUARD.cancel_attempt(attempt)
                external_calls -= 1
                skipped += 1
                evidence["attempted"] = False
                # No new IO worker was entered: preserve unknown caller wait.
                evidence["caller_wait_seconds"] = None
                next_code = batch[0]
                stop_reason = "transport_in_flight"
                evidence["admission_detail_code"] = str(exc)
            elif caller_deadline:
                # The still-owned transport has no upstream outcome yet. Other
                # venues must not inherit a provider failure from this clock.
                TWSE_MIS_PROVIDER_GUARD.cancel_attempt(attempt)
            elif status_code is not None:
                TWSE_MIS_PROVIDER_GUARD.record_http_failure(
                    attempt,
                    status_code,
                    headers=headers,
                )
            else:
                TWSE_MIS_PROVIDER_GUARD.record_failure(
                    attempt,
                    detail_code=f"TWSE_MIS_{type(exc).__name__.upper()}"
                )
            failed += int(not isinstance(exc, AcquisitionInFlight))
            failures.append({"batch_ordinal": index + 1, "attempted": evidence["attempted"],
                "reason": "rate_limited" if status_code == 429 else "http_error" if status_code else
                          "transport_in_flight" if isinstance(exc, AcquisitionInFlight) else
                          "timeout" if is_timeout else
                          "parse_error" if isinstance(exc, (ValueError, TypeError)) else "transport_error",
                "http_status": status_code,
            })
            evidence.update(error=failures[-1]["reason"], timeout=failures[-1]["reason"] == "timeout")
            if status_code == 429 or not TWSE_MIS_PROVIDER_GUARD.snapshot().allowed:
                stop_reason = "guard_open"
        else:
            messages.extend({**message, "_omi_received_at": received_at.isoformat()} for message in eligible)
            TWSE_MIS_PROVIDER_GUARD.record_success(attempt)
        finally:
            if "fetch_decode_seconds" not in evidence:
                evidence["fetch_decode_seconds"] = monotonic() - fetch_started
            evidence["duration_ms"] = round((monotonic() - batch_started) * 1000, 3)
    # A batch starved of the last fraction of the deadline gets a full budget
    # next time. If nothing succeeded, advance past the failed segment instead
    # of letting a genuinely stuck prefix monopolize every refresh.
    # An earlier parse/HTTP failure must not pin every new round to that prefix.
    if messages and deadline_failed_code is not None:
        next_code = deadline_failed_code
    if diagnostics is not None:
        diagnostics.update(attempted_batch_count=external_calls, failed_batch_count=failed, skipped_batch_count=skipped,
            batch_failures=failures, elapsed_ms=round((monotonic() - started_at) * 1000),
            batches=batch_evidence, _event_delays=event_delays)
        if phase == "scan":
            diagnostics.update(scan_start_code=codes[0] if codes else None,
                               scan_next_code=next_code)
    return messages, failed, external_calls


def _universe_definition(market: str) -> dict[str, object]:
    return {
        "authority": "omi_stock_master",
        "inclusion_rule": (
            f"market={market}, is_active=true, instrument_type=stock, "
            "four_digit_numeric_security_code"
        ),
        "instrument_type_policy": (
            "Non-stock instruments are excluded when StockMaster classifies "
            "them separately; ETF/ETN treatment therefore depends on registry classification."
        ),
        "missing_quote_policy": "unknown_not_unchanged",
        "official_full_market": False,
    }


def _label(market: str) -> str:
    return f"{'上市' if market == 'TWSE' else '上櫃'}即時廣度（註冊範圍）"


def _cache(
    market: str, payload: dict[str, object] | None,
    *, provider_result: CurrentMarketProviderPayload | None = None,
    scan_started_at: float | None = None,
) -> None:
    now = monotonic()
    # A 45s scan plus a fresh 30s TTL suppressed the next minute's acquisition.
    # Still coalesce immediate concurrent callers after a slow scan.
    started = now if scan_started_at is None else scan_started_at
    _CACHE[market] = {
        **_CACHE.get(market, {}),
        "expires_at": max(now + 5.0, started + _CACHE_TTL_SECONDS),
        "payload": payload,
        # A cache hit is not a successful new provider attempt. Preserve the
        # health of this receipt, including rescue failures and rate limits.
        "provider_health": {
            key: getattr(provider_result, key)
            for key in ("operational_status", "detail_code", "status_code",
                        "retry_after_seconds", "cooldown_until")
        } if provider_result is not None else {},
    }
    if (payload is not None and payload.get("failed_batch_count", 0) == 0
        and not payload.get("skipped_batch_count")
        and not (payload.get("acquisition_diagnostics") or {}).get("deadline_exceeded")):
        _LAST_GOOD[market] = payload


def _stale(market: str, *, circuit_open: bool) -> dict[str, object] | None:
    payload = _LAST_GOOD.get(market)
    if payload is None:
        return None
    guard = TWSE_MIS_PROVIDER_GUARD.snapshot()
    return {
        **payload,
        "acquisition_fallback": True,
        "last_success": breadth_receipt_reference(payload, market),
        "latest_attempt_status": "blocked" if circuit_open else "failed",
        "source": "twse_mis_live_breadth_stale",
        "warnings": [
            *[str(item) for item in payload.get("warnings") or []],
            (
                "TWSE MIS breadth refresh is temporarily suspended by the provider circuit breaker."
                if circuit_open
                else "TWSE MIS breadth refresh failed; returning the last successful snapshot."
            ),
        ],
        "provider_guard": {
            "status": "circuit_open" if circuit_open else "degraded",
            "retry_after_seconds": (
                guard.retry_after_seconds if circuit_open else None
            ),
        },
    }


@exchange_calendar_read_scope()
def _build_payload(
    market: str,
    codes: list[str],
    messages: list[dict[str, object]],
    failed_batches: int,
    *, prior_states: dict[str, dict] | None = None,
    expected_trade_date: date | None = None,
) -> dict[str, object] | None:
    code_set = set(codes)
    prior_states = prior_states or {}
    # Pick the latest message per instrument before classification; receipt order
    # must not double count a symbol or make an older event replace a newer one.
    unique_messages = {}
    rejected_session_count = 0
    for message in messages:
        code = str(message.get("c") or "")
        if code not in code_set:
            continue
        if expected_trade_date is not None and (
            (snapshot_at := _snapshot_time(message)) is None
            or snapshot_at.date() != expected_trade_date
        ):
            rejected_session_count += 1
            continue
        previous = unique_messages.get(code)
        if previous is None or (str(message.get("d")), str(message.get("t"))) >= (str(previous.get("d")), str(previous.get("t"))):
            unique_messages[code] = message
    rows = [
        row
        for message in unique_messages.values()
        for row in [_classify_message(message, market, cached_state=prior_states.get(str(message.get("c"))))]
        if row is not None and row["code"] in code_set
    ]
    if not rows:
        _STOCK_ROWS[market] = []
        return None
    _STOCK_ROWS[market] = [dict(row) for row in rows]
    received_codes = {str(row["code"]) for row in rows}
    advance = sum(row.get("direction") == "advance" for row in rows)
    decline = sum(row.get("direction") == "decline" for row in rows)
    unchanged = sum(row.get("direction") == "unchanged" for row in rows)
    classified = advance + decline + unchanged
    universe = len(codes)
    not_received = max(universe - len(received_codes), 0)
    aggregate_unknown = max(universe - classified, 0)
    received_unclassified = max(aggregate_unknown - not_received, 0)
    coverage_reason_counts = classify_twse_mis_breadth_coverage(
        rows,
        universe_count=universe,
    )
    directional_unavailable = aggregate_unknown - coverage_reason_counts["valid_no_trade"]
    event_times = [row["as_of"] for row in rows if isinstance(row.get("as_of"), datetime)]
    price_times = [
        row["price_as_of"]
        for row in rows
        if isinstance(row.get("price_as_of"), datetime)
    ]
    latest_trade_date = max((row["trade_date"] for row in rows if isinstance(row.get("trade_date"), date)), default=None)
    sessions = {str(row.get("market_session") or "unknown") for row in rows}
    session = next(iter(sessions)) if len(sessions) == 1 else "mixed"
    pending = session == "preopen" and classified == 0
    warnings: list[str] = []
    if rejected_session_count:
        warnings.append(f"TWSE_MIS_SESSION_ROWS_REJECTED:{rejected_session_count}")
    if directional_unavailable > 0:
        warnings.append(
            f"Some {market} MIS quotes did not expose a confirmed current-session actual trade."
        )
    if failed_batches > 0:
        warnings.append(f"{failed_batches} {market} MIS quote batch(es) failed.")
    trade_values = [
        int(row["estimated_trade_value"])
        for row in rows
        if row.get("estimated_trade_value") is not None
    ]
    trade_value = sum(trade_values) if trade_values else None
    value_minutes = {
        row["as_of"].replace(second=0, microsecond=0)
        for row in rows if row.get("estimated_trade_value") is not None
        and isinstance(row.get("as_of"), datetime)
    }
    if trade_values and (
        len(value_minutes) != 1
        or value_minutes != {max(event_times).replace(second=0, microsecond=0)}
    ):
        trade_value = None
        warnings.append("TWSE_MIS_ESTIMATE_COMPONENT_MINUTE_MISMATCH")
    elif trade_values:
        warnings.append("TWSE_MIS_SAMPLE_TRADE_VALUE_ESTIMATE_NOT_OFFICIAL_MARKET_TURNOVER")
    indicative = [row for row in rows if row.get("indicative_match_available")]
    auction_advance = sum(
        as_float(row.get("indicative_match_price")) is not None
        and as_float(row.get("previous_close")) is not None
        and float(row["indicative_match_price"]) > float(row["previous_close"])
        for row in indicative
    )
    auction_decline = sum(
        as_float(row.get("indicative_match_price")) is not None
        and as_float(row.get("previous_close")) is not None
        and float(row["indicative_match_price"]) < float(row["previous_close"])
        for row in indicative
    )
    auction_unchanged = sum(
        _prices_equal(
            as_float(row.get("indicative_match_price")),
            as_float(row.get("previous_close")),
        )
        for row in indicative
    )
    auction_coverage = auction_advance + auction_decline + auction_unchanged
    auction_status = (
        "provisional"
        if session in {"preopen", "closing_auction"} and auction_coverage > 0
        else "unavailable"
        if session in {"preopen", "closing_auction"}
        else "not_applicable"
    )
    source_prefix = (
        "twse_mis_tpex_live_breadth" if market == "TPEX" else "twse_mis_live_breadth"
    )
    return {
        "market": market,
        "version": TW_MARKET_BREADTH_VERSION,
        "state_contract_version": TW_MARKET_BREADTH_STOCK_STATE_VERSION,
        "price_states": {
            # Preserve historical actual trades separately from this receipt's
            # current-price qualification. Never refresh their time or lineage.
            **{code: {**state, "current_price_verified": False}
               for code, state in prior_states.items()
               if code in code_set
               and state.get("trade_date") == latest_trade_date},
            **{
                str(row["code"]): {
                    "trade_date": row["trade_date"], "price": row["current_price"],
                    "price_as_of": row["price_as_of"], "has_actual_trade": True,
                    **({key: value for key, value in prior_states.get(str(row["code"]), {}).items()
                        if key in ("open_price", "high_price", "low_price") and value is not None}
                       if row.get("price_source") == "session_cache" else actual_quote_ohl(row)),
                    "current_price_verified": True,
                    "lineage": row.get("price_lineage"),
                    "published_bounds": (
                        prior_states.get(str(row["code"]), {}).get("published_bounds")
                        if row.get("price_source") == "session_cache" else row.get("published_bounds")
                    ),
                    "published_bounds_at": (
                        prior_states.get(str(row["code"]), {}).get("published_bounds_at")
                        if row.get("price_source") == "session_cache" else row["as_of"] if row.get("published_bounds") else None
                    ),
                    "previous_close": (
                        prior_states.get(str(row["code"]), {}).get("previous_close")
                        if row.get("price_source") == "session_cache" else row.get("previous_close")
                    ),
                    "cumulative_volume_lots": (
                        prior_states.get(str(row["code"]), {}).get("cumulative_volume_lots")
                        if row.get("price_source") == "session_cache" else row.get("cumulative_volume_lots")
                    ),
                }
                for row in rows if row.get("has_actual_trade") and row.get("price_as_of")
            },
        },
        "status": (
            "pending_regular_session"
            if pending
            else "ready"
            if directional_unavailable == 0 and failed_batches == 0
            else "partial"
        ),
        "market_session": session,
        "price_semantics": "actual_trade_only",
        "decision_usable": (
            not pending
            and classified > 0
            and directional_unavailable == 0
            and failed_batches == 0
        ),
        "is_provisional": session in {"preopen", "regular", "closing_auction", "mixed"},
        "scope": "full_market_registered_stock_universe",
        "universe_source": f"StockMaster active {market} stock universe",
        "universe_definition": _universe_definition(market),
        "label": _label(market),
        "trade_date": latest_trade_date,
        "advance_count": advance,
        "decline_count": decline,
        "unchanged_count": unchanged,
        "total_count": universe,
        "universe_count": universe,
        "limits": {
            "universe_count": universe,
            **{
                side: {
                    "observed_count": sum(row.get(f"is_limit_{side}") is True for row in rows),
                    "evaluated_count": sum(isinstance(row.get(f"is_limit_{side}"), bool) for row in rows),
                    "unknown_count": universe - sum(isinstance(row.get(f"is_limit_{side}"), bool) for row in rows),
                }
                for side in ("up", "down")
            },
        },
        "limit_up_count": sum(row.get("is_limit_up") is True for row in rows) if universe and len(rows) == universe and all(isinstance(row.get("is_limit_up"), bool) for row in rows) else None,
        "limit_down_count": sum(row.get("is_limit_down") is True for row in rows) if universe and len(rows) == universe and all(isinstance(row.get("is_limit_down"), bool) for row in rows) else None,
        "trade_value": trade_value,
        "trade_value_is_estimate": trade_value is not None,
        "trade_value_semantics": (
            "estimated_latest_price_x_cumulative_volume_lots"
            if trade_value is not None
            else "unavailable"
        ),
        "trade_value_confidence": (
            "low" if len(trade_values) < universe or failed_batches else "medium"
        ) if trade_value is not None else None,
        "trade_value_sample_count": len(trade_values),
        "trade_value_sample_status": "partial_estimate" if trade_value is not None else "missing",
        "source": (
            source_prefix
            if directional_unavailable == 0 and failed_batches == 0
            else f"{source_prefix}_partial"
        ),
        "as_of": max(event_times) if event_times else datetime.now(TAIPEI_TZ),
        "snapshot_as_of": max(event_times) if event_times else None,
        "oldest_price_as_of": min(price_times) if price_times else None,
        "newest_price_as_of": max(price_times) if price_times else None,
        "coverage_count": classified,
        "classified_count": classified,
        "closing_match_coverage_count": sum(
            row.get("direction") in {"advance", "decline", "unchanged"}
            and isinstance(row.get("price_as_of"), datetime)
            and row["price_as_of"].date() == row.get("trade_date")
            and TAIWAN_SESSION_CLOSE_TIME <= row["price_as_of"].time()
            <= TAIWAN_CLOSE_RESOLUTION_TIME
            for row in rows
        ),
        "coverage_ratio": classified / universe if universe else 0.0,
        "unknown_count": aggregate_unknown,
        "received_unclassified_count": received_unclassified,
        "coverage_reason_counts": coverage_reason_counts,
        "classification_diagnostics": breadth_classification_diagnostics(rows),
        "message_count": len(received_codes),
        "missing_count": not_received,
        "not_received_count": not_received,
        "failed_batch_count": failed_batches,
        "component_stock_rows": [dict(row) for row in rows],
        "auction_breadth": {
            "market": market,
            "status": auction_status,
            "market_session": session,
            "scope": "full_market_registered_stock_universe",
            "trade_date": latest_trade_date,
            "as_of": max(event_times) if event_times else None,
            "advance_count": auction_advance,
            "decline_count": auction_decline,
            "unchanged_count": auction_unchanged,
            "coverage_count": auction_coverage,
            "unknown_count": max(universe - auction_coverage, 0),
            "universe_count": universe,
            "price_semantics": "auction_indicative",
            "is_provisional": auction_status == "provisional",
            "decision_usable": False,
            "source": "twse_mis_pz_ts",
        },
        "warnings": warnings,
    }


def _rescue_missing_z(
    market: str, codes: list[str], messages: list[dict[str, object]],
    payload: dict[str, object], *, prior_states: dict[str, dict] | None,
    remaining_seconds: float,
    evidence: dict | None = None,
) -> tuple[dict[str, object], int]:
    """Bounded second pass within the existing refresh, using the same guard/receipt."""
    from app.market.tw_current_market_capabilities import TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR

    remaining_seconds = max(0.0, remaining_seconds)
    rescue_deadline = monotonic() + remaining_seconds
    call_slots = max(0, TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR.max_external_calls_per_attempt
                     - int(payload.get("attempted_batch_count", 0)))
    today = datetime.now(TAIPEI_TZ).date()
    candidates = {
        str(row["code"]): row for row in payload["component_stock_rows"]
        if row.get("trade_date") == today
        and (as_int(row.get("cumulative_volume_lots")) or 0) > 0
        and not row.get("has_actual_trade")
        and row.get("market_session") in {"regular", "closing_auction", "close_resolution"}
    }
    diagnostics = dict(
        status="not_needed", candidate_count=len(candidates), selected_count=0,
        resolved_count=0, unresolved_count=0, attempted_batch_count=0,
        failed_batch_count=0, skipped_batch_count=0, batch_failures=[],
        max_symbols=max(1, min(len(codes), call_slots * _BATCH_SIZE)), max_batches=max(1, call_slots),
        timeout_seconds=max(1, ceil(remaining_seconds)), backoff_seconds=_RESCUE_BACKOFF_SECONDS,
    )
    payload["missing_z_rescue"] = diagnostics
    rescue = dict(candidate_count=len(candidates), attempted_count=0, succeeded_count=0,
                  failed_count=0, skipped_count=len(candidates), skip_reasons={})
    if evidence is not None:
        evidence["rescue"] = rescue
        evidence["rescue_max_budget_seconds"] = remaining_seconds
    if not candidates:
        return payload, 0
    state = _CACHE.setdefault(market, {})
    if monotonic() < float(state.get("rescue_next_at", 0)):
        diagnostics["status"] = "backoff"
        diagnostics["backoff_seconds"] = state.get("rescue_backoff_seconds", _RESCUE_BACKOFF_SECONDS)
        rescue["skip_reasons"] = {"RESCUE_SKIPPED_BACKOFF": len(candidates)}
        return payload, 0
    budget = rescue_deadline - monotonic()
    if budget <= 0 or not call_slots:
        diagnostics["status"] = "skipped"
        rescue["skip_reasons"] = {"RESCUE_SKIPPED_BUDGET": len(candidates)}
        return payload, 0
    # Rotate over current candidates; persistent missing-z symbols cannot starve
    # the rest of the universe. This is cadence metadata, not another price store.
    cursor = str(state.get("rescue_cursor") or "")
    ordered = sorted(candidates)
    ordered = [code for code in ordered if code > cursor] + [code for code in ordered if code <= cursor]
    selected = ordered[:call_slots * _BATCH_SIZE]
    state.update(rescue_next_at=monotonic() + _RESCUE_BACKOFF_SECONDS, rescue_cursor=selected[-1],
                 rescue_backoff_seconds=_RESCUE_BACKOFF_SECONDS)
    batch_diagnostics: dict[str, object] = {}
    rescued_messages, failed, calls = _fetch_messages(
        selected, market, budget, diagnostics=batch_diagnostics, phase="rescue", deadline=rescue_deadline,
    )
    accepted = {}
    with exchange_calendar_read_scope():
        for message in rescued_messages:
            code = str(message.get("c") or "")
            if code not in selected:
                continue
            row = _classify_message(message, market)  # Only validated actual trade; no cache price.
            original = candidates[code]
            if (row is None or row.get("trade_date") != today or row.get("price_source") not in {"z", "trade.z"}
                or not row.get("has_actual_trade") or row["as_of"] < original["as_of"]
                or (as_int(row.get("cumulative_volume_lots")) or 0) < original["cumulative_volume_lots"]):
                continue
            previous = accepted.get(code)
            if previous is None or _snapshot_time(message) >= _snapshot_time(previous):
                accepted[code] = message
    blocked = bool(failed or batch_diagnostics.get("skipped_batch_count"))
    if blocked:
        wait = max(_RESCUE_BACKOFF_SECONDS, TWSE_MIS_PROVIDER_GUARD.snapshot().retry_after_seconds or 0)
        state.update(rescue_next_at=monotonic() + wait, rescue_backoff_seconds=wait)
        diagnostics["backoff_seconds"] = wait
    diagnostics.update(
        status="blocked" if blocked else "complete" if len(accepted) == len(selected) else "partial",
        selected_count=len(selected), resolved_count=len(accepted),
        unresolved_count=len(selected) - len(accepted),
        attempted_batch_count=calls, failed_batch_count=failed,
        skipped_batch_count=batch_diagnostics.get("skipped_batch_count", 0),
        batch_failures=batch_diagnostics.get("batch_failures", []),
    )
    attempted = sum(batch["requested"] for batch in batch_diagnostics.get("batches", []) if batch["attempted"])
    rescue.update(attempted_count=attempted, succeeded_count=len(accepted),
                  failed_count=attempted - len(accepted), skipped_count=len(candidates) - attempted)
    if len(candidates) > len(selected):
        rescue["skip_reasons"]["RESCUE_SKIPPED_SYMBOL_CAP"] = len(candidates) - len(selected)
    for batch in batch_diagnostics.get("batches", []):
        if not batch["attempted"]:
            key = f"RESCUE_SKIPPED_{(batch['error'] or 'unknown').upper()}"
            rescue["skip_reasons"][key] = rescue["skip_reasons"].get(key, 0) + batch["requested"]
    if evidence is not None:
        evidence.setdefault("batches", []).extend(batch_diagnostics.get("batches", []))
        evidence.setdefault("_event_delays", []).extend(batch_diagnostics.get("_event_delays", []))
    if accepted:
        refreshed = _build_payload(
            market, codes,
            [message for message in messages if str(message.get("c") or "") not in accepted]
            + list(accepted.values()),
            int(payload.get("failed_batch_count", 0)) + int(payload.get("skipped_batch_count", 0)),
            prior_states=prior_states,
            expected_trade_date=today,
        )
        if refreshed is not None:
            # Full acquisition diagnostics stay independent of the rescue pass.
            for key in ("attempted_batch_count", "failed_batch_count", "skipped_batch_count", "batch_failures", "elapsed_ms"):
                if key in payload:
                    refreshed[key] = payload[key]
            payload = refreshed
    payload["missing_z_rescue"] = diagnostics
    return payload, calls


def _finish_acquisition(evidence: dict, *, market: str, codes: list[str], payload: dict | None,
                        started: float, started_wall: datetime, timeout_seconds: float,
                        acquisition_id: str, error: str | None = None) -> dict:
    batches = evidence.get("batches", [])
    scan = [batch for batch in batches if batch["phase"] == "scan"]
    rows = (payload or {}).get("component_stock_rows", [])
    elapsed = max(0.0, monotonic() - started)
    finalization_started = monotonic()
    receipt = BreadthAcquisitionEvidence(
        acquisition_id=acquisition_id, market=market,
        source="twse_mis_tpex_live_breadth" if market == "TPEX" else "twse_mis_live_breadth",
        trade_date=(payload or {}).get("trade_date") or started_wall.date(),
        session=(payload or {}).get("market_session") or taiwan_breadth_market_session(started_wall),
        started_at=started_wall, finished_at=datetime.now(TAIPEI_TZ),
        universe_count=len(codes), requested_symbol_count=sum(b["requested"] for b in scan if b["attempted"]),
        returned_row_count=sum(b["returned"] for b in scan), eligible_stock_row_count=len(rows),
        actual_trade_price_count=sum(bool(row.get("has_actual_trade")) for row in rows),
        count_ratios={key: value / len(codes) if codes else 0.0 for key, value in {
            "requested": sum(b["requested"] for b in scan if b["attempted"]),
            "observed": len(rows), "actual_price": sum(bool(row.get("has_actual_trade")) for row in rows),
            "missing_z": sum(b["missing_z"] for b in scan),
            "verified_no_trade": (payload or {}).get("coverage_reason_counts", {}).get("valid_no_trade", 0),
        }.items()},
        missing_z_count=sum(b["missing_z"] for b in scan),
        verified_no_trade_count=(payload or {}).get("coverage_reason_counts", {}).get("valid_no_trade", 0),
        batch_count=len(batches), batches=batches,
        scan_start_code=evidence.get("scan_start_code"),
        scan_next_code=evidence.get("scan_next_code"),
        batch_duration_ms=distribution([b["duration_ms"] for b in batches if b["attempted"]]),
        event_to_receipt_seconds=distribution(evidence.get("_event_delays", [])),
        budget_total_seconds=timeout_seconds, budget_elapsed_seconds=elapsed,
        budget_remaining_seconds=max(0.0, timeout_seconds - elapsed),
        scan_budget_seconds=timeout_seconds, rescue_max_budget_seconds=evidence.get("rescue_max_budget_seconds", 0),
        total_hard_deadline_seconds=None,
        finalization_allowance_seconds=_FINALIZATION_ALLOWANCE_SECONDS,
        total_ceiling_seconds=timeout_seconds + _FINALIZATION_ALLOWANCE_SECONDS,
        timing_policy="bounded_io_cooperative_finalization",
        phase_seconds=evidence.get("phase_seconds", {}),
        deadline_exceeded=elapsed > timeout_seconds,
        rescue=evidence.get("rescue", dict(candidate_count=0, attempted_count=0, succeeded_count=0,
                                           failed_count=0, skipped_count=0, skip_reasons={})), error=error,
    ).model_dump(mode="json")
    # Include schema validation/serialization in the measured receipt, not just
    # the timestamp before it. Cache/result return overhead remains explicit.
    elapsed = max(0.0, monotonic() - started)
    receipt["phase_seconds"]["receipt_finalization"] = monotonic() - finalization_started
    receipt.update(total_elapsed_seconds=elapsed, budget_elapsed_seconds=elapsed,
                   budget_remaining_seconds=max(0.0, timeout_seconds - elapsed),
                   scan_deadline_exceeded=elapsed > timeout_seconds,
                   deadline_exceeded=elapsed > timeout_seconds + _FINALIZATION_ALLOWANCE_SECONDS,
                   finished_at=datetime.now(TAIPEI_TZ).isoformat())
    return receipt


def read_twse_mis_current_breadth(
    scope: str,
    timeout_seconds: int,
    *,
    universe_reader: UniverseReader,
    prior_states: dict[str, dict] | None = None,
) -> CurrentMarketProviderPayload:
    market = str(scope or "").strip().upper()
    if market not in {"TWSE", "TPEX"}:
        return CurrentMarketProviderPayload(
            payload=None,
            status="failed",
            url=twse_mis.STOCK_INFO_URL,
            error=f"unsupported Taiwan breadth venue: {market}",
            external_calls=0,
        )
    cached = _CACHE.get(market)
    if cached and monotonic() < float(cached.get("expires_at", 0)):
        payload = cached.get("payload")
        return CurrentMarketProviderPayload(
            payload=payload if isinstance(payload, dict) else None,
            status="cached" if isinstance(payload, dict) else "missing",
            url=twse_mis.STOCK_INFO_URL,
            external_calls=0,
            **cached.get("provider_health", {}),
        )
    with _REFRESH_LOCKS[market]:
        cached = _CACHE.get(market)
        if cached and monotonic() < float(cached.get("expires_at", 0)):
            payload = cached.get("payload")
            return CurrentMarketProviderPayload(
                payload=payload if isinstance(payload, dict) else None,
                status="cached" if isinstance(payload, dict) else "missing",
                url=twse_mis.STOCK_INFO_URL,
                external_calls=0,
                **cached.get("provider_health", {}),
            )
        decision = TWSE_MIS_PROVIDER_GUARD.before_request()
        if not decision.allowed:
            stale = _stale(market, circuit_open=True)
            blocked_evidence = _finish_acquisition(
                {}, market=market, codes=[], payload=None, started=monotonic(),
                started_wall=datetime.now(TAIPEI_TZ), timeout_seconds=timeout_seconds,
                acquisition_id=uuid4().hex, error="PROVIDER_GUARD_BLOCKED")
            return CurrentMarketProviderPayload(
                payload=stale,
                status="stale" if stale else "failed",
                url=twse_mis.STOCK_INFO_URL,
                status_code=429 if decision.status == "rate_limited" else None,
                error=None if stale else decision.detail_code or "PROVIDER_GUARD_BLOCKED",
                operational_status=(
                    OperationalStatus.RATE_LIMITED
                    if decision.status == "rate_limited"
                    else OperationalStatus.UNAVAILABLE
                ),
                detail_code=decision.detail_code,
                retry_after_seconds=decision.retry_after_seconds,
                cooldown_until=decision.cooldown_until,
                external_calls=0,
                diagnostics={"acquisition_diagnostics": blocked_evidence},
            )
        initial_attempt = decision.attempt
        if initial_attempt is None:
            raise RuntimeError("TWSE MIS guard allowed a request without an attempt token")
        external_calls = 0
        provider_io_started = False
        batch_diagnostics: dict[str, object] = {}
        started_at = monotonic()
        started_wall = datetime.now(TAIPEI_TZ)
        acquisition_id = uuid4().hex
        codes = []
        evidence = {}
        try:
            preparation_started = monotonic()
            codes = list(dict.fromkeys(universe_reader(market)))
            minimum = 500 if market == "TWSE" else 250
            if len(codes) < minimum:
                raise ValueError(
                    f"registered {market} stock universe is too small: {len(codes)}"
                )
            if len(codes) > _MAX_CODES:
                raise ValueError(
                    f"registered {market} stock universe exceeds {_MAX_CODES} codes"
                )
            # Scheduling metadata belongs to the existing provider cache. It
            # changes request order only; old rows never count as new coverage.
            next_code = (_CACHE.get(market) or {}).get("scan_next_code")
            if next_code in codes:
                offset = codes.index(next_code)
                codes = codes[offset:] + codes[:offset]
            # Retry skipped/failed members first; only request ordering crosses scans.
            # The fresh payload is always built from this invocation's own receipts.
            pending = (_CACHE.get(market) or {}).get("unreceived_codes", ())
            if pending:
                codes = [code for code in codes if code in pending] + [code for code in codes if code not in pending]
            evidence["phase_seconds"] = {"preparation": monotonic() - preparation_started}
            scan_started = monotonic()
            messages, failed_batches, external_calls = _fetch_messages(
                codes,
                market,
                max(0.0, timeout_seconds - (monotonic() - started_at)),
                initial_decision=decision, diagnostics=batch_diagnostics,
                deadline=started_at + timeout_seconds,
            )
            evidence["phase_seconds"]["scan"] = monotonic() - scan_started
            received_codes = {str(message.get("c")) for message in messages}
            _CACHE.setdefault(market, {}).update(scan_next_code=batch_diagnostics.get("scan_next_code"),
                                                  unreceived_codes=set(codes) - received_codes)
            evidence["batches"] = batch_diagnostics.pop("batches", [])
            evidence["_event_delays"] = batch_diagnostics.pop("_event_delays", [])
            evidence.update({key: batch_diagnostics.get(key)
                             for key in ("scan_start_code", "scan_next_code")})
            provider_io_started = True
            incomplete_batches = failed_batches + int(batch_diagnostics.get("skipped_batch_count", 0))
            build_started = monotonic()
            payload = _build_payload(
                market, codes, messages, incomplete_batches, prior_states=prior_states,
                expected_trade_date=started_wall.date(),
            )
            evidence["phase_seconds"]["payload_build"] = monotonic() - build_started
            if payload is None:
                raise ValueError("TWSE MIS breadth returned no canonical candidate")
            payload.update(batch_diagnostics, failed_batch_count=failed_batches)
            rescue_started = monotonic()
            payload, rescue_calls = _rescue_missing_z(
                market, codes, messages, payload, prior_states=prior_states,
                remaining_seconds=timeout_seconds - (monotonic() - started_at),
                evidence=evidence,
            )
            evidence["phase_seconds"]["rescue"] = monotonic() - rescue_started
            external_calls += rescue_calls
            payload["acquisition_diagnostics"] = _finish_acquisition(
                evidence, market=market, codes=codes, payload=payload, started=started_at,
                started_wall=started_wall, timeout_seconds=timeout_seconds,
                acquisition_id=acquisition_id)
            guard = TWSE_MIS_PROVIDER_GUARD.snapshot()
            rescue_failed = bool((payload.get("missing_z_rescue") or {}).get("failed_batch_count"))
            finalization_overrun = payload["acquisition_diagnostics"]["deadline_exceeded"]
            if finalization_overrun:
                payload.update(status="partial", decision_usable=False)
                payload.setdefault("warnings", []).append("TWSE_MIS_FINALIZATION_CEILING_EXCEEDED")
            result = CurrentMarketProviderPayload(
                payload=payload,
                status="available" if incomplete_batches == 0 and not finalization_overrun else "partial",
                url=twse_mis.STOCK_INFO_URL,
                status_code=429 if guard.status == "rate_limited" else 200,
                operational_status=(
                    OperationalStatus.RATE_LIMITED
                    if guard.status == "rate_limited"
                    else OperationalStatus.HEALTHY
                    if incomplete_batches == 0 and guard.allowed and not rescue_failed and not finalization_overrun
                    else OperationalStatus.DEGRADED
                ),
                detail_code=(
                    guard.detail_code
                    if not guard.allowed
                    else "TWSE_MIS_FINALIZATION_CEILING_EXCEEDED"
                    if finalization_overrun
                    else "TWSE_MIS_BREADTH_RESCUE_FAILED"
                    if rescue_failed
                    else "TWSE_MIS_BREADTH_AVAILABLE"
                    if incomplete_batches == 0
                    else "TWSE_MIS_BREADTH_PARTIAL"
                ),
                retry_after_seconds=(
                    guard.retry_after_seconds if not guard.allowed else None
                ),
                cooldown_until=(guard.cooldown_until if not guard.allowed else None),
                external_calls=external_calls,
            )
            _cache(market, payload, provider_result=result, scan_started_at=started_at)
            return result
        except Exception as exc:
            # Rows belong to the latest attempt, not the last successful batch.
            _STOCK_ROWS[market] = []
            status_code, headers = response_failure_metadata(exc)
            guard = (
                TWSE_MIS_PROVIDER_GUARD.snapshot()
                if provider_io_started
                else TWSE_MIS_PROVIDER_GUARD.cancel_attempt(initial_attempt)
            )
            stale = _stale(
                market,
                circuit_open=not TWSE_MIS_PROVIDER_GUARD.snapshot().allowed,
            )
            batch_diagnostics["acquisition_diagnostics"] = _finish_acquisition(
                evidence, market=market, codes=codes if len(codes) <= _MAX_CODES else [], payload=None,
                started=started_at, started_wall=started_wall, timeout_seconds=timeout_seconds,
                acquisition_id=acquisition_id, error=type(exc).__name__)
            return CurrentMarketProviderPayload(
                payload=stale,
                status="stale" if stale else "failed",
                url=twse_mis.STOCK_INFO_URL,
                status_code=429 if guard.status == "rate_limited" else status_code,
                error=None if stale else f"{type(exc).__name__}: {exc}",
                operational_status=(
                    OperationalStatus.RATE_LIMITED
                    if status_code == 429 or guard.status == "rate_limited"
                    else OperationalStatus.FAILED
                ),
                detail_code=guard.detail_code,
                retry_after_seconds=guard.retry_after_seconds,
                cooldown_until=guard.cooldown_until,
                external_calls=external_calls,
                diagnostics=batch_diagnostics,
            )


def get_cached_current_breadth_stock_rows(
    market: str | None = None,
) -> list[dict[str, object]]:
    markets = [str(market).strip().upper()] if market else ["TWSE", "TPEX"]
    return [
        dict(row)
        for venue in markets
        for row in _STOCK_ROWS.get(venue, [])
    ]


def reset_twse_mis_current_breadth_provider() -> None:
    reset_io_slots()
    _CACHE.clear()
    _LAST_GOOD.clear()
    _STOCK_ROWS.clear()
    TWSE_MIS_PROVIDER_GUARD.reset()


__all__ = [
    "get_cached_current_breadth_stock_rows",
    "read_twse_mis_current_breadth",
    "reset_twse_mis_current_breadth_provider",
]
