"""US-owned full-market EOD lifecycle adapter.

The Shared lifecycle receives this adapter as a typed port.  US ORM, calendar,
Gateway acquisition, transaction rollback, and provider diagnostics remain on
the market-owned side of the boundary.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import and_, case, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import FetchLog, RawFetchResult, SourceRegistry, USCompanyProfile, USDailyPrice, USStockMaster
from app.db.write_coordination import run_with_sqlite_write_retry
from app.db.postgres_coordination import eod_write_key, reserve_market_writes
from app.db.query_expressions import row_revision_columns
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market_data.contracts import InstrumentType
from app.market_data.eod_coverage import (
    CoverageComputation,
    US_DATASET_ID,
    US_SCOPE_KEY,
    UniverseMember,
    _classify_symbols,
    _universe_hash,
)
from app.us_market.daily_market_state import expected_us_completed_daily_state
from app.us_market.catalog_store import (
    CESSATION_WRITE_KEY, DIRECTORY_WRITE_KEY, HALT_WRITE_KEY, directory_receipts,
    eod_collection_dispositions, eod_listing_universe, read_eod_trading_evidence,
    us_common_stock_universe_filters,
)
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.daily_price_eligibility import (
    us_daily_sql_eligibility_filters, us_daily_expected_receipt_filter, us_daily_visible_receipt_filter,
)
from app.utils.owner_checkpoint import OwnerOutcomeUnknown


def _latest_visible_history(canonical, symbols, before: date) -> dict[str, date]:
    """Resolve missing members in bulk, checking the last candidate's own receipt.

    A same-session Yahoo response cannot become historical by waiting. If all
    providers for a date fail, seek only those symbols strictly before that day.
    """
    from collections import defaultdict
    from app.us_market.trading_calendar import is_us_historical_daily_receipt

    pending = {before: symbols} if symbols else {}
    result = {}
    while pending:
        boundary, wanted = pending.popitem()
        days = (canonical.with_entities(USDailyPrice.symbol, func.max(USDailyPrice.trade_date).label("latest"))
                .filter(USDailyPrice.symbol.in_(wanted), USDailyPrice.trade_date < boundary)
                .group_by(USDailyPrice.symbol).subquery())
        rows = (canonical.with_entities(USDailyPrice.symbol, USDailyPrice.trade_date,
                                       USDailyPrice.provider, RawFetchResult.fetched_at)
                .join(days, and_(days.c.symbol == USDailyPrice.symbol,
                                 days.c.latest == USDailyPrice.trade_date)))
        rejected = defaultdict(set)
        for symbol, day, provider, fetched_at in rows:
            if provider != "yahoo_chart" or is_us_historical_daily_receipt(trade_date=day, fetched_at=fetched_at):
                result[symbol] = day
            else:
                rejected[day].add(symbol)
        for day, excluded in rejected.items():
            if retry := excluded - result.keys():
                pending.setdefault(day, set()).update(retry)
    return result


class USFullMarketEodLifecycle:
    def refresh_listing_directory_if_due(self, db: Session, *, now: datetime) -> dict:
        from app.us_market.catalog_sync import sync_us_sec_company_data, sync_us_symbol_master
        from app.us_market.errors import USMarketConfigurationError, USMarketDataFetchError
        from app.us_market.trading_calendar import US_MARKET_TIMEZONE
        last = db.query(func.min(USStockMaster.last_seen_at)).filter(
            USStockMaster.is_active.is_(True), USStockMaster.listing_source == "nasdaq_trader").scalar()
        db.rollback()
        local_day = now.astimezone(US_MARKET_TIMEZONE).date()
        if (last and last.replace(tzinfo=timezone.utc).astimezone(US_MARKET_TIMEZONE).date() >= local_day
                and db.query(FetchLog.id).filter(FetchLog.job_name.like("us_market.nasdaq_listing_directory.%"),
                    FetchLog.status == "success", FetchLog.ended_at >= now.astimezone(US_MARKET_TIMEZONE)
                    .replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)).first()):
            return {"status": "current", "last_seen_at": last.isoformat()}
        directory = sync_us_symbol_master(db, include_sec_company_data=False, deactivate_missing=True)
        try:
            directory["sec_issuer_mapping"] = sync_us_sec_company_data(db)
        except (USMarketConfigurationError, USMarketDataFetchError) as exc:
            directory["sec_issuer_mapping"] = {"status": "unavailable", "reason": type(exc).__name__}
        return directory

    @exchange_calendar_read_scope()
    def refresh_batch_daily(self, db: Session, *, trade_date: date, progress=None) -> dict:
        """Fill missing comparison-session and EOD observations using the history page owner."""
        from time import monotonic
        from app.market_data.contracts import InstrumentKey, Market
        from app.us_market.daily_price_transaction import USDailyPriceTransaction
        from functools import partial
        from app.us_market.history_platform import _plan, read_cached_history_page
        from app.us_market.history_acquisition import daily_symbol_batches, history_pages
        from app.us_market.market_data.descriptors import ALPACA_BATCH_DAILY_DESCRIPTOR as descriptor
        from app.us_market.trading_calendar import previous_us_trading_day, US_MARKET_TIMEZONE

        now = datetime.now(timezone.utc)
        knowledge_day = now.astimezone(US_MARKET_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        read_cached = partial(read_cached_history_page, db, knowledge_day=knowledge_day.astimezone(timezone.utc))
        if trade_date > self.expected_trade_date(now=now):
            raise ValueError("US_EOD_SESSION_NOT_RELEASED")
        calls = written = checked = cache_hits = 0
        raw_ids = []
        started = monotonic()
        write_seconds = 0.0
        days = (previous_us_trading_day(trade_date, include_value=False), trade_date)
        eligible_providers = {}
        for day in days:
            records = (db.query(USDailyPrice.symbol, USDailyPrice.provider, USDailyPrice.price_basis)
                       .join(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
                       .join(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
                       .filter(USDailyPrice.trade_date == day, us_daily_expected_receipt_filter(day),
                               *us_daily_sql_eligibility_filters(instrument_type=InstrumentType.STOCK)))
            by_symbol = {}
            for symbol, provider, basis in records:
                by_symbol.setdefault(symbol, set()).add((provider, basis))
            eligible_providers[day] = by_symbol
        gaps = []
        for day, other in (days, days[::-1]):
            coverage = self.compute_coverage(db, expected_trade_date=day)
            members = []
            for member in coverage.members:
                if member.symbol in coverage.collection_dispositions:
                    continue
                providers = eligible_providers[day].get(member.symbol, set())
                if (member.venue != "UNKNOWN" and ("alpaca", "raw") not in providers
                        and not providers.intersection(eligible_providers[other].get(member.symbol, set()))):
                    members.append(member)
            db.rollback()
            by_symbol = {member.symbol: member for member in members}
            pending = [[by_symbol[symbol] for symbol in symbols] for symbols in
                       daily_symbol_batches(by_symbol, day=day, max_symbols=descriptor.max_symbols_per_call)]
            day_checked = 0
            while pending:
                batch = pending.pop(0)
                instruments = {m.symbol: InstrumentKey(market=Market.US, symbol=m.symbol, venue=m.venue,
                    instrument_type=InstrumentType.STOCK) for m in batch}
                requirement, plan = _plan(descriptor, symbols=instruments, start=day, end=day, now=now,
                                          scope=US_SCOPE_KEY, dataset_id=US_DATASET_ID)
                from app.observability.provider_http import ProviderHttpError
                try:
                    pages = list(history_pages(requirement, plan, instruments=instruments, read_cached_page=read_cached))
                except ProviderHttpError as exc:
                    if exc.failure.http_status_code not in {400, 404, 413, 414, 422, 431}:
                        raise
                    calls += 1
                    if len(batch) > 1:
                        middle = len(batch) // 2
                        pending[:0] = [batch[:middle], batch[middle:]]
                        continue
                    gaps.append({"symbol": batch[0].symbol, "date": str(day), "http_status": exc.failure.http_status_code})
                    pages = []
                returned = set()
                for page in pages:
                    writing = monotonic()
                    persisted = run_with_sqlite_write_retry(db,
                        lambda: USDailyPriceTransaction(db).persist_bar_acquisition(requirement, page.acquisition),
                        reset_session_before_attempt=True, reserve_writer=db.get_bind().dialect.name == "sqlite")
                    write_seconds += monotonic() - writing
                    raw_ids.extend(persisted.raw_result_ids)
                    calls += page.acquisition.summary.external_calls
                    cache_hits += int(page.acquisition.summary.external_calls == 0)
                    written += persisted.observations_written
                    returned.update(bar.instrument.symbol for bar in page.acquisition.observations)
                if pages:
                    gaps.extend({"symbol": s, "date": str(day), "reason": "ALPACA_NO_DAILY_BAR_IN_RESPONSE",
                                 "raw_result_ids": list(persisted.raw_result_ids)} for s in instruments.keys() - returned)
                checked += len(batch)
                day_checked += len(batch)
                if progress:
                    progress(day_checked, len(members), f"US Alpaca batch {day}: {day_checked}/{len(members)}")
        return {"provider": "alpaca", "external_call_count": calls, "observations_written": written,
                "checked_symbol_dates": checked, "raw_result_ids": raw_ids, "write_seconds": write_seconds,
                "elapsed_seconds": monotonic() - started, "cache_hits": cache_hits, "gaps": gaps}

    def refresh_grouped_daily(self, db: Session, *, trade_date: date,
                              now: datetime | None = None, acquisition=None) -> dict:
        """Explicit one-date bulk command through the shared refresh planner."""
        from app.market_data.contracts import InstrumentKey, Market
        from app.market_data.integration_contracts import DatasetTarget, RefreshRequirementV1
        from app.market_data.policies import DataPurpose
        from app.market_data.provider_catalog import plan_refresh_acquisition_v1
        from app.us_market.market_data.descriptors import MASSIVE_GROUPED_DAILY_DESCRIPTOR
        from app.us_market.daily_ohlcv_acquisition import USDailyOhlcvAcquisitionExecutor
        from app.us_market.daily_price_transaction import USDailyPriceTransaction

        if db.new or db.dirty or db.deleted:
            raise ValueError("grouped EOD command requires a clean Session")
        now = now or datetime.now(timezone.utc)
        with db.no_autoflush:
            members, _ = eod_listing_universe(db, trade_date)
        if len(members) > 20_000:
            raise ValueError("US grouped universe exceeds 20000 symbol bound")
        instruments = {row.symbol: InstrumentKey(market=Market.US, symbol=row.symbol,
                       venue=row.exchange, instrument_type=InstrumentType.STOCK)
                       for row in members if row.exchange}
        db.rollback()  # Release the listing snapshot before external IO.
        if not instruments:
            return {"status": "blocked", "reason": "EMPTY_ADMITTED_UNIVERSE", "external_call_count": 0}
        requirement = RefreshRequirementV1(dataset_id=US_DATASET_ID,
            target=DatasetTarget(market=Market.US, dataset_id=US_DATASET_ID, scope_key=US_SCOPE_KEY),
            from_date=trade_date, to_date=trade_date, requested_at=now,
            purpose=DataPurpose.BACKGROUND_COLLECTOR, reason_code="US_GROUPED_COMPLETED_EOD",
            max_provider_attempts=1, max_external_calls=1, timeout_seconds=30,
            max_symbols=len(instruments), max_range_days=1,
            postcondition="Raw completed US daily observations persist with auditable universe coverage")
        plan = plan_refresh_acquisition_v1(requirement, (MASSIVE_GROUPED_DAILY_DESCRIPTOR,))
        if plan.unfillable:
            return {"status": "blocked", "reason": "REFRESH_PLAN_UNFILLABLE", "external_call_count": 0}
        acquired, diagnostics = (acquisition or USDailyOhlcvAcquisitionExecutor()).acquire_grouped_daily(
            requirement, plan, instruments=instruments)
        transaction = USDailyPriceTransaction(db)
        persistence = None
        reconciliation = None
        if acquired.receipts:
            try:
                persistence = transaction.persist_bar_acquisition(requirement, acquired)
            except OwnerOutcomeUnknown:
                # The same payload may be committed already. Verify before allowing any retry.
                reconciliation = transaction.reconcile_bar_acquisition(acquired)
                if reconciliation != "committed":
                    raise
        return {**diagnostics, "external_call_count": acquired.summary.external_calls,
                "missing_identity_count": len(members) - len(instruments),
                "status": "partial" if len(instruments) < len(members) and diagnostics["status"] == "complete" else diagnostics["status"],
                "acquisition": acquired.summary.model_dump(mode="json"),
                "provider_health": [item.model_dump(mode="json") for item in acquired.provider_health],
                "persistence": persistence.model_dump(mode="json") if persistence else None,
                "reconciliation": reconciliation}

    def refresh_action_interval(self, db: Session, *, trade_date, now):
        from functools import partial
        from app.market_data.contracts import InstrumentKey, Market
        from app.us_market.corporate_action_history import market_interval_proofs
        from app.us_market.history_platform import acquire_action_interval, read_cached_history_page
        from app.us_market.market_data.descriptors import ALPACA_ACTIONS_DESCRIPTOR
        from app.us_market.trading_calendar import previous_us_trading_day, us_daily_price_finalization_time

        start = previous_us_trading_day(trade_date, include_value=False)
        release = us_daily_price_finalization_time(trade_date)
        if now < release:
            raise ValueError("US_EOD_SESSION_NOT_RELEASED")
        rows, _ = eod_listing_universe(db, trade_date)
        covered = market_interval_proofs(db, symbols=(r.symbol for r in rows), start=start, end=trade_date,
                                         cutoff=now, observed_since=release)
        targets = [r for r in rows if r.symbol not in covered]
        db.rollback()
        totals = {"status": "complete" if rows else "empty_universe", "symbol_count": len(rows),
                  "already_covered_symbols": len(covered), "external_call_count": 0,
                  "raw_result_ids": sorted({raw for proof in covered.values() for raw in proof["raw_result_ids"]}),
                  "date_basis": "process_date", "from_date": start.isoformat(), "to_date": trade_date.isoformat()}
        batch_size = ALPACA_ACTIONS_DESCRIPTOR.max_symbols_per_call
        for offset in range(0, len(targets), batch_size):
            instruments = {r.symbol: InstrumentKey(market=Market.US, symbol=r.symbol, venue=r.exchange,
                           instrument_type=InstrumentType.STOCK) for r in targets[offset:offset + batch_size]}
            outcome = acquire_action_interval(db, instruments=instruments, start=start, end=trade_date, now=now,
                    scope=US_SCOPE_KEY, cached=partial(read_cached_history_page, db, knowledge_day=release))
            totals["external_call_count"] += outcome["external_call_count"]
            totals["raw_result_ids"].extend(outcome["raw_result_ids"])
            if outcome["status"] != "complete":
                totals["status"] = outcome["status"]
        totals["raw_result_ids"] = list(dict.fromkeys(totals["raw_result_ids"]))
        return totals

    def distribution_due(self, db: Session, now: datetime) -> bool:
        from app.config import settings
        from app.db.models import MarketDatasetCoverageCheckpoint
        from app.us_market.market_data.descriptors import US_CORPORATE_ACTION_DATASET
        from app.us_market.sector_distribution import read_us_sector_distribution
        from app.us_market.daily_price_repository import _aware_utc

        snapshot = read_us_sector_distribution(db, now=now)
        if snapshot.freshness_status != "current" or not snapshot.evaluated_at or not snapshot.screening or not snapshot.volume_state:
            return True
        if (snapshot.coverage.get("listing_directory", {}).get("status") != "source_dated"
                and directory_receipts(db, self.expected_trade_date(now=now), now)):
            return True
        interval = snapshot.coverage.get("corporate_action_interval", {})
        if settings.alpaca_api_key_id and settings.alpaca_api_secret_key and interval.get("unknown_symbols") != 0:
            return True
        action_revision = db.query(func.max(MarketDatasetCoverageCheckpoint.checked_at)).filter(
            MarketDatasetCoverageCheckpoint.dataset_id == US_CORPORATE_ACTION_DATASET,
            MarketDatasetCoverageCheckpoint.checked_at <= now).scalar()
        if action_revision and _aware_utc(action_revision) > datetime.fromisoformat(snapshot.evaluated_at):
            return True
        latest = (db.query(func.max(USCompanyProfile.updated_at))
                  .join(USStockMaster, USStockMaster.symbol == USCompanyProfile.symbol)
                  .filter(*us_common_stock_universe_filters()).scalar())
        return bool(latest and _aware_utc(latest) > datetime.fromisoformat(snapshot.evaluated_at))

    @exchange_calendar_read_scope()
    def publish_distribution(self, db: Session, *, now: datetime | None = None, trade_date: date | None = None) -> dict:
        """Reuse the EOD checkpoint writer; reads never build this projection."""
        from app.db.eod_checkpoint import persist_eod_coverage
        from app.us_market.fundamentals_store import PROFILE_WRITE_KEY
        from app.us_market.sector_distribution import build_us_sector_distribution

        now = now or datetime.now(timezone.utc)
        if db.new or db.dirty or db.deleted:
            raise ValueError("US EOD publication requires a clean Session")
        latest_released = self.expected_trade_date(now=now)
        if trade_date and trade_date > latest_released:
            raise ValueError("US_EOD_SESSION_NOT_RELEASED")
        basis = trade_date or latest_released
        from app.us_market.trading_calendar import previous_us_trading_day
        reference = previous_us_trading_day(basis, include_value=False)
        # Pin the expensive read, then compare the input revisions in a short
        # writer transaction. Unrelated intraday/TW commits can proceed.
        def input_revision():
            from app.db.models import MarketDatasetCoverageCheckpoint
            from app.us_market.market_data.descriptors import US_CORPORATE_ACTION_DATASET
            receipts = tuple(directory_receipts(db, basis, now))
            membership = receipts if dated else (receipts, tuple(db.query(USStockMaster.symbol, USStockMaster.exchange)
                    .filter(*us_common_stock_universe_filters()).order_by(USStockMaster.symbol)))
            profile, price, proof = USCompanyProfile, USDailyPrice, MarketDatasetCoverageCheckpoint
            profiles = tuple(db.query(*row_revision_columns(db, profile, profile.symbol, profile.provider,
                profile.sector, profile.industry, profile.fetched_at, profile.source_url, profile.raw_payload_hash))
                .filter(profile.symbol.in_(symbols)).order_by(profile.id))
            prices = tuple(db.query(*row_revision_columns(db, price, *price.__table__.columns),
                    *row_revision_columns(db, RawFetchResult, RawFetchResult.content_hash, RawFetchResult.parser_version,
                                          RawFetchResult.status_code, RawFetchResult.fetched_at),
                    *row_revision_columns(db, SourceRegistry, SourceRegistry.source_name))
                .outerjoin(RawFetchResult, RawFetchResult.id == price.raw_result_id)
                .outerjoin(SourceRegistry, SourceRegistry.id == price.source_id)
                .filter(price.symbol.in_(symbols), price.trade_date.in_((basis, reference))).order_by(price.id))
            actions = tuple(db.query(*row_revision_columns(db, proof, proof.checked_at, proof.scope_key,
                                                            proof.status, proof.detail_json))
                .filter(proof.dataset_id == US_CORPORATE_ACTION_DATASET, proof.checked_at <= now).order_by(proof.id))
            return membership, profiles, prices, actions, read_eod_trading_evidence(db, basis, now)

        db.rollback()
        connection = db.connection()
        sqlite = connection.dialect.name == "sqlite"
        if connection.dialect.name == "postgresql":
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        elif sqlite and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
        coverage = self.compute_coverage(db, expected_trade_date=basis, available_at=now)
        symbols = [member.symbol for member in coverage.members]
        dated = coverage.provider_diagnostics[0]["status"] == "source_dated"
        revision = input_revision()
        snapshot = build_us_sector_distribution(db, now=now, coverage=coverage)
        def publish():
            reserve_market_writes(db, [eod_write_key("US", basis), PROFILE_WRITE_KEY, DIRECTORY_WRITE_KEY,
                                       HALT_WRITE_KEY, CESSATION_WRITE_KEY, "source:alpaca.corporate_actions"])
            if input_revision() != revision:
                raise RuntimeError("US_EOD_INPUT_REVISED_DURING_PUBLICATION")
            # Keep the strict v2 distribution readable by already-loaded consumers.
            return persist_eod_coverage(db, coverage, detail_extra={
                "us_sector_distribution": snapshot.model_dump(mode="json", exclude={"screening", "volume_state"}),
                "us_eod_screening": snapshot.screening, "us_eod_volume_state": snapshot.volume_state,
            })
        row = run_with_sqlite_write_retry(db, publish, reset_session_before_attempt=True, reserve_writer=sqlite)
        return {"checkpoint_id": row.id, "status": snapshot.status, "coverage": snapshot.coverage}

    def expected_trade_date(self, *, now: datetime | None = None) -> date:
        decision_time = now or datetime.now(timezone.utc)
        return expected_us_completed_daily_state(now=decision_time).expected_trade_date

    def compute_coverage(
        self,
        db: Session,
        *,
        expected_trade_date: date,
        available_at: datetime | None = None,
    ) -> CoverageComputation:
        rows, directory = eod_listing_universe(db, expected_trade_date, available_at)
        members = tuple(
            UniverseMember(
                symbol=str(row.symbol),
                venue=str(row.exchange or "UNKNOWN"),
            )
            for row in rows
        )
        symbols = [member.symbol for member in members]
        latest_by_symbol: dict[str, date] = {}
        usable_expected_symbols: set[str] = set()
        if symbols:
            eligibility_filters = us_daily_sql_eligibility_filters(
                instrument_type=InstrumentType.STOCK,
            )
            canonical_rows = (
                db.query(USDailyPrice)
                .join(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
                .join(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
                .filter(*eligibility_filters, us_daily_visible_receipt_filter(available_at))
            )
            # Keep rejected/missing lineage rows visible without a second scan
            # of the entire expected session.
            accepted = and_(*eligibility_filters, us_daily_expected_receipt_filter(expected_trade_date))
            expected_rows = dict(db.query(USDailyPrice.symbol, func.max(case((accepted, 1), else_=0)))
                .outerjoin(RawFetchResult, RawFetchResult.id == USDailyPrice.raw_result_id)
                .outerjoin(SourceRegistry, SourceRegistry.id == USDailyPrice.source_id)
                .filter(USDailyPrice.symbol.in_(symbols), USDailyPrice.trade_date == expected_trade_date)
                .filter(us_daily_visible_receipt_filter(available_at, include_unlinked=True))
                .group_by(USDailyPrice.symbol).all())
            usable_expected_symbols = {symbol for symbol, valid in expected_rows.items() if valid}
            # Only missing members need a historical lookup. Retain visible
            # rejected observations as partial, never expose a post-cutoff day.
            latest_by_symbol = dict.fromkeys(expected_rows, expected_trade_date)
            latest_by_symbol.update(_latest_visible_history(
                canonical_rows, set(symbols) - expected_rows.keys(), expected_trade_date))
        current, partial, stale, missing = _classify_symbols(
            members=members,
            latest_by_symbol=latest_by_symbol,
            usable_expected_symbols=usable_expected_symbols,
            expected_trade_date=expected_trade_date,
        )
        cutoff = available_at or datetime.now(timezone.utc)
        halts, cessations = read_eod_trading_evidence(db, expected_trade_date, cutoff)
        return CoverageComputation(
            market="US",
            dataset_id=US_DATASET_ID,
            scope_key=US_SCOPE_KEY,
            universe_source=(
                "us_stock_master.active.nasdaq_trader.non_etf_non_test_stock"
            ),
            expected_trade_date=expected_trade_date,
            latest_data_date=max(latest_by_symbol.values(), default=None),
            universe_hash=_universe_hash(members),
            members=members,
            current_symbols=current,
            partial_symbols=partial,
            stale_symbols=stale,
            missing_symbols=missing,
            collection_dispositions=eod_collection_dispositions(members, stale | missing, halts, cessations),
            provider_diagnostics=({"resource": "nasdaq_listing_directory", **directory},
                                  {"resource": "nasdaq_trade_halts", **halts},
                                  {"resource": "sec_preopen_cessations", "symbols": cessations}),
        )

    def refresh_symbol(
        self,
        db: Session,
        *,
        symbol: str,
        expected_trade_date: date,
        max_external_calls: int | None = None,
        require_comparison: bool = False,
        excluded_providers: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        try:
            if excluded_providers:
                from app.us_market.market_data.descriptors import US_DAILY_PROVIDER_DESCRIPTORS
                remaining = tuple(d for d in US_DAILY_PROVIDER_DESCRIPTORS if d.provider_key not in excluded_providers)
                if not remaining:
                    raise ValueError("NO_ELIGIBLE_DAILY_FALLBACK_PROVIDER")
                platform = USDailyOhlcvPlatform(db, descriptors=remaining)
            else:
                platform = USDailyOhlcvPlatform(db)
            acquire = platform.ensure_history_coverage if require_comparison else platform.refresh
            refreshed = acquire(
                symbol=symbol,
                bars=2 if require_comparison else 5,
                to_date=expected_trade_date,
                max_provider_calls=max_external_calls,
            )
        except Exception as exc:
            try:
                db.rollback()
            except Exception as rollback_exc:
                raise OwnerOutcomeUnknown("US_EOD_PROVIDER_ROLLBACK_UNKNOWN") from rollback_exc
            if isinstance(exc, SQLAlchemyError):
                raise OwnerOutcomeUnknown("US_EOD_PROVIDER_PERSISTENCE_UNKNOWN") from exc
            raise
        return {
            "status": (
                "completed" if refreshed.postcondition_satisfied else "partial"
            ),
            "postcondition_met": refreshed.postcondition_satisfied,
            "projection": refreshed.projection,
            "raw_result_ids": list(refreshed.result.persistence.raw_result_ids),
            "provider_health": [
                {"provider": health.provider, "detail_code": health.detail_code,
                 "retry_after_seconds": health.retry_after_seconds}
                for health in refreshed.result.provider_health
            ],
            "external_call_count": (
                refreshed.result.acquisition.external_calls
                if refreshed.result.acquisition is not None else None
            ),
        }


US_FULL_MARKET_EOD_LIFECYCLE = USFullMarketEodLifecycle()


__all__ = ["US_FULL_MARKET_EOD_LIFECYCLE", "USFullMarketEodLifecycle"]
