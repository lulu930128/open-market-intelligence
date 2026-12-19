"""Cache-only persistence access for revisioned research geometry."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from hashlib import sha256
import json

from sqlalchemy import case, func, inspect
from sqlalchemy.orm import Session, defer

from app.db.models import StockMaster, TaiwanPriceMapSnapshot, TaiwanTechnicalInputRevision
from app.market.stock_price_map_schemas import METHODOLOGY_VERSION
from app.market.tw_universe import list_taiwan_stock_universe


def superseded_regular_map_tokens(db: Session, *, stock_ids, basis_date: date, cutoff: datetime) -> set[str]:
    """Find daily publications that kept early scope despite an eligible full-day receipt."""
    from app.db.models import MarketDailyPrice as Price
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.taiwan_rules import TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE, taiwan_daily_price_release_at

    if not stock_ids or cutoff < taiwan_daily_price_release_at(basis_date):
        return set()
    # Cheap discovery only. Use the canonical reader, not storage flags, for
    # actual eligibility. Do not load every map or invalidate the whole roster.
    early = TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE
    mixed = db.query(Price.stock_id).filter(
        Price.trade_date == basis_date, Price.stock_id.in_(stock_ids),
        Price.release_status.in_((early, "released")),
    ).group_by(Price.stock_id).having(func.count(func.distinct(Price.release_status)) == 2).all()
    if not mixed:
        return set()
    table = TaiwanPriceMapSnapshot
    rows = db.query(table.stock_id, table.claim_token, table.payload_json).filter(
        table.timeframe == "daily", table.basis_date == basis_date,
        table.status.in_(("ready", "empty", "partial")), table.published_at <= cutoff,
        table.stock_id.in_([stock_id for stock_id, in mixed]))
    pending = {}
    for stock_id, token, raw in rows:
        try:
            reference = json.loads(raw or "{}").get("reference") or {}
            if reference.get("release_status") == early and reference.get("trade_date") == str(basis_date):
                pending[stock_id] = token
        except (ValueError, TypeError, AttributeError):
            continue
    symbols = tuple(pending)
    repository = TaiwanOfficialDailyBarRepository(db, available_at=cutoff)
    changed = set()
    for start in range(0, len(symbols), 500):
        daily = repository.load_market_universe(trade_date=basis_date, symbols=symbols[start:start + 500])
        changed.update(pending[bar.instrument.symbol] for bar in daily.bars)
    return changed


def read_price_map_publication_targets(db: Session, *, timeframe: str, stock_ids) -> dict[str, date | None]:
    snapshot = TaiwanPriceMapSnapshot
    payload = case((func.json_valid(snapshot.payload_json) == 1, snapshot.payload_json))
    target = func.json_extract(payload, "$.candidate.target_trade_date")
    rows = db.query(snapshot.claim_token, target).filter(
        snapshot.timeframe == timeframe, snapshot.stock_id.in_(stock_ids)).all()
    targets = {}
    for token, value in rows:
        try:
            targets[token] = date.fromisoformat(value) if value else None
        except (ValueError, TypeError):
            targets[token] = None
    return targets


def price_map_target_state_changed(target_trade_date: date | None, published_at: datetime | None, cutoff: datetime) -> bool:
    from app.market.next_session_plan import _target_session_state
    from app.market.trading_calendar import TAIWAN_TZ
    if published_at is None:
        return False
    published = published_at if published_at.tzinfo else published_at.replace(tzinfo=timezone.utc)
    return _target_session_state(target_trade_date, published.astimezone(TAIWAN_TZ)) != _target_session_state(
        target_trade_date, cutoff.astimezone(TAIWAN_TZ))


def read_price_map_dependency_fingerprint(db: Session, *, stock_id: str, timeframe: str,
        basis_date: date, parameters, cutoff: datetime) -> str:
    """Read the Bar/next-session/report input windows outside writer admission.

    The universe-wide revision wakes the producer. Only selected price values,
    qualification, event adjustments and the applicable calendar enter this
    digest. A read clock, file rewrite or unrelated stock is not a dependency.
    """
    from app.market.next_session_plan import HISTORY_LIMIT, _target_session_state, next_taiwan_trading_day
    from app.market.technical_evidence import (ADVANCED_ALGORITHM_VERSION, INDICATOR_ALGORITHM_VERSION,
        daily_research_seed_bars, period_research_input_requirement)
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_technical_service import INPUT_QUALITY_VERSION

    daily_limit = max(HISTORY_LIMIT, max(parameters.ma_windows) + 5)
    windows = [("1d", max(daily_limit, daily_research_seed_bars(parameters))
                if timeframe == "daily" else daily_limit)]
    if timeframe != "daily":
        windows.append(({"weekly": "1w", "monthly": "1mo"}[timeframe],
                        period_research_input_requirement(parameters)["read_limit"]))
    parts = []
    stock = db.query(StockMaster.market, StockMaster.instrument_type).filter_by(stock_id=stock_id).first()
    target = None
    for interval, limit in windows:
        series = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval=interval, limit=limit,
            to_time=datetime.combine(basis_date, time.max, TAIWAN_TZ), requested_at=cutoff,
            include_partial=False, allow_early_regular=interval == "1d", price_view="analysis",
            analysis_anchor=basis_date)
        if interval == "1d" and series.bars:
            latest = series.bars[-1].start_at.astimezone(TAIWAN_TZ).date()
            target = next_taiwan_trading_day(latest, include_value=False)
        parts.append({
            "bars": series.identity.series_fingerprint, "interval": interval,
            "states": [s.model_dump(mode="json") for s in series.bar_states],
            "days": [(s.trade_date, s.state, s.market_open, s.instrument_status, s.expected_session,
                      s.blockers, s.limitations) for s in series.day_states],
            "basis_revision": (series.analysis_basis or {}).get("revision"),
            "expected_sessions": series.expected_sessions, "history": series.history.history_status,
            "aggregation": series.aggregation_version, "limitations": series.limitations,
        })
    if timeframe == "daily":
        # Only the daily report includes institutional net and the margin
        # balance change in its returned fields. Use the same PIT selector.
        from app.market.technical_report import _daily_context, _margin_balance_change
        context = _daily_context(db, stock_id, parameters=parameters, to_date=basis_date,
                                 requested_at=cutoff, include_indicator=False)
        net, margin = context["institutional"], context["margin"]
        parts.append({"institutional_net": net.total_institutional_net if net else None,
                      "margin_balance_change": _margin_balance_change(margin)})
    return sha256(json.dumps([stock_id, list(stock) if stock else None, basis_date, timeframe,
                              target, _target_session_state(target, cutoff.astimezone(TAIWAN_TZ)),
                              parameters.revision, METHODOLOGY_VERSION,
                              INDICATOR_ALGORITHM_VERSION, ADVANCED_ALGORITHM_VERSION, INPUT_QUALITY_VERSION, parts],
                             default=str, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_price_map_external_revision() -> str:
    from app.market.tw_corporate_events import taiwan_corporate_event_semantic_revision
    from app.market.exchange_calendar_cache import exchange_calendar_semantic_revision
    from app.market.technical_evidence import ADVANCED_ALGORITHM_VERSION, INDICATOR_ALGORITHM_VERSION
    from app.market.tw_bar_aggregation import TAIWAN_BAR_AGGREGATION_VERSION
    from app.market.tw_technical_service import INPUT_QUALITY_VERSION
    from app.market.tw_corporate_events import ANALYSIS_PRICE_ALGORITHM
    from app.market.trading_calendar import TAIWAN_MARKET_HOLIDAYS, TAIWAN_EMERGENCY_MARKET_CLOSURES
    return sha256(json.dumps({"corporate": taiwan_corporate_event_semantic_revision(
        event_types={"ex_dividend", "capital_reduction", "price_basis_change", "suspension", "resume"}),
        "algorithms": [INDICATOR_ALGORITHM_VERSION, ADVANCED_ALGORITHM_VERSION, TAIWAN_BAR_AGGREGATION_VERSION, ANALYSIS_PRICE_ALGORITHM],
        "input_quality": INPUT_QUALITY_VERSION,
        "calendar_builtin": {
            str(year): {day.isoformat(): name for day, name in holidays.items()}
            for year, holidays in TAIWAN_MARKET_HOLIDAYS.items()
        },
        "calendar_emergency": {
            day.isoformat(): {"name": item.name, "reason_code": item.reason_code, "source": item.source}
            for day, item in TAIWAN_EMERGENCY_MARKET_CLOSURES.items()
        },
        "calendar": exchange_calendar_semantic_revision("tw")},
        sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()


def snapshot_matches(row: TaiwanPriceMapSnapshot, *, input_revision: int, parameter_revision: str, corporate_revision: str, basis_date: date) -> bool:
    return (row.input_revision == input_revision
            and row.parameter_revision == parameter_revision
            and row.corporate_revision == corporate_revision
            and row.basis_date == basis_date
            and row.methodology_version == METHODOLOGY_VERSION)


def published_snapshot_matches(db: Session, row: TaiwanPriceMapSnapshot, *, payload: dict,
        input_revision: int, parameter_revision: str, corporate_revision: str, basis_date: date,
        cutoff: datetime, parameters=None) -> bool:
    """A selected research read can verify a dirty header against the published inputs, without changing it."""
    if (row.status not in {"ready", "partial", "empty"} or row.basis_date != basis_date
            or row.parameter_revision != parameter_revision or row.methodology_version != METHODOLOGY_VERSION
            or row.published_at is None):
        return False
    published = row.published_at if row.published_at.tzinfo else row.published_at.replace(tzinfo=timezone.utc)
    if published > cutoff:
        return False
    candidate = payload.get("candidate")
    target = candidate.get("target_trade_date") if isinstance(candidate, dict) else None
    try:
        target_day = date.fromisoformat(target) if target is not None else None
    except (ValueError, TypeError):
        return False
    if price_map_target_state_changed(target_day, published, cutoff):
        return False
    if row.input_revision == input_revision and row.corporate_revision == corporate_revision:
        return True
    fingerprint = payload.get("dependency_fingerprint")
    if not fingerprint:
        return False
    if parameters is None:
        from app.market.technical_parameters import get_technical_analysis_parameters
        parameters = get_technical_analysis_parameters()
    if parameters.revision != parameter_revision:
        return False
    actual = read_price_map_dependency_fingerprint(db, stock_id=row.stock_id, timeframe=row.timeframe,
        basis_date=basis_date, cutoff=cutoff, parameters=parameters)
    if actual != fingerprint or corporate_revision != read_price_map_external_revision():
        return False
    # SQLite reads outside an explicit read transaction may see a correction
    # during the proof. Recheck the scalar directly, bypassing ORM identity caching.
    generation = db.query(TaiwanTechnicalInputRevision.generation).filter_by(stock_id=row.stock_id).scalar()
    return (generation or 0) == input_revision


def snapshot_storage_available(db: Session) -> bool:
    inspector = inspect(db.connection())
    if not all(inspector.has_table(name) for name in (
        "taiwan_price_map_snapshot", "taiwan_technical_input_revision",
    )):
        return False
    # Metadata creation alone does not install the transactional invalidation contract.
    if db.bind.dialect.name == "sqlite":
        from sqlalchemy import text
        return db.execute(text("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='tr_tw_technical_market_daily_price_update'")).first() is not None
    return db.bind.dialect.name == "postgresql"


def read_input_revisions(db: Session, stock_ids: list[str]) -> dict[str, int]:
    if len(stock_ids) > 5000:
        raise ValueError("Technical revision read exceeds bounded universe")
    rows = db.query(TaiwanTechnicalInputRevision).filter(TaiwanTechnicalInputRevision.stock_id.in_(stock_ids)).all()
    return {row.stock_id: row.generation for row in rows}


def read_price_map_snapshots(db: Session, stock_ids: list[str], timeframe: str, *, include_payload: bool = True) -> dict[str, TaiwanPriceMapSnapshot]:
    if len(stock_ids) > 5000:
        raise ValueError("Price Map snapshot read exceeds bounded universe")
    query = db.query(TaiwanPriceMapSnapshot)
    if not include_payload:
        query = query.options(defer(TaiwanPriceMapSnapshot.payload_json))
    return {row.stock_id: row for row in query.filter(
        TaiwanPriceMapSnapshot.stock_id.in_(stock_ids),
        TaiwanPriceMapSnapshot.timeframe == timeframe,
    ).all()}


def read_screening_payloads(db, headers, *, timeframe, revisions, parameters, external, basis):
    """Skip stale geometry and never combine a replacement with an older header."""
    from sqlalchemy import select
    table = TaiwanPriceMapSnapshot
    ids = [symbol for symbol, row in headers.items()
           if row.status in {"ready", "empty"} and snapshot_matches(
               row, input_revision=revisions.get(symbol, 0), parameter_revision=parameters.revision,
               corporate_revision=external, basis_date=basis)]
    if not ids:
        return {}
    if len(ids) > 5000:
        raise ValueError("Price Map snapshot read exceeds bounded universe")
    rows = db.execute(select(table.stock_id, table.claim_token, table.published_at, table.payload_json)
                      .where(table.timeframe == timeframe, table.stock_id.in_(ids)))
    return {symbol: payload for symbol, token, published, payload in rows
            if token == headers[symbol].claim_token and published == headers[symbol].published_at}


def read_price_map_universe(db: Session, *, markets: tuple[str, ...] = ("TWSE", "TPEX"), stock_ids: tuple[str, ...] = ()) -> list[StockMaster]:
    rows = list_taiwan_stock_universe(db, markets=markets, stock_ids=stock_ids)
    if len(rows) > 5000:
        raise ValueError("Price Map universe exceeds 5000; specify a bounded universe")
    return rows
