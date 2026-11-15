"""Explicit bounded watchlist repair; canonical reread is the postcondition."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.db.write_coordination import run_with_sqlite_write_retry
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market_data.contracts import InstrumentType, Market
from app.market_data.candidate_repository import DailyBarCandidateQuery
from app.market_data.integration_contracts import DatasetTarget, RefreshRequirementV1
from app.market_data.policies import DataPurpose
from app.market_data.provider_catalog import plan_refresh_acquisition_v1
from app.us_market.corporate_action_history import read_coverage, persist_coverage
from app.us_market.daily_market_state import resolve_us_instrument_identity
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.daily_price_transaction import USDailyPriceTransaction
from app.us_market.daily_price_repository import USDailyBarRepository
from app.us_market.history_acquisition import history_pages
from app.us_market.market_data.descriptors import (
    ALPACA_BATCH_DAILY_DESCRIPTOR, ALPACA_ACTIONS_DESCRIPTOR, us_daily_history_descriptors,
)
from app.us_market.trading_calendar import previous_us_trading_day, US_MARKET_TIMEZONE
from app.us_market.watchlist_store import list_us_watchlist_symbols


def required_dates(basis, bars):
    if not 1 <= bars <= 2000:
        raise ValueError("US_RESEARCH_HISTORY_BOUND")
    days, current = [], basis
    for _ in range(bars):
        days.append(current)
        current = previous_us_trading_day(current, include_value=False)
    return tuple(reversed(days))


def _plan(descriptor, *, symbols, start, end, now):
    dataset = descriptor.dataset_ids[0]
    requirement = RefreshRequirementV1(dataset_id=dataset,
        target=DatasetTarget(market=Market.US, dataset_id=dataset, scope_key="enabled_us_watchlist"),
        from_date=start, to_date=end, requested_at=now, purpose=DataPurpose.REPAIR,
        reason_code="US_WATCHLIST_RESEARCH_INPUT", max_provider_attempts=1, max_external_calls=20,
        timeout_seconds=120, max_symbols=len(symbols), max_range_days=3650,
        postcondition="Persist complete response pages and reread canonical per-symbol history")
    return requirement, plan_refresh_acquisition_v1(requirement, (descriptor,))


def read_history(db, *, symbol, basis, bars, cutoff=None):
    return USDailyOhlcvPlatform(db, descriptors=us_daily_history_descriptors()).read(
        symbol=symbol, bars=bars, now=cutoff or datetime.now(timezone.utc), to_date=basis)


@exchange_calendar_read_scope()
def ensure_watchlist_history(db, *, symbols, basis, bars, include_actions=True, fetcher=None, progress=None):
    """One finite group, all pages. Failures preserve committed successful pages.

    The command admits only enabled watchlist equities/ETFs. No global rollout
    override and no market-universe fallback is created by this operation.
    """
    symbols = tuple(dict.fromkeys(symbols))
    if not symbols or len(symbols) > 50:
        raise ValueError("US_WATCHLIST_BATCH_LIMIT")
    membership = set(list_us_watchlist_symbols(db, enabled_only=True))
    if not set(symbols) <= membership:
        raise ValueError("US_ENABLED_WATCHLIST_MEMBERSHIP_REQUIRED")
    now = datetime.now(timezone.utc)
    expected = set(required_dates(basis, bars))
    instruments, missing, errors = {}, {}, {}
    for symbol in symbols:
        try:
            identity = resolve_us_instrument_identity(db, symbol)
            if identity.instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
                errors[symbol] = "US_STOCK_OR_ETF_IDENTITY_REQUIRED"
                continue
            instruments[symbol] = identity.instrument
            read = read_history(db, symbol=symbol, basis=basis, bars=bars, cutoff=now)
            present = {bar.end_at.astimezone(US_MARKET_TIMEZONE).date() for bar in read.result.resolved.bars}
            if not (read.temporal_postcondition_satisfied and read.coverage_postcondition_satisfied):
                # A new coherent Alpaca series must not be completed with another provider's rows.
                if read.projection.get("selected_provider") != "alpaca":
                    candidates = USDailyBarRepository(db).load_daily_bars(DailyBarCandidateQuery(
                        instrument=identity.instrument, start_date=min(expected), end_date=basis,
                        available_at=now, max_rows=5000))
                    present = {bar.end_at.astimezone(US_MARKET_TIMEZONE).date()
                        for series in candidates.series if series.provider == "alpaca" for bar in series.bars}
                missing[symbol] = expected - present
                if not missing[symbol]:
                    missing[symbol] = {basis}
        except (LookupError, ValueError) as exc:
            errors[symbol] = str(exc)
    db.rollback()  # No read transaction may span network IO.
    calls, pages = 0, 0
    if missing:
        start = min(min(days) for days in missing.values())
        requirement, plan = _plan(ALPACA_BATCH_DAILY_DESCRIPTOR, symbols=missing, start=start, end=basis, now=now)
        for page in history_pages(requirement, plan, instruments={s: instruments[s] for s in missing}, fetcher=fetcher):
            calls += page.acquisition.summary.external_calls
            # Do not revise already good observations merely because another symbol needed a wider range.
            acquired = replace(page.acquisition, observations=tuple(b for b in page.acquisition.observations
                if b.end_at.astimezone(US_MARKET_TIMEZONE).date() in missing[b.instrument.symbol]))
            run_with_sqlite_write_retry(db,
                lambda: USDailyPriceTransaction(db).persist_bar_acquisition(requirement, acquired),
                reset_session_before_attempt=True)
            pages += 1
            if progress:
                progress({"stage": "daily_history", "pages": pages, "external_calls": calls})
    # Each symbol now receives a fresh knowledge cutoff, after acquisition.
    reads = {s: read_history(db, symbol=s, basis=basis, bars=bars) for s in instruments if s not in errors}
    action_symbols = []
    starts = []
    action_end = datetime.now(US_MARKET_TIMEZONE).date()
    if include_actions:
        for symbol, read in reads.items():
            rows = read.result.resolved.bars
            if not rows:
                continue
            start = rows[0].end_at.astimezone(US_MARKET_TIMEZONE).date()
            coverage = read_coverage(db, symbol=symbol, start=start, end=basis, cutoff=datetime.now(timezone.utc))
            if coverage["status"] != "complete":
                action_symbols.append(symbol)
                starts.append(start)
    db.rollback()
    if action_symbols:
        # process_date is not ex_date. Query additional history and retain that limitation.
        start = min(starts) - timedelta(days=365)
        requirement, plan = _plan(ALPACA_ACTIONS_DESCRIPTOR, symbols=action_symbols, start=start, end=action_end, now=now)
        receipts, events = [], []
        for page in history_pages(requirement, plan, instruments={s: instruments[s] for s in action_symbols}, fetcher=fetcher):
            calls += page.acquisition.summary.external_calls
            receipts.extend(page.acquisition.receipts)
            events.extend(page.events)
            if progress:
                progress({"stage": "corporate_actions", "pages": len(receipts), "external_calls": calls})
        run_with_sqlite_write_retry(db, lambda: persist_coverage(db, symbols=action_symbols,
            start=start, end=action_end, receipts=receipts, events=events), reset_session_before_attempt=True)
    return {"external_calls": calls, "daily_pages": pages, "symbols": {
        s: {"status": "ready" if read.temporal_postcondition_satisfied and read.coverage_postcondition_satisfied else "partial",
            "available_bars": len(read.result.resolved.bars), "latest_trade_date": read.projection.get("latest_trade_date"),
            "reason_codes": read.projection.get("limitations", [])}
        for s, read in reads.items()}, "errors": errors}
