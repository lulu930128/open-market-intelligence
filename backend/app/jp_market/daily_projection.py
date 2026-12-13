"""JP compatibility projections consume only shared-resolved daily evidence."""

from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.db.models import JPBarEvidence, JPStockMaster
from app.jp_market.daily_platform import JPDailyCandidateReader, JPDailyPlatform
from app.jp_market.daily_repository import JPDailyBarRepository
from app.jp_market.identity import MissingJPInstrument, read_jp_instrument
from app.jp_market.schemas import JPDailyPriceRead
from app.jp_market.trading_calendar import (
    JP_MARKET_TIMEZONE, expected_jp_daily_price_date, previous_jp_trading_day, is_jp_trading_day,
)
from app.market_data.gateway import MarketDataGateway
from app.market_data.candidate_repository import CandidateReadLimitExceeded, required_daily_sessions
from app.market_data.contracts import EvidenceFreshness
from app.market.exchange_calendar_cache import exchange_calendar_read_scope


@exchange_calendar_read_scope()
def chart_sessions(*, target: date, timeframe: str, bars: int) -> list[date]:
    return required_daily_sessions(
        target=target, timeframe=timeframe, bars=bars,
        previous_session=lambda d: previous_jp_trading_day(d, include_value=False),
    )


@exchange_calendar_read_scope()
def refresh_daily_window(
    db: Session, *, symbol: str, now: datetime, outputsize: str, required_bars: int | None,
    timeframe: str, through_date: date | None, refresh_requested: bool,
) -> dict:
    """Continue the existing gateway across dated pages, with a distinct reread per page."""
    instrument = read_jp_instrument(db, symbol)
    target = expected_jp_daily_price_date(now=now)
    if through_date:
        target = min(target, previous_jp_trading_day(through_date, include_value=True))
    if required_bars is not None:
        sessions = chart_sessions(target=target, timeframe=timeframe, bars=required_bars)
    else:
        start = target - timedelta(days=365 if outputsize == "compact" else 3649)
        sessions = [target]
        while (previous := previous_jp_trading_day(sessions[-1], include_value=False)) >= start:
            sessions.append(previous)
    platform = JPDailyPlatform(db)
    missing = set(sessions)
    provider = None
    limitations = []
    fetched = inserted = updated = pages = 0
    target_received = False
    usable = True
    pos = 0
    while pos < len(sessions):
        last = sessions[pos]
        stop = pos + 1
        while stop < len(sessions) and (last - sessions[stop]).days < 3650:
            stop += 1
        required = set(sessions[pos:stop])

        def covered(series):
            return bool(series.health.facts_usable and required.issubset(
                bar.end_at.astimezone(JP_MARKET_TIMEZONE).date() for bar in series.bars
            ))

        result = platform.refresh_daily_ohlcv(
            instrument=instrument, requested_at=now, start_date=sessions[stop - 1], end_date=last,
            max_bars=len(required), minimum_bars=len(required), coverage_satisfied=covered,
            refresh_requested=refresh_requested and pos == 0,
        )
        pages += 1
        resolved = result.resolved
        if not resolved.bars:
            # The acquisition requirement is strict. A separate cache-only
            # read can return usable facts without claiming coverage.
            resolved = platform.read(
                instrument=instrument, requested_at=result.resolution_at, start_date=sessions[stop - 1],
                end_date=last, max_bars=len(required), minimum_bars=len(required), allow_partial_fallback=True,
            ).resolved
        health = resolved.health
        if pos == 0:
            target_received = any(
                item.provider in result.acquisition.providers_attempted
                and item.checked_at >= now and item.freshness == EvidenceFreshness.FRESH
                for item in result.provider_health
            ) and result.persistence.committed
            provider = health.selected_provider
        missing.difference_update(bar.end_at.astimezone(JP_MARKET_TIMEZONE).date() for bar in resolved.bars)
        usable = usable and health.research_usable
        limitations.extend((*result.limitations, *health.limitations, *result.acquisition.data_limitations))
        inserted += result.persistence.observations_inserted
        updated += result.persistence.observations_updated
        fetched += result.persistence.observations_written + result.persistence.observations_unchanged
        pos = stop
        if any(reason in {"AUTH_FAILED", "PLAN_RESTRICTED", "RATE_LIMITED"} for reason in limitations) and not covered(resolved):
            break
    if missing:
        limitations.append("JP_REQUESTED_HISTORY_INCOMPLETE")
    if refresh_requested and not target_received:
        limitations.append("JP_REFRESH_TARGET_NOT_RECEIVED")
    complete = not missing and usable and (target_received or not refresh_requested)
    return {
        "status": "success" if complete else "partial_success" if len(missing) < len(sessions) else "error",
        "provider": provider or "unavailable", "symbol": instrument.symbol,
        "fetched_count": fetched, "inserted_count": inserted, "updated_count": updated,
        "target_received": target_received, "expected_data_date": target,
        "missing_session_count": len(missing), "page_count": pages,
        "message": (f"JP completed daily sessions verified: {len(sessions) - len(missing)}/{len(sessions)}."),
        "limitations": list(dict.fromkeys(limitations)),
    }


@exchange_calendar_read_scope()
def read_daily_rows(db: Session, *, symbol: str, from_date: date | None = None,
                    to_date: date | None = None, limit: int = 500, offset: int = 0,
                    requested_at: datetime | None = None) -> list[JPDailyPriceRead]:
    if not 1 <= limit <= 5000 or offset < 0 or limit + offset > 5000:
        raise ValueError("JP resolved daily pagination exceeds the 5000-bar bound")
    now = requested_at or datetime.now(timezone.utc)
    completed = expected_jp_daily_price_date(now=now)
    expected = min(previous_jp_trading_day(to_date, include_value=True), completed) if to_date else completed
    start = from_date or min(
        expected - timedelta(days=3649),
        chart_sessions(target=expected, timeframe="daily", bars=limit + offset)[-1],
    )
    if start > expected:
        return []
    try:
        instrument = read_jp_instrument(db, symbol)
    except MissingJPInstrument:
        return []
    platform = JPDailyPlatform(db)
    pages = []
    cursor = expected
    remaining = limit + offset
    while cursor >= start and remaining:
        lower = max(start, cursor - timedelta(days=3649))
        while True:
            try:
                depth = min(remaining, sum(
                    is_jp_trading_day(lower + timedelta(days=day)) for day in range((cursor - lower).days + 1)
                )) if from_date else 1
                result = platform.read(
                    instrument=instrument, start_date=lower, end_date=cursor, requested_at=now,
                    max_bars=remaining, minimum_bars=max(1, depth), allow_partial_fallback=depth > 1,
                )
                break
            except CandidateReadLimitExceeded:
                if lower == cursor:
                    raise
                lower = cursor - (cursor - lower) // 2
        health = result.resolved.health
        limitations = tuple(dict.fromkeys((*result.limitations, *health.limitations)))
        pages.extend((b, health, limitations) for b in reversed(result.resolved.bars))
        remaining -= len(result.resolved.bars)
        cursor = previous_jp_trading_day(lower, include_value=False)
    selected = pages[offset:offset + limit]
    if not selected:
        return []
    ids = tuple(b.lineage.observation_id for b, _, _ in selected)
    with db.no_autoflush:
        row_ids = dict(db.query(JPBarEvidence.observation_id, JPBarEvidence.id).filter(JPBarEvidence.observation_id.in_(ids)).all())
    rows = []
    for bar, health, limitations in selected:
        fetched = bar.lineage.fetched_at
        rows.append(JPDailyPriceRead(
            id=row_ids[bar.lineage.observation_id], provider=bar.lineage.provider,
            symbol=bar.instrument.symbol, trade_date=bar.end_at.astimezone(JP_MARKET_TIMEZONE).date(),
            currency="JPY", open_price=float(bar.open_price), high_price=float(bar.high_price),
            low_price=float(bar.low_price), close_price=float(bar.close_price), adjusted_close=None,
            trade_volume=int(bar.volume.value) if bar.volume is not None else None,
            raw_payload_hash=bar.lineage.content_hash, fetched_at=fetched,
            created_at=fetched, updated_at=fetched, evidence_id=bar.lineage.observation_id,
            raw_receipt_id=bar.lineage.raw_receipt_id, price_basis=bar.price_basis,
            facts_usable=health.facts_usable, research_usable=health.research_usable,
            resolved_status=health.status.value, limitations=limitations,
        ))
    return rows


def read_daily_context_asset(db: Session, *, symbol: str, label: str, now: datetime):
    rows = read_daily_rows(db, symbol=symbol, limit=2, requested_at=now)
    if not rows:
        return None
    latest = rows[0]
    previous = rows[1] if len(rows) > 1 else None
    if previous and previous.trade_date != previous_jp_trading_day(latest.trade_date, include_value=False):
        previous = None
    expected = expected_jp_daily_price_date(now=now)
    return {
        "id": symbol, "label": label, "price": latest.close_price,
        "change_pct": (latest.close_price - previous.close_price) / previous.close_price * 100 if previous else None,
        "as_of": latest.trade_date.isoformat(), "provider": latest.provider, "currency": "JPY",
        "status": "current" if latest.trade_date == expected and latest.research_usable else latest.resolved_status or "unknown", "source_url": None,
        "evidence_id": latest.evidence_id, "price_basis": latest.price_basis,
        "facts_usable": latest.facts_usable, "research_usable": latest.research_usable,
        "limitations": list(latest.limitations),
    }


class _SnapshotRepository:
    def __init__(self, rows):
        self.rows = rows

    def load_daily_bars(self, query):
        rows = [r for r in self.rows if query.start_date <= r[0].trade_date <= query.end_date]
        return JPDailyBarRepository.decode_rows(query, rows)


@exchange_calendar_read_scope()
def read_overview_rows(db: Session, *, expected_trade_date: date, requested_at: datetime | None = None,
                       symbols: set[str] | None = None):
    now = requested_at or datetime.now(timezone.utc)
    snapshots = JPDailyBarRepository(db).load_recent_by_instrument(
        available_at=now, through_date=expected_trade_date, symbols=symbols,
    )
    with db.no_autoflush:
        query = db.query(JPStockMaster).filter_by(is_active=True, asset_type="stock")
        if symbols is not None:
            query = query.filter(JPStockMaster.symbol.in_(symbols))
        masters = {m.symbol: m for m in query.all()}
    result = {}
    for instrument, raw_rows in snapshots:
        master = masters.get(instrument.symbol)
        if (master is None or master.currency != "JPY" or instrument.venue != "XJPX"
                or instrument.instrument_type.value != "stock"):
            continue
        start = max(min(row[0].trade_date for row in raw_rows), expected_trade_date - timedelta(days=3649))
        if start > expected_trade_date:
            continue
        requirement = JPDailyPlatform.requirement(
            instrument=instrument, start_date=start, end_date=expected_trade_date,
            requested_at=now, max_bars=2,
        )
        resolved = MarketDataGateway().resolve_bars(
            requirement, reader=JPDailyCandidateReader(db, repository=_SnapshotRepository(raw_rows)),
        )
        bars = tuple(reversed(resolved.resolved.bars))
        if not bars:
            continue
        ids = {row[0].observation_id: row[0].id for row in raw_rows}
        result[instrument.symbol] = [{
            "price_id": ids[bar.lineage.observation_id], "symbol": instrument.symbol,
            "trade_date": bar.end_at.astimezone(JP_MARKET_TIMEZONE).date(),
            "close_price": float(bar.close_price), "adjusted_close": None,
            "trade_volume": int(bar.volume.value) if bar.volume else None,
            "provider": bar.lineage.provider, "fetched_at": bar.lineage.fetched_at,
            "security_name": master.security_name, "sector_33_name": master.sector_33_name,
            "date_rank": index + 1, "evidence_id": bar.lineage.observation_id,
        } for index, bar in enumerate(bars)]
    return result
