"""Explicit bounded watchlist repair; canonical reread is the postcondition."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import json
from urllib.parse import parse_qs, urlencode, urlsplit

from app.db.models import RawFetchResult, SourceRegistry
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
from app.us_market.history_acquisition import daily_symbol_batches, history_pages
from app.us_market.market_data.descriptors import (
    ALPACA_BATCH_DAILY_DESCRIPTOR, ALPACA_ACTIONS_DESCRIPTOR, us_daily_history_descriptors,
)
from app.us_market.trading_calendar import US_MARKET_TIMEZONE
from app.us_market.ohlc_continuity import required_dates
from app.us_market.watchlist_store import list_us_watchlist_symbols
from app.us_market.providers.alpaca import ALPACA_BAR_PAGE_SIZE, alpaca_batch_request


def read_cached_history_page(db, *, knowledge_day, **arguments):
    """Resume a frozen provider query from its committed GET receipts."""
    url, params = alpaca_batch_request(**arguments)
    url += "?" + urlencode(params)
    actions = arguments["resource"] == "corporate_actions"
    source_name = ("alpaca.corporate_actions" if actions else
                   "alpaca.sip.stock_bars.1m" if arguments.get("start_at") is not None else "alpaca.sip.stock_bars.1d")
    row = (db.query(RawFetchResult.raw_text, RawFetchResult.content_hash, RawFetchResult.fetched_at)
           .join(SourceRegistry).filter(SourceRegistry.source_name == source_name, RawFetchResult.url == url,
                                        RawFetchResult.status_code == 200, RawFetchResult.method == "GET",
                                        RawFetchResult.fetched_at >= knowledge_day)
           .order_by(RawFetchResult.fetched_at.desc()).first())
    db.rollback()
    if row and hashlib.sha256(row.raw_text.encode()).hexdigest() == row.content_hash:
        return json.loads(row.raw_text), url, row.fetched_at.replace(tzinfo=timezone.utc)
    return None


def committed_minute_windows(db, *, opening, cutoff):
    """Restore released SIP coverage only from complete, committed request chains."""
    day = opening.astimezone(US_MARKET_TIMEZONE).date()
    base, _ = alpaca_batch_request(symbols=("A",), start=day, end=day, resource="bars",
                                   start_at=opening, end_at=opening)
    rows = (db.query(RawFetchResult.url, RawFetchResult.fetched_at, RawFetchResult.content_hash,
                     RawFetchResult.raw_text)
            .join(SourceRegistry).filter(SourceRegistry.source_name == "alpaca.sip.stock_bars.1m",
                RawFetchResult.parser_version == "alpaca.stock_bars.v2", RawFetchResult.method == "GET",
                RawFetchResult.status_code == 200, RawFetchResult.url.startswith(base + "?"),
                RawFetchResult.fetched_at >= opening.astimezone(timezone.utc), RawFetchResult.fetched_at <= cutoff)
            .order_by(RawFetchResult.id).yield_per(16))
    chains = {}
    for url, fetched_at, digest, body in rows:
        params = parse_qs(urlsplit(url).query, keep_blank_values=True)
        if any(len(values) != 1 for values in params.values()):
            continue
        try:
            symbols = tuple(params["symbols"][0].split(","))
            start = datetime.fromisoformat(params["start"][0])
            stop = datetime.fromisoformat(params["end"][0]) + timedelta(microseconds=1)
        except (KeyError, ValueError, OverflowError):
            continue
        if (not start.tzinfo or not stop.tzinfo or not opening <= start < stop
                or start.second or start.microsecond or stop.second or stop.microsecond
                or stop.astimezone(US_MARKET_TIMEZONE).date() != day
                or stop + timedelta(minutes=15) > fetched_at.replace(tzinfo=timezone.utc)):
            continue
        token = params.get("page_token", [None])[0]
        _, expected = alpaca_batch_request(symbols=symbols, start=day, end=day, resource="bars",
            start_at=start, end_at=stop - timedelta(microseconds=1), page_token=token)
        if ({k: v[0] for k, v in params.items()} != expected or not body
                or hashlib.sha256(body.encode()).hexdigest() != digest):
            continue
        payload = json.loads(body)
        if not isinstance(payload.get("bars"), dict):
            continue
        chains.setdefault((start, stop, symbols), {})[token] = payload.get("next_page_token")
    covered = {}
    for (start, stop, symbols), pages in chains.items():
        token, seen = None, set()
        while token in pages and token not in seen:
            seen.add(token)
            token = pages[token]
            if token is None:
                mask = ((1 << ((stop - start) // timedelta(minutes=1))) - 1) << (
                    (start - opening) // timedelta(minutes=1))
                for symbol in symbols:
                    covered[symbol] = covered.get(symbol, 0) | mask
                break
    return covered


def _plan(descriptor, *, symbols, start, end, now, scope="enabled_us_watchlist", dataset_id=None, max_calls=None):
    dataset = dataset_id or descriptor.dataset_ids[0]
    requirement = RefreshRequirementV1(dataset_id=dataset,
        target=DatasetTarget(market=Market.US, dataset_id=dataset, scope_key=scope),
        from_date=start, to_date=end, requested_at=now, purpose=DataPurpose.REPAIR,
        reason_code="US_HISTORY_INPUT", max_provider_attempts=1,
        max_external_calls=min(max_calls, descriptor.max_external_calls_per_attempt) if max_calls is not None else descriptor.max_external_calls_per_attempt,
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
    if not symbols:
        raise ValueError("US_WATCHLIST_SYMBOLS_REQUIRED")
    membership = set(list_us_watchlist_symbols(db, enabled_only=True))
    if not set(symbols) <= membership:
        raise ValueError("US_ENABLED_WATCHLIST_MEMBERSHIP_REQUIRED")
    return ensure_symbol_history(db, symbols=symbols, basis=basis, bars=bars, include_actions=include_actions,
                                 fetcher=fetcher, progress=progress, scope="enabled_us_watchlist")


def _history_read_evidence(read):
    rows = read.result.resolved.bars
    return {
        "status": "ready" if read.temporal_postcondition_satisfied and read.coverage_postcondition_satisfied else "partial",
        "available_bars": len(rows), "latest_trade_date": read.projection.get("latest_trade_date"),
        **({"history_boundary": read.projection["history_boundary"]} if read.projection.get("history_boundary") else {}),
        "reason_codes": list(read.projection.get("limitations", [])),
    }, rows[0].end_at.astimezone(US_MARKET_TIMEZONE).date() if rows else None


@exchange_calendar_read_scope()
def ensure_symbol_history(db, *, symbols, basis, bars, include_actions=True, fetcher=None, progress=None,
                          scope="us_research_targets", max_external_calls=None, require_final_raw=False):
    symbols = tuple(dict.fromkeys(symbols))
    now = datetime.now(timezone.utc)
    knowledge_day = now.astimezone(US_MARKET_TIMEZONE).replace(hour=0,minute=0,second=0,microsecond=0)
    cached = partial(read_cached_history_page, db, knowledge_day=knowledge_day.astimezone(timezone.utc)) if fetcher is None else None
    expected = set(required_dates(basis, bars))
    instruments, missing, errors = {}, {}, {}
    evidence = {}
    first_dates = {}
    def admissible(bar):
        return not require_final_raw or (bar.finalization.value in {"final", "corrected"} and bar.price_basis == "raw")

    for symbol in symbols:
        try:
            identity = resolve_us_instrument_identity(db, symbol)
            if identity.instrument.instrument_type not in {InstrumentType.STOCK, InstrumentType.ETF}:
                errors[symbol] = "US_STOCK_OR_ETF_IDENTITY_REQUIRED"
                continue
            instruments[symbol] = identity.instrument
            read = read_history(db, symbol=symbol, basis=basis, bars=bars, cutoff=now)
            evidence[symbol], first_dates[symbol] = _history_read_evidence(read)
            present = {bar.end_at.astimezone(US_MARKET_TIMEZONE).date() for bar in read.result.resolved.bars if admissible(bar)}
            # Fixed reports retain their stronger repeated, fresh omission
            # proof. A routine backfill cannot extend a proven pre-trade prefix.
            if (not require_final_raw and read.projection.get("history_boundary")
                    and read.temporal_postcondition_satisfied and present
                    and expected - present == {day for day in expected if day < min(present)}):
                continue
            if not (read.temporal_postcondition_satisfied and read.coverage_postcondition_satisfied) or expected - present:
                # A new coherent Alpaca series must not be completed with another provider's rows.
                if read.projection.get("selected_provider") != "alpaca":
                    candidates = USDailyBarRepository(db).load_daily_bars(DailyBarCandidateQuery(
                        instrument=identity.instrument, start_date=min(expected), end_date=basis,
                        available_at=now, max_rows=5000))
                    present = {bar.end_at.astimezone(US_MARKET_TIMEZONE).date()
                        for series in candidates.series if series.provider == "alpaca" for bar in series.bars if admissible(bar)}
                missing[symbol] = expected - present
                if not missing[symbol]:
                    missing[symbol] = {basis}
        except (LookupError, ValueError) as exc:
            errors[symbol] = str(exc)
    db.rollback()  # No read transaction may span network IO.
    calls, pages = 0, 0
    raw_ids = []
    cache_hits = 0
    source_absent = {}
    omission_proofs = {}
    earliest_gap = min((min(days) for days in missing.values()), default=basis)
    range_sessions = sum(day >= earliest_gap for day in expected)
    symbols_per_page = max(1, ALPACA_BAR_PAGE_SIZE // max(1, range_sessions))
    for batch in daily_symbol_batches(missing, day=basis, max_symbols=min(symbols_per_page, ALPACA_BATCH_DAILY_DESCRIPTOR.max_symbols_per_call)):
        if max_external_calls is not None and calls >= max_external_calls:
            break
        start = min(min(missing[symbol]) for symbol in batch)
        requirement, plan = _plan(ALPACA_BATCH_DAILY_DESCRIPTOR, symbols=batch, start=start, end=basis, now=now,
                                  scope=scope, dataset_id="us.daily.ohlcv.priority_research" if scope == "us_research_targets" else None,
                                  max_calls=None if max_external_calls is None else max_external_calls - calls)
        unreported = {s: set(missing[s]) for s in batch}
        fresh_pages = True
        query_receipts = []
        for page in history_pages(requirement, plan, instruments={s: instruments[s] for s in batch},
                                  fetcher=fetcher, read_cached_page=cached):
            calls += page.acquisition.summary.external_calls
            cache_hits += int(page.acquisition.summary.external_calls == 0)
            # Do not revise already good observations merely because another symbol needed a wider range.
            acquired = replace(page.acquisition, observations=tuple(b for b in page.acquisition.observations
                if b.end_at.astimezone(US_MARKET_TIMEZONE).date() in missing[b.instrument.symbol]))
            persisted = run_with_sqlite_write_retry(db,
                lambda: USDailyPriceTransaction(db).persist_bar_acquisition(requirement, acquired),
                reset_session_before_attempt=True)
            raw_ids.extend(persisted.raw_result_ids)
            query_receipts.extend(persisted.raw_result_ids)
            fresh_pages = fresh_pages and page.acquisition.summary.external_calls > 0
            for bar in acquired.observations:
                unreported[bar.instrument.symbol].discard(bar.end_at.astimezone(US_MARKET_TIMEZONE).date())
            pages += 1
            if page.next_page_token is None:
                source_absent.update({s: len(days) for s, days in unreported.items() if days})
                for symbol, days in unreported.items():
                    if days and require_final_raw:
                        omission_proofs[symbol] = {"missing_dates": sorted(str(d) for d in days),
                            "observed_at": now.isoformat(), "fresh_pages": fresh_pages,
                            "raw_result_ids": list(query_receipts)}
            if progress:
                progress({"stage": "daily_history", "pages": pages, "external_calls": calls})
            if max_external_calls is not None and calls >= max_external_calls:
                break
    for symbol in errors:
        evidence.pop(symbol, None)
        first_dates.pop(symbol, None)
    if pages:
        # Reread at a fresh knowledge cutoff after any committed daily acquisition.
        for symbol in instruments:
            if symbol not in errors:
                reread = read_history(db, symbol=symbol, basis=basis, bars=bars)
                evidence[symbol], first_dates[symbol] = _history_read_evidence(reread)
    for symbol in source_absent:
        if symbol in evidence:
            evidence[symbol]["reason_codes"].append("ALPACA_NO_BAR_IN_COMPLETED_QUERY")
    action_symbols = []
    starts = []
    action_end = datetime.now(US_MARKET_TIMEZONE).date()
    if include_actions:
        for symbol, start in first_dates.items():
            if start is None:
                continue
            coverage = read_coverage(db, symbol=symbol, start=start, end=basis, cutoff=datetime.now(timezone.utc))
            if coverage["status"] != "complete":
                action_symbols.append(symbol)
                starts.append(start)
    db.rollback()
    action_batch_size = ALPACA_ACTIONS_DESCRIPTOR.max_symbols_per_call
    for offset in range(0, len(action_symbols), action_batch_size):
        batch = action_symbols[offset:offset + action_batch_size]
        if max_external_calls is not None and calls >= max_external_calls:
            errors.update({s: "CORPORATE_ACTION_PAGES_REMAIN" for s in action_symbols[offset:]})
            break
        # process_date is not ex_date. Query additional history and retain that limitation.
        start = min(starts) - timedelta(days=365)
        outcome = acquire_action_interval(db, instruments={s: instruments[s] for s in batch}, start=start, end=action_end,
            now=now, scope=scope, fetcher=fetcher, cached=cached, progress=progress, prior_calls=calls,
            max_calls=None if max_external_calls is None else max_external_calls-calls)
        calls += outcome["external_call_count"]
        if outcome["status"] != "complete":
            errors.update({s: "CORPORATE_ACTION_PAGES_REMAIN" for s in batch})
    return {"external_calls": calls, "daily_pages": pages, "daily_cache_hits": cache_hits, "daily_raw_result_ids": raw_ids,
            "omission_proofs": omission_proofs, "provider_omitted_date_counts": source_absent, "requested_bars": bars, "symbols": evidence, "errors": errors}


def acquire_action_interval(db, *, instruments, start, end, now, scope, cached, fetcher=None, progress=None,
                            prior_calls=0, max_calls=None):
    """Commit the same process-date page chain for research and the dated EOD universe."""
    requirement, plan = _plan(ALPACA_ACTIONS_DESCRIPTOR, symbols=instruments, start=start, end=end,
                              now=now, scope=scope, max_calls=max_calls)
    receipts, events, raw_ids = [], [], []
    calls = 0
    for page in history_pages(requirement, plan, instruments=instruments, fetcher=fetcher, read_cached_page=cached):
        calls += page.acquisition.summary.external_calls
        receipts.extend(page.acquisition.receipts)
        events.extend(page.events)
        finished = page.next_page_token is None
        ids = run_with_sqlite_write_retry(db, lambda: persist_coverage(db, symbols=instruments, start=start,
            end=end, receipts=receipts if finished else page.acquisition.receipts, events=events if finished else (),
            scope=scope, pages_complete=finished), reset_session_before_attempt=True)
        raw_ids.extend(ids)
        if progress:
            progress({"stage": "corporate_actions", "pages": len(receipts), "external_calls": prior_calls + calls})
        if not finished and max_calls is not None and calls >= max_calls:
            break
    return {"status": "complete" if finished else "partial", "from_date": start.isoformat(), "to_date": end.isoformat(),
            "date_basis": "process_date", "symbol_count": len(instruments), "reported_symbol_count":
            len({e["requested_symbol"] for e in events}), "external_call_count": calls, "page_count": len(receipts),
            "raw_result_ids": list(dict.fromkeys(raw_ids))}
