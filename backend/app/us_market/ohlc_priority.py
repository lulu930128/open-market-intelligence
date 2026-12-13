from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Callable, Iterable

from app.utils.owner_checkpoint import OwnerWork, OwnerOutcomeUnknown

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import PortfolioHolding, USDailyPrice, USStockMaster, USWatchlistGroup, USWatchlistItem
from app.db.session import SessionLocal
from app.portfolio.service import normalize_market
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.daily_rollout import build_us_daily_operation_rollout_state
from app.us_market.daily_market_state import expected_us_completed_daily_state
from app.us_market.market_data.descriptors import US_DAILY_PROVIDER_DESCRIPTORS
from app.us_market.symbols import normalize_us_symbol


PRIORITY_US_INDEX_SYMBOLS = (
    "^GSPC",
    "^DJI",
    "^IXIC",
    "^SOX",
    "^NDX",
    "^VIX",
)


@dataclass(frozen=True, slots=True)
class USPriorityDailyResearchContract:
    """Executable coverage intent for the bounded US priority universe."""

    dataset_id: str = "us.daily.ohlcv.priority_research"
    timeframe: str = "daily"
    minimum_bar_count: int = 260


PRIORITY_DAILY_RESEARCH_CONTRACT = USPriorityDailyResearchContract()
ProgressCallback = Callable[[int | None, int | None, str | None], None]
SessionFactory = Callable[[], Session]
PlatformFactory = Callable[[Session], USDailyOhlcvPlatform]


def list_us_priority_ohlc_symbols(db: Session) -> tuple[str, ...]:
    ordered: dict[str, None] = dict.fromkeys(list_us_priority_ohlc_critical_symbols(db))

    watchlist_rows = (
        db.query(USWatchlistItem.symbol)
        .join(
            USWatchlistGroup,
            USWatchlistGroup.id == USWatchlistItem.group_id,
        )
        .filter(USWatchlistItem.enabled.is_(True))
        .filter(USWatchlistGroup.is_active.is_(True))
        .order_by(USWatchlistItem.priority.asc(), USWatchlistItem.symbol.asc())
        .all()
    )
    for row in watchlist_rows:
        symbol = normalize_us_symbol(row.symbol)
        if symbol:
            ordered[symbol] = None

    return tuple(ordered)


def list_us_priority_ohlc_critical_symbols(db: Session) -> tuple[str, ...]:
    """Return the priority targets that must be audited on every scheduler run."""

    ordered: dict[str, None] = {
        normalize_us_symbol(symbol): None for symbol in PRIORITY_US_INDEX_SYMBOLS
    }
    holding_rows = (
        db.query(PortfolioHolding.symbol)
        .filter(func.lower(func.trim(PortfolioHolding.market)) == normalize_market("US"))
        .filter(PortfolioHolding.is_active.is_(True))
        .order_by(PortfolioHolding.symbol.asc())
        .all()
    )
    for row in holding_rows:
        symbol = normalize_us_symbol(row.symbol)
        if symbol:
            ordered[symbol] = None
    return tuple(ordered)


def _daily_revisions(db, symbols, basis, bars):
    rows = (db.query(USDailyPrice.symbol, func.count(USDailyPrice.id), func.max(USDailyPrice.updated_at))
            .filter(USDailyPrice.symbol.in_(symbols),
                    USDailyPrice.trade_date.between(basis - timedelta(days=max(14, bars * 3)), basis))
            .group_by(USDailyPrice.symbol))
    return {symbol: [count, updated.isoformat() if updated else None] for symbol, count, updated in rows}


def _priority_inputs(db, *, symbols, critical, required, basis, bars, at):
    """Bind a full scheduled audit to exactly its visible data and loaded code."""
    import sys

    from app.config import settings
    from app.market.exchange_calendar_cache import exchange_calendar_read_scope
    from app.research.trade_proposal import content_hash
    from app.us_market.corporate_action_history import market_interval_proofs
    from app.us_market.daily_price_repository import USDailyBarRepository
    from app.us_market.ohlc_continuity import required_dates, us_trading_dates_between
    from app.us_market.trading_calendar import us_session_close_time

    release = sys.modules.get("_omi_owned_release")
    if (db.get_bind().dialect.name != "postgresql" or not getattr(release, "verified", False)
            or not settings.postgres_publication_id):
        return None
    equities = set(symbols).difference(PRIORITY_US_INDEX_SYMBOLS)
    lower = basis - timedelta(days=max(14, bars * 3))
    with exchange_calendar_read_scope():
        dates = required_dates(basis, bars)
        calendar = [[str(day), str(us_session_close_time(day))] for day in us_trading_dates_between(lower, basis)]
    proofs = market_interval_proofs(db, symbols=equities, start=dates[0], end=basis, cutoff=at)
    if set(proofs) != equities:
        return None  # Never bypass the batch owner's action coverage repair.
    directory = db.query(USStockMaster.symbol, USStockMaster.exchange, USStockMaster.is_etf,
                         USStockMaster.is_active, USStockMaster.listing_source).filter(
        USStockMaster.symbol.in_(equities)).order_by(USStockMaster.symbol)
    candidates = USDailyBarRepository(db).priority_revision(
        symbols=symbols, start=lower, end=basis, available_at=at)
    if not candidates:
        return None
    return content_hash([
        "us.priority.inputs.v1", str(settings.postgres_publication_id), release.release_id,
        repr(PRIORITY_DAILY_RESEARCH_CONTRACT), str(basis), bars, list(symbols), list(critical),
        list(required), calendar, [list(row) for row in directory], candidates, proofs,
    ])


def _verified_priority_result(db, *, reference, revision, symbols, basis, bars, at):
    """Revalidate short histories separately, including possible older ticker reuse."""
    if not revision or not reference:
        return None
    prior = reference.get("pass_audit") or {}
    checks = prior.get("checks") or {}
    short = reference.get("history_boundaries") or []
    verified = {s for s, ok in checks.items() if ok is True}
    if (prior.get("input_revision") != revision or set(checks) != set(symbols)
            or reference.get("error_count") != 0 or reference.get("continuation_required") is not False
            or reference.get("checked_count") != len(symbols) or reference.get("unscanned_count") != 0
            or reference.get("expected_trade_date") != str(basis)
            or reference.get("status") != ("partial" if short else "completed")
            or prior.get("satisfied_count") != len(verified)
            or reference.get("unresolved_count") != len(short)
            or set(symbols) - verified != {b["symbol"] for b in short}):
        return None
    for boundary in short:
        read = USDailyOhlcvPlatform(db).read(
            symbol=boundary["symbol"], bars=bars, to_date=basis, now=at)
        if (not read.temporal_postcondition_satisfied
                or read.projection.get("history_boundary") != boundary):
            return None
    return {**reference, "repaired_count": 0, "external_call_count": 0,
            "external_call_budget_used": 0, "provider_call_count": 0,
            "checked_at": at, "revision_verified_count": len(verified),
            "boundary_reread_count": len(short),
            "message": ("Revalidated the priority daily audit. The first-trade boundaries still limit history."
                        if short else "Revalidated the complete priority daily audit.")}


def reconcile_us_priority_ohlc(
    *,
    max_runtime_seconds: int | None = None,
    max_symbols: int = 20,
    max_external_calls: int = 20,
    max_provider_attempts: int = 2,
    cursor_symbol: str | None = None,
    to_date: date | None = None,
    requested_at: datetime | None = None,
    progress_callback: ProgressCallback | None = None,
    session_factory: SessionFactory | None = None,
    platform_factory: PlatformFactory | None = None,
    repair: bool = True,
    required_symbols: Iterable[str] | None = None,
    required_only: bool = False,
    continuation_remaining_count: int | None = None,
    continuation=None,
    resume_state=None,
    batch_research_history: bool = False,
    previous_pass: dict | None = None,
    scheduled_validation: bool = False,
    reference_result: dict | None = None,
) -> dict:
    """Run a bounded priority read and optional explicit Shared-platform repair."""

    if max_runtime_seconds is not None and max_runtime_seconds <= 0:
        raise ValueError("max_runtime_seconds must be greater than 0.")
    if max_symbols <= 0:
        raise ValueError("max_symbols must be greater than 0.")
    if max_external_calls <= 0:
        raise ValueError("max_external_calls must be greater than 0.")
    if max_provider_attempts <= 0:
        raise ValueError("max_provider_attempts must be positive.")
    if continuation_remaining_count is not None and continuation_remaining_count < 1:
        raise ValueError("continuation_remaining_count must be positive.")

    decision_time = requested_at or datetime.now(timezone.utc)
    expected_date = to_date or expected_us_completed_daily_state(now=decision_time).expected_trade_date

    resolved_session_factory = session_factory or SessionLocal
    universe_db = resolved_session_factory()
    try:
        base_universe_symbols = () if required_only else list_us_priority_ohlc_symbols(universe_db)
        normalized_required_symbols = tuple(
            dict.fromkeys(
                symbol
                for raw_symbol in required_symbols or ()
                if (symbol := normalize_us_symbol(raw_symbol))
            )
        )
        if required_only and not normalized_required_symbols:
            raise ValueError("US_PRIORITY_EXACT_SCOPE_EMPTY")
        universe_symbols = tuple(
            dict.fromkeys((*base_universe_symbols, *normalized_required_symbols))
        )
        inactive = set()
        if expected_date == expected_us_completed_daily_state(now=decision_time).expected_trade_date:
            inactive = {s for s, in universe_db.query(USStockMaster.symbol).filter(
                USStockMaster.symbol.in_(universe_symbols), USStockMaster.is_active.is_(False),
                USStockMaster.listing_source == "nasdaq_trader",
                USStockMaster.updated_at <= decision_time.astimezone(timezone.utc))}
            # A newly verified delisting changes eligibility for the next pass.
            # Keep already reserved members in this dated ledger, including its
            # counters and cursor. The OwnerWork identity still detects other drift.
            reserved_members = set(resume_state["identity"]["universe"]) if resume_state else set()
            universe_symbols = tuple(s for s in universe_symbols if s not in inactive or s in reserved_members)
        base_critical_symbols = () if required_only else list_us_priority_ohlc_critical_symbols(universe_db)
        critical_symbols = tuple(
            symbol
            for symbol in dict.fromkeys(
                (*base_critical_symbols, *normalized_required_symbols)
            )
            if symbol in universe_symbols
        )
    finally:
        universe_db.close()
    rotatable_symbols = tuple(
        symbol for symbol in universe_symbols if symbol not in critical_symbols
    )
    # When the critical prefix fills the entire bound, a durable cursor must
    # also rotate that prefix; otherwise later critical/watchlist targets starve.
    pinned_symbols = critical_symbols
    if len(critical_symbols) >= max_symbols:
        pinned_symbols = ()
        rotatable_symbols = critical_symbols + rotatable_symbols
    elif continuation_remaining_count is not None and cursor_symbol in rotatable_symbols:
        # The saved suffix belongs to the same dated pass. Its prefix was
        # already audited. A new pass starts with the critical symbols again.
        pinned_symbols = ()
    normalized_cursor = normalize_us_symbol(cursor_symbol)
    if normalized_cursor and normalized_cursor in rotatable_symbols:
        cursor_index = rotatable_symbols.index(normalized_cursor)
        rotated_symbols = (
            rotatable_symbols[cursor_index + 1 :]
            + rotatable_symbols[: cursor_index + 1]
        )
    else:
        rotated_symbols = rotatable_symbols
    remaining = min(continuation_remaining_count or len(rotatable_symbols), len(rotatable_symbols))
    rotated_symbols = rotated_symbols[:remaining]
    symbols = pinned_symbols + rotated_symbols
    run_symbols = symbols[:max_symbols]
    from app.config import settings
    batch_research_history = bool(batch_research_history and repair and settings.alpaca_api_key_id
                                  and settings.alpaca_api_secret_key and platform_factory is None)
    if resume_state and len(resume_state["identity"]["options"]) == 5:
        batch_research_history = False  # Finish the originally reserved legacy pass.
    bars_needed = PRIORITY_DAILY_RESEARCH_CONTRACT.minimum_bar_count
    if batch_research_history:
        from app.us_market.observation_research import history_requirement
        bars_needed = max(bars_needed, history_requirement())
    identity = dict(contract=repr(PRIORITY_DAILY_RESEARCH_CONTRACT), date=expected_date.isoformat(),
        release=expected_us_completed_daily_state(now=decision_time).expected_trade_date.isoformat(),
        universe=list(universe_symbols),
        budget=dict(symbols=max_symbols, calls=max_external_calls, runtime=max_runtime_seconds,
                    attempts=max_external_calls if batch_research_history else max_provider_attempts),
        options=[list(critical_symbols), list(normalized_required_symbols), normalized_cursor,
                 continuation_remaining_count, repair])
    if batch_research_history:
        identity["options"].append({"batch_research_history": bars_needed})
    # Only full, scheduled, post-release passes can reuse prior work. Never
    # shortcut an explicit operation, an interrupted ledger or a dated shard.
    audit_start = monotonic()
    revision = None
    if (scheduled_validation and batch_research_history and not required_only
            and not resume_state and not previous_pass and continuation_remaining_count is None
            and len(run_symbols) == len(universe_symbols) and universe_symbols
            and identity["date"] == identity["release"]):
        inputs = dict(symbols=universe_symbols, critical=critical_symbols,
                      required=normalized_required_symbols, basis=expected_date, bars=bars_needed)
        with resolved_session_factory() as audit_db:
            revision = _priority_inputs(audit_db, **inputs, at=decision_time)
            verified = _verified_priority_result(audit_db, reference=reference_result, revision=revision,
                symbols=universe_symbols, basis=expected_date, bars=bars_needed, at=decision_time)
        if verified:
            if progress_callback:
                progress_callback(len(universe_symbols), len(universe_symbols), verified["message"])
            return {**verified, "runtime_seconds": round(monotonic() - audit_start, 3)}
    work = OwnerWork("us_priority_symbols", identity, list(run_symbols),
        continuation=continuation, resume_state=resume_state,
        context={"rotatable": list(rotatable_symbols), "remaining": remaining, "cursor": normalized_cursor or None,
                 "stopped_reason": "complete_scan"})
    run_symbols = tuple(work.state["items"])
    from app.us_market.market_data.descriptors import ALPACA_BATCH_DAILY_DESCRIPTOR
    equities = [s for s in run_symbols if s not in PRIORITY_US_INDEX_SYMBOLS and s not in inactive]
    from app.us_market.providers.alpaca import ALPACA_BAR_PAGE_SIZE
    # Fit the consumer warmup in one provider page per group. A large
    # watchlist can then checkpoint between groups and share worker time.
    width = min(ALPACA_BATCH_DAILY_DESCRIPTOR.max_symbols_per_call,
                max(1, ALPACA_BAR_PAGE_SIZE // bars_needed))
    groups = {equities[i]: equities[i:i + width] for i in range(0,len(equities),width)} if batch_research_history else {}
    tick = monotonic()
    outcomes = [row["outcome"] for row in work.state["results"]]
    unresolved = [row["unresolved"] for row in outcomes if row["unresolved"] is not None]
    errors = [row["error"] for row in outcomes if row["error"] is not None]
    unknown_usage = any(row["usage_unknown"] for row in outcomes)
    stopped_reason = work.state["context"]["stopped_reason"]
    last_processed_symbol = work.state["context"]["cursor"]
    work.notify("save")
    work.notify("checkpoint")
    for index, symbol in enumerate(run_symbols[len(work.state["results"]):], start=len(work.state["results"]) + 1):
        if unknown_usage:
            break
        if max_runtime_seconds is not None and work.state["elapsed"] + monotonic() - tick >= max_runtime_seconds:
            stopped_reason = "runtime_budget_exhausted"
            break
        if progress_callback is not None:
            progress_callback(index - 1, max(len(run_symbols), 1), f"Checking priority US OHLC {symbol}.")
        remaining_external_calls = max_external_calls - work.state["totals"]["calls"]
        reserved = min(max_provider_attempts, remaining_external_calls, len(US_DAILY_PROVIDER_DESCRIPTORS)) if repair and symbol not in inactive else 0
        if symbol in groups:
            reserved = remaining_external_calls
        # Reserve before opening the chart Session; never write the Job ledger
        # while an opaque Shared read/ensure scope still holds a transaction.
        work.begin(reserved)
        error = None
        unresolved_item = None
        history_satisfied = False
        repaired = False
        evidence_revision = None
        used = 0
        acquiring = False
        try:
            chart_db = resolved_session_factory()
        except Exception as exc:
            raise OwnerOutcomeUnknown("US_PRIORITY_SESSION_OPEN_UNKNOWN") from exc
        try:
            # The per-instrument fallback only acquires this frozen target. Its
            # local grant must not impose a canary size limit on the whole pass.
            platform = platform_factory(chart_db) if platform_factory else USDailyOhlcvPlatform(
                chart_db, rollout_state=build_us_daily_operation_rollout_state(
                    symbols=[symbol], max_symbols=1, changed_at=requested_at))
            depth = bars_needed if batch_research_history and symbol in equities else PRIORITY_DAILY_RESEARCH_CONTRACT.minimum_bar_count
            if symbol in groups and reserved:
                from app.us_market.history_platform import ensure_symbol_history
                acquiring = True
                batch = ensure_symbol_history(chart_db, symbols=groups[symbol], basis=expected_date, bars=depth,
                                              max_external_calls=reserved)
                used = batch["external_calls"]
                acquiring = False
            platform_result = platform.read(symbol=symbol,
                bars=depth, to_date=to_date,
                now=datetime.now(timezone.utc) if batch_research_history and symbol in equities else requested_at)
            history_satisfied = bool(platform_result.temporal_postcondition_satisfied
                and platform_result.coverage_postcondition_satisfied)
            if not history_satisfied and repair and reserved > 0 and not (batch_research_history and symbol in equities):
                acquiring = True
                platform_result = platform.ensure_history_coverage(symbol=symbol,
                    bars=PRIORITY_DAILY_RESEARCH_CONTRACT.minimum_bar_count,
                    to_date=to_date, now=requested_at, max_provider_calls=reserved)
                actual = (platform_result.result.acquisition.external_calls
                    if platform_result.result.acquisition is not None else None)
                if type(actual) is not int or not 0 <= actual <= reserved:
                    raise RuntimeError("US_PRIORITY_PROVIDER_USAGE_UNKNOWN")
                used = actual
                history_satisfied = bool(platform_result.temporal_postcondition_satisfied
                    and platform_result.coverage_postcondition_satisfied)
                repaired = history_satisfied
            elif not history_satisfied and repair and not reserved:
                stopped_reason = "external_call_budget_exhausted"
            if history_satisfied:
                evidence_revision = _daily_revisions(chart_db, (symbol,), expected_date, bars_needed).get(symbol, [0, None])
        except Exception as exc:
            try:
                chart_db.rollback()
            except Exception as rollback_exc:
                raise OwnerOutcomeUnknown("US_PRIORITY_ROLLBACK_UNKNOWN") from rollback_exc
            if isinstance(exc, SQLAlchemyError):
                raise OwnerOutcomeUnknown("US_PRIORITY_PERSISTENCE_UNKNOWN") from exc
            error = {"symbol": symbol, "error_type": type(exc).__name__, "message": str(exc)}
            errors.append(error)
            if acquiring:
                used = reserved  # Unknown consumption never refunds admission.
                unknown_usage = True
            stopped_reason = "provider_usage_unknown" if acquiring else "per_symbol_failure"
        finally:
            try:
                chart_db.close()
            except Exception as exc:
                raise OwnerOutcomeUnknown("US_PRIORITY_SESSION_CLOSE_UNKNOWN") from exc
        if error is None and not history_satisfied:
            boundary = platform_result.projection.get("history_boundary")
            unresolved_item = {"symbol": symbol,
                **({"history_boundary": boundary} if boundary else {}),
                "coverage_status": platform_result.projection.get("coverage_status"),
                "latest_trade_date": platform_result.projection.get("latest_trade_date"),
                "expected_trade_date": platform_result.projection.get("expected_trade_date"),
                "reason": ("inactive_official_listing" if symbol in inactive else
                           boundary["reason"] if boundary else
                           "shared_core_postcondition_unsatisfied" if repair else "repair_not_requested")}
            unresolved.append(unresolved_item)
            stopped_reason = "shared_core_postcondition_unsatisfied"
        rotated = symbol in rotatable_symbols
        if rotated:
            last_processed_symbol = symbol
        work.state["context"].update(cursor=last_processed_symbol, stopped_reason=stopped_reason)
        work.state["elapsed"] += monotonic() - tick
        tick = monotonic()
        work.finish(dict(checked=1, satisfied=int(history_satisfied), repaired=int(repaired),
                         calls=used, rotated=int(rotated)),
                    dict(error=error, unresolved=unresolved_item, usage_unknown=unknown_usage,
                         evidence_revision=evidence_revision))
        work.notify("save")
        work.notify("checkpoint")
        if progress_callback is not None:
            progress_callback(index, max(len(run_symbols), 1), f"Checked {index}/{len(run_symbols)} priority US symbols.")
    checked_count = work.state["totals"]["checked"]
    satisfied_count = work.state["totals"]["satisfied"]
    repaired_count = work.state["totals"]["repaired"]
    provider_call_count = work.state["totals"]["calls"]
    rotated_checked = work.state["totals"]["rotated"]

    if (
        stopped_reason in {"complete_scan", "shared_core_postcondition_unsatisfied"}
        and len(run_symbols) < len(symbols)
    ):
        stopped_reason = "symbol_budget_exhausted"
    from app.research.trade_proposal import content_hash
    audit_identity = content_hash([expected_date.isoformat(), list(universe_symbols), bars_needed])
    previous = previous_pass or {}
    checks = dict(previous.get("checks", {})) if previous.get("identity") == audit_identity else {}
    revisions = dict(previous.get("revisions", {})) if checks else {}
    for row in work.state["results"]:
        checks[row["item"]] = bool(row["delta"]["satisfied"])
        revisions[row["item"]] = row["outcome"].get("evidence_revision")
    if any(checks.values()):
        with resolved_session_factory() as audit_db:
            latest = _daily_revisions(audit_db, tuple(checks), expected_date, bars_needed)
        for symbol, satisfied in checks.items():
            if satisfied and revisions.get(symbol) != latest.get(symbol, [0, None]):
                checks[symbol] = False
    qualified = sum(checks.values())
    unavailable = [item["history_boundary"] for item in unresolved if item.get("history_boundary")]
    only_unavailable = bool(unavailable) and len(unavailable) == len(universe_symbols) - qualified and not errors
    status = "completed" if qualified == len(universe_symbols) and universe_symbols else "partial"
    # An acquisition or concurrent correction can change a row while the
    # canonical audit runs. Never seal a receipt over two different inputs.
    seal = {}
    if (revision and (status == "completed" or only_unavailable)
            and not errors and not unknown_usage and checked_count == len(universe_symbols)):
        with resolved_session_factory() as audit_db:
            if revision == _priority_inputs(audit_db, **inputs, at=datetime.now(timezone.utc)):
                seal = {"input_revision": revision, "canonical_checked_at": str(decision_time)}
    return {
        "status": status,
        "dataset_id": PRIORITY_DAILY_RESEARCH_CONTRACT.dataset_id,
        "scope": "indices+active_holdings+enabled_watchlist+required_consumers",
        "required_consumer_symbols": list(normalized_required_symbols),
        "critical_symbol_count": len(critical_symbols),
        "rotatable_symbol_count": len(rotatable_symbols),
        "contract": {
            **({"equity_consumer_bars": bars_needed} if batch_research_history else {}),
            "timeframe": PRIORITY_DAILY_RESEARCH_CONTRACT.timeframe,
            "bars": PRIORITY_DAILY_RESEARCH_CONTRACT.minimum_bar_count,
            "minimum_observation_count": (
                PRIORITY_DAILY_RESEARCH_CONTRACT.minimum_bar_count
            ),
            "continuity": "all completed US sessions from first available row",
            "history": (
                "provider-coherent completed-session Daily bars; requests below the "
                "minimum remain partial with explicit coverage limitations"
            ),
        },
        "universe_count": len(universe_symbols),
        "inactive_listing_symbols": sorted(inactive),
        "pass_audit": {**seal, "identity": audit_identity, "checks": checks, "revisions": revisions,
                       "basis": "per_symbol_canonical_read_at_audit",
                       "checked_count": len(checks), "satisfied_count": qualified},
        "expected_trade_date": expected_date.isoformat(),
        "run_target_count": len(run_symbols),
        "checked_count": checked_count,
        "satisfied_count": satisfied_count,
        "repair_available": not only_unavailable,
        "history_boundaries": unavailable,
        "repair_requested": repair,
        "repaired_count": repaired_count,
        "external_call_count": None if unknown_usage else provider_call_count,
        "external_call_budget_used": provider_call_count,
        "provider_call_count": None if unknown_usage else provider_call_count,
        "unresolved_count": len(universe_symbols) - qualified,
        "unscanned_count": len(universe_symbols) - len(checks),
        "continuation_remaining_count": max(remaining - rotated_checked, 0),
        "continuation_required": bool(
            repair and rotated_checked > 0 and remaining > rotated_checked
            # Known per-symbol gaps do not block the unscanned suffix. Unknown
            # provider consumption must retain its reservation and stop instead.
            and not unknown_usage
        ),
        "unresolved_sample": unresolved[:20],
        "error_count": len(errors),
        "errors": errors[:10],
        "stopped_reason": stopped_reason,
        "cursor_symbol": last_processed_symbol,
        "checked_at": datetime.now(timezone.utc),
        "runtime_seconds": round(work.state["elapsed"] + monotonic() - tick, 3),
        "message": (
            "Priority US OHLC cache-only continuity audit completed."
            if status == "completed"
            else "Priority US OHLC cache-only audit stopped at its runtime budget."
            if stopped_reason == "runtime_budget_exhausted"
            else "Priority US OHLC reconcile exhausted its symbol budget."
            if stopped_reason == "symbol_budget_exhausted"
            else "Priority US OHLC reconcile exhausted its external-call budget."
            if stopped_reason == "external_call_budget_exhausted"
            else "Verified available US history. The required window extends before the first trade."
            if only_unavailable
            else "Priority US OHLC Shared-platform reconcile left unresolved coverage."
        ),
    }


__all__ = [
    "PRIORITY_DAILY_RESEARCH_CONTRACT",
    "PRIORITY_US_INDEX_SYMBOLS",
    "USPriorityDailyResearchContract",
    "list_us_priority_ohlc_critical_symbols",
    "list_us_priority_ohlc_symbols",
    "reconcile_us_priority_ohlc",
]
