"""Bounded internal MIS acquisition evidence, persisted in the existing receipt.

No market readiness/freshness policy lives here. Original-message examples are
field/size limited; the digest covers the returned original messages, not HTTP bytes.
"""
from __future__ import annotations

from concurrent.futures import Future, wait
from hashlib import sha256
import json
import math
from threading import Condition, Lock
from time import monotonic
from typing import Callable

from app.runtime_admission import AdmissionCommitted, OwnedWorkThread as Thread

EXAMPLE_FIELDS = ("c", "d", "t", "z", "v", "tv", "ts", "pz", "ps", "o", "h", "l", "y")
_IO_LOCK = Lock()
_SLOT_CHANGED = Condition(_IO_LOCK)
_IN_FLIGHT: dict[str, Future] = {}
# Admission metadata only, sharing the existing venue slot. A denied interactive
# caller gets one short handoff window; repeated denials cannot extend it.
_INTERACTIVE_HANDOFF: dict[str, tuple[Future, float]] = {}
_HANDOFF_SECONDS = 2.0


class AcquisitionInFlight(RuntimeError):
    """An earlier timed-out transport still owns the single IO slot."""


class AcquisitionDeadlineExceeded(TimeoutError):
    """Caller budget expired; this does not establish a socket timeout."""

    def __init__(self, message: str, *, future: Future | None = None):
        super().__init__(message)
        self._future = future

    def resume(self, seconds: float):
        """Continue this caller's wait only; never start or release an IO slot."""
        if self._future is None or not math.isfinite(seconds) or seconds <= 0:
            raise self
        with _SLOT_CHANGED:
            self._future.caller_wait_expired = False
        completed, _ = wait((self._future,), timeout=seconds)
        if not completed:
            with _SLOT_CHANGED:
                self._future.caller_wait_expired = True
                _SLOT_CHANGED.notify_all()
            raise self
        return self._future.result()


def reset_io_slots() -> None:
    """Test/reset seam: never detach an active worker and allow another to spawn."""
    with _IO_LOCK:
        if any(not future.done() for future in _IN_FLIGHT.values()):
            raise AcquisitionInFlight("TWSE_MIS_TRANSPORT_RESET_REQUIRES_IDLE")
        _IN_FLIGHT.clear()
        _INTERACTIVE_HANDOFF.clear()


def close_after_venue_transport(exchange: str, close: Callable[[], None]) -> None:
    """A timed-out socket may still be using the scan's HTTP connection pool."""
    with _IO_LOCK:
        future = _IN_FLIGHT.get(exchange)
    if future is None:
        close()
    else:
        future.add_done_callback(lambda _: close())


def bounded_fetch(fetch: Callable, seconds: float, *args, interactive: bool = False,
                  scan_remaining: float | None = None, admission_evidence: dict | None = None,
                  guard_after_wait: Callable | None = None,
                  **kwargs):
    """Bound caller wait even when requests' socket timeout is not a wall deadline.

One daemon IO slot per venue (at most two), no queue/retries. A late response cannot mutate the provider
cache or guard: only the waiting acquisition thread does that. A stuck transport
blocks subsequent IO until completion instead of accumulating background workers.
    """
    venue = kwargs.get("exchange")
    if venue not in {"tse", "otc"}:
        raise ValueError("MIS breadth transport requires an explicit venue")
    started = monotonic()
    deadline = started + seconds
    scan_deadline = None if scan_remaining is None else started + scan_remaining
    if not math.isfinite(seconds) or seconds <= 0:
        raise AcquisitionDeadlineExceeded("TWSE_MIS_ACQUISITION_DEADLINE")
    with _SLOT_CHANGED:
        entered = monotonic()
        while True:
            previous = _IN_FLIGHT.get(venue)
            handoff = _INTERACTIVE_HANDOFF.get(venue)
            now = monotonic()
            occupied = previous is not None and not previous.done()
            reserved = handoff is not None and not interactive and now < handoff[1]
            if not occupied and not reserved:
                if scan_deadline is not None and now >= scan_deadline:
                    raise AcquisitionInFlight("TWSE_MIS_SLOT_WAIT_BUDGET_EXHAUSTED")
                break
            if interactive and occupied and (handoff is None or handoff[0] is not previous):
                _INTERACTIVE_HANDOFF[venue] = (previous, float("inf"))
            if admission_evidence is not None:
                admission_evidence["slot_owner"] = getattr(previous, "transport_owner", None)
                admission_evidence["slot_prior_wait_expired"] = getattr(previous, "caller_wait_expired", False)
                admission_evidence["slot_wait_seconds"] = now - entered
            if scan_deadline is not None and now >= scan_deadline:
                raise AcquisitionInFlight("TWSE_MIS_SLOT_WAIT_BUDGET_EXHAUSTED")
            if scan_deadline is None or (
                not interactive and occupied and getattr(previous, "caller_wait_expired", False)
            ):
                raise AcquisitionInFlight("TWSE_MIS_PREVIOUS_TRANSPORT_IN_FLIGHT" if occupied
                                          else "TWSE_MIS_INTERACTIVE_HANDOFF")
            until = scan_deadline if occupied else min(scan_deadline, handoff[1])
            _SLOT_CHANGED.wait(until - now)
        _INTERACTIVE_HANDOFF.pop(venue, None)
        if admission_evidence is not None:
            admission_evidence["slot_wait_seconds"] = now - entered
            # The already-admitted half-open probe owns its probe token. Only
            # a new provider cooldown invalidates admission while waiting.
            if admission_evidence.get("slot_owner") and guard_after_wait and guard_after_wait().retry_after_seconds:
                raise AcquisitionInFlight("TWSE_MIS_PROVIDER_GUARD_AFTER_SLOT_WAIT")
        if scan_deadline is not None:
            deadline = min(scan_deadline, now + seconds)
        future = Future()
        future.transport_owner = getattr(fetch, "__qualname__", type(fetch).__name__)
        future.caller_wait_expired = False
        _IN_FLIGHT[venue] = future

        def run():
            try:
                result = fetch(*args, **kwargs)
            except BaseException as exc:
                result, error = None, exc
            else:
                error = None
            # Publish completion and the handoff deadline atomically. Never
            # detach a live worker merely because a caller deadline expired.
            with _IO_LOCK:
                if (_INTERACTIVE_HANDOFF.get(venue) or (None,))[0] is future:
                    _INTERACTIVE_HANDOFF[venue] = (future, monotonic() + _HANDOFF_SECONDS)
                if error is None:
                    future.set_result(result)
                else:
                    future.set_exception(error)
                _SLOT_CHANGED.notify_all()

        try:
            # The runtime must retain timed-out IO through actual completion.
            # A caller deadline is not evidence that the worker has stopped.
            Thread(target=run, name=f"twse-mis-breadth-{venue}-io", daemon=True).start()
        except AdmissionCommitted as exc:
            # This rejection is before native Thread.start. Other start errors
            # have unknown delivery: retain the slot until run() resolves it.
            _IN_FLIGHT.pop(venue, None)
            raise AcquisitionInFlight("TWSE_MIS_RUNTIME_ADMISSION_PAUSED") from exc
    completed, _ = wait((future,), timeout=max(0.0, deadline - monotonic()))
    if not completed:
        with _SLOT_CHANGED:
            future.caller_wait_expired = True
            _SLOT_CHANGED.notify_all()
        raise AcquisitionDeadlineExceeded("TWSE_MIS_ACQUISITION_DEADLINE", future=future)
    # Resolve outside the wait: Future.result also raises the worker's own
    # TimeoutError, which must not be relabeled as caller budget exhaustion.
    return future.result()


def original_message_evidence(messages: list[dict], missing: list[dict]) -> dict:
    return {
        "message_digest_sha256": sha256(json.dumps(messages, sort_keys=True, default=str,
                                                   separators=(",", ":")).encode()).hexdigest(),
        "digest_basis": "parsed_original_messages_before_classification",
        "missing_examples": [
            {key: str(message[key])[:96] for key in EXAMPLE_FIELDS if key in message}
            for message in missing[:3]
        ],
    }


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {"count": len(values), "min": min(values, default=None),
            "max": max(values, default=None),
            "p50": ordered[(len(ordered) - 1) // 2] if ordered else None,
            "p95": ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)] if ordered else None}
