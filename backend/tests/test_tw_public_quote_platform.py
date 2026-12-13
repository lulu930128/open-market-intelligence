from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import inspect
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    DataQualityCheck,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
    TaiwanCurrentBreadthSnapshot,
    TaiwanStockQuoteSnapshot,
)
from app.market import intraday
from app.market.providers.tw_public_quote import (
    TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR,
    parse_twse_mis_quote_payload,
    quote_observation_from_twse_mis,
)
from app.market.public_quote_acquisition import (
    TaiwanPublicQuoteAcquisitionExecutor,
)
from app.market.public_quote_platform import (
    acquire_taiwan_session_close,
    acquire_taiwan_public_last_trade_quote,
    project_taiwan_public_last_trade_quote,
    project_taiwan_session_close,
    read_taiwan_public_last_trade_quote,
    read_taiwan_session_close,
)
from app.market.public_quote_repository import TaiwanPublicQuoteRepository
from app.market.quote_depth import read_taiwan_quote_evidence_projection
from app.market.schemas import TaiwanStockQuoteDepthRead
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_realtime_capabilities import TW_REALTIME_SOURCE_BINDINGS
from app.market.daily_ohlcv_acquisition import TaiwanOfficialDailyAcquisitionExecutor
from app.market.daily_ohlcv_platform import refresh_taiwan_official_daily_venue
from app.market.providers.tw_official_daily import TWSE_RWD_DAILY_RESOURCE_ID
from app.market_data.contracts import (
    AuthorityClass,
    BreadthPriceState,
    DatasetHealthStatus,
    InstrumentKey,
    InstrumentType,
    Market,
    MarketSession,
    ObservationState,
    ResolvedEvidenceStatus,
    SourceLineage,
    TradeObservationState,
)
from app.market_data.policies import RealtimePolicy
from app.routers import tw_public_quotes


FIXTURE_PATH = (
    Path(__file__).parent
    / "fixtures"
    / "tw_market_data"
    / "twse_mis_public_quote_actual_20260825.json"
)


class FakeResponse:
    def __init__(self, raw_text: str, *, status_code: int = 200) -> None:
        self.text = raw_text
        self.status_code = status_code
        self.headers = {"content-type": "application/json;charset=UTF-8"}
        self.url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = Session(engine)
    session.add_all(
        [
            StockMaster(
                stock_id="2330",
                stock_name="台積電",
                market="TWSE",
                instrument_type="stock",
            ),
            StockMaster(
                stock_id="6173",
                stock_name="信昌電",
                market="TPEX",
                instrument_type="stock",
            ),
            StockMaster(
                stock_id="3711",
                stock_name="日月光投控",
                market="TWSE",
                instrument_type="stock",
            ),
        ]
    )
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _records() -> dict[str, dict]:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return {item["stock_id"]: item for item in payload["records"]}


def _raw(record: dict) -> str:
    raw = base64.b64decode(record["raw_text_base64"]).decode("utf-8")
    assert hashlib.sha256(raw.encode("utf-8")).hexdigest() == record["sha256"]
    return raw


def _raw_with_message_updates(record: dict, **updates: str) -> str:
    payload = json.loads(_raw(record))
    payload["msgArray"][0].update(updates)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _instrument(record: dict) -> InstrumentKey:
    return InstrumentKey(
        market=Market.TW,
        symbol=record["stock_id"],
        instrument_type=InstrumentType.STOCK,
        venue=record["venue"],
    )


def _executor(raw_text: str, received_at: datetime) -> TaiwanPublicQuoteAcquisitionExecutor:
    return TaiwanPublicQuoteAcquisitionExecutor(
        fetchers={
            TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.resource_id: (
                lambda _route, _instrument: FakeResponse(raw_text)
            )
        },
        clock=lambda: received_at,
    )


def test_actual_twse_and_tpex_payloads_preserve_trade_vs_indicative_semantics() -> None:
    records = _records()
    twse = records["2330"]
    twse_received = datetime.fromisoformat(twse["received_at"])
    twse_message = parse_twse_mis_quote_payload(
        _raw(twse),
        target_symbol="2330",
    )
    twse_quote = quote_observation_from_twse_mis(
        instrument=_instrument(twse),
        message=twse_message,
        session=MarketSession.POST_CLOSE,
        received_at=twse_received,
        fetched_at=twse_received,
        content_hash=twse["sha256"],
    )
    assert twse_quote.last_trade_price == Decimal("2400.0000")
    assert twse_quote.trade_state is TradeObservationState.TRADE_OBSERVED
    assert twse_quote.last_trade_quantity is not None
    assert twse_quote.last_trade_quantity.original_value == Decimal("2997")
    assert twse_quote.cumulative_quantity is not None
    assert twse_quote.cumulative_quantity.value == Decimal("12789000")
    assert twse_quote.lineage.event_at == datetime.fromisoformat(
        twse["event_time"]
    )
    assert twse_quote.lineage.received_at == twse_received
    assert twse_quote.lineage.content_hash == twse["sha256"]

    tpex = records["6173"]
    tpex_received = datetime.fromisoformat(tpex["received_at"])
    tpex_quote = quote_observation_from_twse_mis(
        instrument=_instrument(tpex),
        message=parse_twse_mis_quote_payload(
            _raw(tpex),
            target_symbol="6173",
        ),
        session=MarketSession.PRE_OPEN,
        received_at=tpex_received,
        fetched_at=tpex_received,
        content_hash=tpex["sha256"],
    )
    assert tpex_quote.state is ObservationState.INDICATIVE
    assert tpex_quote.trade_state is TradeObservationState.INDICATIVE_OBSERVED
    assert tpex_quote.last_trade_price is None
    assert tpex_quote.previous_close == Decimal("221.0000")
    assert tpex_quote.cumulative_quantity is not None
    assert tpex_quote.cumulative_quantity.value == 0


def test_actual_quote_acquires_persists_rereads_and_skips_second_prefer_live_call(
    db: Session,
) -> None:
    record = _records()["2330"]
    raw_text = _raw(record)
    requested_at = datetime(2026, 8, 25, 13, 29, 55, tzinfo=TAIWAN_TZ)
    received_at = datetime(2026, 8, 25, 5, 30, 1, tzinfo=timezone.utc)

    first = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=requested_at,
        acquisition=_executor(raw_text, received_at),
    )

    assert first.acquisition.external_calls == 1
    assert first.persistence.committed
    assert first.resolved.health.status is ResolvedEvidenceStatus.SELECTED
    assert first.resolved.quote is not None
    assert first.resolved.quote.last_trade_price == Decimal("2400.0000")
    assert first.resolved.quote.lineage.cache_hit
    assert first.resolved.quote.lineage.raw_receipt_id == "raw_fetch_result:1"
    assert db.query(SourceRegistry).count() == 1
    assert db.query(RawFetchResult).count() == 1
    assert db.query(TaiwanStockQuoteSnapshot).count() == 1
    assert db.query(DataQualityCheck).count() == 1
    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert row.source_id is not None
    assert row.raw_result_id is not None
    assert row.received_at is not None
    assert row.market_session == "closing_auction"
    assert row.observation_state == "available"
    assert row.trade_state == "trade_observed"

    projection = project_taiwan_public_last_trade_quote(first)
    assert projection["contract_version"] == "omi.market.tw_public_quote_projection.v1"
    assert projection["last_trade_price"] == 2400.0
    assert projection["actual_trade_occurred"] is True
    assert projection["last_trade_is_current_session"] is True
    assert projection["cumulative_volume_lots"] == 12789
    assert projection["last_trade_volume_lots"] == 2997
    assert projection["depth_available"] is False
    assert projection["freshness"]["status"] == "live"
    assert projection["resolved_health"]["selected_provider"] == "twse_mis"

    calls = 0

    def forbidden_fetch(_route, _instrument):
        nonlocal calls
        calls += 1
        raise AssertionError("fresh persisted quote must satisfy prefer_live")

    second = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 13, 30, 2, tzinfo=TAIWAN_TZ),
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(
            fetchers={
                TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.resource_id: forbidden_fetch
            }
        ),
    )
    assert calls == 0
    assert not second.acquisition.attempted
    assert second.acquisition.limitations == ("PRE_RESOLUTION_SATISFIED",)
    assert db.query(RawFetchResult).count() == 1


def test_intraday_projection_keeps_bars_and_resolved_current_trade_separate(
    db: Session,
) -> None:
    record = _records()["2330"]
    quote_result = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 13, 29, 55, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 5, 30, 1, tzinfo=timezone.utc),
        ),
    )
    original_points = [
        {
            "time": "2026-08-25T13:29:00+08:00",
            "price": 2395.0,
            "volume": 1000,
        }
    ]
    projected = intraday._apply_platform_quote_contract(
        {
            "stock_id": "2330",
            "symbol": "2330.TW",
            "source": "nstock_minute_stock_data",
            "point_count": 1,
            "points": [dict(original_points[0])],
        },
        quote_result,
    )

    assert projected["points"] == original_points
    assert projected["point_count"] == 1
    assert projected["provider"] == "nstock"
    assert projected["price_provider"] == "nstock"
    assert projected["volume_provider"] == "nstock"
    assert projected["current_trade_available"] is True
    assert projected["latest_actual_trade_price"] == 2400.0
    assert projected["current_price_applied_to_history"] is False
    assert projected["lag_seconds"] == 60.0
    assert [
        item["domain"] for item in projected["source_components"]
    ] == ["price_bars", "bar_volume", "current_trade"]
    assert projected["canonical_observation"]["last_trade_price"] == "2400.0"
    assert projected["resolution"]["health"]["status"] == "selected"
    assert projected["acquisition_policy"] == "prefer_live"


def test_intraday_production_path_no_longer_uses_mis_quote_as_bar_fallback() -> None:
    source = inspect.getsource(intraday._load_intraday_trend_uncached)
    attach_source = inspect.getsource(intraday._attach_cached_public_quote)
    assert "_attach_cached_public_quote" in source
    assert "_fetch_mis_message" not in source
    assert "_fetch_mis_snapshot" not in source
    assert "_apply_mis_volume_adjustment" not in source
    assert "read_taiwan_session_close" in attach_source
    assert "read_taiwan_public_last_trade_quote" in attach_source
    assert "acquire_taiwan_public_last_trade_quote" not in attach_source


def test_cache_only_read_never_acquires_and_reports_stale_truthfully(
    db: Session,
) -> None:
    record = _records()["2330"]
    acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 13, 29, 55, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 5, 30, 1, tzinfo=timezone.utc),
        ),
    )

    result = read_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 14, 0, tzinfo=TAIWAN_TZ),
    )
    assert result.requirement.realtime_policy is RealtimePolicy.CACHE_ONLY
    assert result.requirement.bounds.max_external_calls == 0
    assert not result.acquisition.attempted
    assert result.resolved.health.status is ResolvedEvidenceStatus.STALE
    assert result.resolved.quote is not None
    assert result.dataset_health is not None
    assert result.dataset_health.status is DatasetHealthStatus.STALE


def test_require_live_post_close_is_zero_io_and_policy_unsatisfied(
    db: Session,
) -> None:
    calls = 0

    def forbidden_fetch(_route, _instrument):
        nonlocal calls
        calls += 1
        raise AssertionError("post-close require_live must not call MIS")

    result = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.REQUIRE_LIVE,
        requested_at=datetime(2026, 8, 25, 14, 0, tzinfo=TAIWAN_TZ),
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(
            fetchers={
                TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.resource_id: forbidden_fetch
            }
        ),
    )
    assert calls == 0
    assert result.resolved.health.status is ResolvedEvidenceStatus.POLICY_UNSATISFIED
    assert not result.acquisition.attempted
    assert "SESSION_NOT_SUPPORTED_BY_RESOURCE" in result.acquisition.limitations
    assert db.query(RawFetchResult).count() == 0


def test_session_close_reuses_receipt_and_quote_upsert_then_survives_cold_read(
    db: Session,
) -> None:
    record = _records()["2330"]
    raw_text = _raw(record)

    resolving = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 31, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            raw_text,
            datetime(2026, 8, 25, 5, 31, tzinfo=timezone.utc),
        ),
    )
    resolving_projection = project_taiwan_session_close(resolving)
    assert resolving_projection["status"] == "resolving"
    assert resolving_projection["available"] is False
    assert resolving_projection["candidate_price"] == 2400.0
    assert db.query(RawFetchResult).count() == 1
    assert db.query(TaiwanStockQuoteSnapshot).count() == 1
    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert row.market_session == "closing_auction"
    assert row.session_phase == "closing_auction"

    finalized = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            raw_text,
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(finalized)
    assert finalized.resolved.health.status is ResolvedEvidenceStatus.SELECTED
    assert projection["status"] == "session_final"
    assert projection["available"] is True
    assert projection["price"] == 2400.0
    assert projection["closing_match_volume_lots"] == 2997
    assert projection["closing_match_volume_shares"] == 2_997_000
    assert projection["session_cumulative_volume_lots"] == 12_789
    assert projection["session_cumulative_volume_shares"] == 12_789_000
    assert projection["session_cumulative_volume_trade_date"] == datetime(
        2026, 8, 25
    ).date()
    assert projection["volume_status"] == "session_final"
    assert projection["volume_provider"] == "twse_mis"
    assert projection["volume_source"] == "twse_mis_quote_depth"
    assert projection["session_cumulative_volume_source_field"] == "v"
    assert projection["trade_date"] == datetime(2026, 8, 25).date()
    assert projection["event_time"] == datetime(
        2026, 8, 25, 13, 30, tzinfo=TAIWAN_TZ
    )
    assert projection["confirmed_at"] == datetime(
        2026, 8, 25, 5, 34, tzinfo=timezone.utc
    )
    assert projection["official_daily"] is False
    assert projection["reconciliation_status"] == "pending"
    assert db.query(RawFetchResult).count() == 2
    assert db.query(TaiwanStockQuoteSnapshot).count() == 1
    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert row.market_session == "closing_auction"
    assert row.raw_result_id == 2

    intraday_projection = intraday._apply_platform_quote_contract(
        {
            "stock_id": "2330",
            "symbol": "2330.TW",
            "source": "unavailable",
            "point_count": 0,
            "points": [],
        },
        finalized,
    )
    assert intraday_projection["trade_date"] == datetime(2026, 8, 25).date()
    assert intraday_projection["current_trade_available"] is True
    assert intraday_projection["current_observation"]["value"] == 2400.0
    assert intraday_projection["current_observation"]["price_semantics"] == (
        "completed_session_close"
    )
    assert intraday_projection["current_observation"]["freshness_status"] == (
        "session_final"
    )
    assert intraday_projection["source_components"][-1]["domain"] == (
        "session_close"
    )

    db.expire_all()
    cold = read_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 14, 0, tzinfo=TAIWAN_TZ),
    )
    cold_projection = project_taiwan_session_close(cold)
    assert cold.requirement.realtime_policy is RealtimePolicy.CACHE_ONLY
    assert cold.acquisition.external_calls == 0
    assert cold_projection["status"] == "session_final"
    assert cold_projection["price"] == 2400.0

    outward = read_taiwan_quote_evidence_projection(
        db=db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 14, 0, tzinfo=TAIWAN_TZ),
    )
    assert outward["price_available"] is True
    assert outward["last_price"] == 2400.0
    assert outward["quote_semantics"] == "completed_session_close"
    assert outward["official_close_status"] == "pending"
    assert outward["official_close_available"] is False
    public_outward = TaiwanStockQuoteDepthRead.model_validate(outward)
    assert public_outward.session_close_available is True
    assert public_outward.session_close_status == "session_final"
    assert public_outward.session_close_price == 2400.0
    assert public_outward.session_close_trade_date == datetime(2026, 8, 25).date()
    assert outward["data_core_components"]["quote.session_close"]["status"] == (
        "session_final"
    )


def _persist_breadth_trade(db: Session, *, received_at: datetime) -> TaiwanCurrentBreadthSnapshot:
    event_at = received_at.replace(hour=13, minute=30, second=0)
    source = SourceRegistry(source_name="twse_mis_live_breadth", source_type="http",
                            category="market_data", parser_type="test")
    db.add(source)
    db.flush()
    raw = RawFetchResult(source_id=source.id, fetched_at=received_at.astimezone(timezone.utc),
                         content_hash="breadth-trade", parser_version="test", raw_text="{}")
    db.add(raw)
    db.flush()
    state = BreadthPriceState(
        trade_date=event_at.date(), price=Decimal("178"), price_as_of=event_at,
        lineage=SourceLineage(provider="twse_mis", source=source.source_name,
                              authority=AuthorityClass.EXCHANGE, raw_contract_version="test",
        event_at=event_at, received_at=received_at.astimezone(timezone.utc),
        fetched_at=received_at.astimezone(timezone.utc),
                              raw_receipt_id=f"raw_fetch_result:{raw.id}", content_hash=raw.content_hash),
    )
    row = TaiwanCurrentBreadthSnapshot(
        source_id=source.id, raw_result_id=raw.id, provider="twse_mis", source=source.source_name,
        authority="exchange", raw_contract_version="test", venue="TWSE", trade_date=event_at.date(),
        event_at=event_at, received_at=received_at.astimezone(timezone.utc),
        fetched_at=received_at.astimezone(timezone.utc),
        session="closing_auction", scope="full_market", universe_source="test",
        universe_count=1, advance_count=1, decline_count=0, unchanged_count=0,
        observation_state="available", price_semantics="current_last_trade_vs_reference",
        price_states_json=json.dumps({"2330": state.model_dump(mode="json")}),
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("minute,second,final", [(32, 47, False), (33, 1, True)])
def test_breadth_actual_trade_close_uses_persisted_confirmation(db: Session, minute, second, final) -> None:
    received = datetime(2026, 8, 25, 13, minute, second, tzinfo=TAIWAN_TZ)
    _persist_breadth_trade(db, received_at=received)
    now = received.replace(hour=14, minute=0, second=0)
    result = read_taiwan_session_close(db, stock_id="2330", requested_at=now)
    projection = project_taiwan_session_close(result)
    assert projection["available"] is final
    assert (projection["status"] == "session_final") is final
    assert result.acquisition.external_calls == 0
    candidates = TaiwanPublicQuoteRepository(db).load_quote_candidates(
        _instrument(_records()["2330"]), trade_date=now.date(), requested_at=now,
        allowed_sessions=(MarketSession.CLOSING_AUCTION, MarketSession.POST_CLOSE),
    )
    assert candidates[0].observation.last_trade_price == Decimal("178")
    assert candidates[0].confirmed_at == received


def test_breadth_cannot_forge_confirmation_or_be_seen_before_receipt(db: Session) -> None:
    received = datetime(2026, 8, 25, 13, 32, 47, tzinfo=TAIWAN_TZ)
    row = _persist_breadth_trade(db, received_at=received)
    from app.market.public_quote_repository import read_current_stock_price_states
    assert read_current_stock_price_states(db, venue="TWSE", requested_at=received.replace(minute=31)) == {}
    state = json.loads(row.price_states_json)
    state["2330"]["lineage"]["fetched_at"] = received.replace(minute=34).isoformat()
    row.price_states_json = json.dumps(state)
    db.commit()
    assert read_current_stock_price_states(db, venue="TWSE", requested_at=received.replace(hour=14)) == {}


def test_today_breadth_survives_two_older_provider_candidates(db: Session) -> None:
    record = _records()["2330"]
    received = datetime.fromisoformat(record["received_at"])
    acquire_taiwan_session_close(db, stock_id="2330", requested_at=received,
                                acquisition=_executor(_raw(record), received))
    original = db.query(TaiwanStockQuoteSnapshot).one()
    values = {column.name: getattr(original, column.name)
              for column in TaiwanStockQuoteSnapshot.__table__.columns if column.name != "id"}
    providers = set()
    for binding in TW_REALTIME_SOURCE_BINDINGS:
        if binding.descriptor.capability_id != TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.capability_id or binding.descriptor.provider_key == "twse_mis":
            continue
        if binding.descriptor.provider_key in providers:
            continue
        providers.add(binding.descriptor.provider_key)
        source = SourceRegistry(source_name=binding.source, source_type=binding.source_type,
                                category="market_data", parser_type=binding.parser_version)
        db.add(source)
        db.flush()
        raw = RawFetchResult(source_id=source.id, fetched_at=received.astimezone(timezone.utc),
                             content_hash="old-provider", parser_version=binding.parser_version)
        db.add(raw)
        db.flush()
        db.add(TaiwanStockQuoteSnapshot(**{**values, "source_id": source.id, "raw_result_id": raw.id,
            "provider": binding.descriptor.provider_key, "source": binding.source,
            "raw_contract_version": binding.parser_version}))
    db.delete(original)
    db.commit()
    now = received.replace(day=26, hour=14, minute=0, second=0)
    _persist_breadth_trade(db, received_at=now.replace(hour=13, minute=33))
    candidates = TaiwanPublicQuoteRepository(db).load_quote_candidates(
        _instrument(record), requested_at=now, max_candidates=2,
    )
    assert len(candidates) == 2
    assert candidates[0].observation.trade_date == now.date()
    result = read_taiwan_public_last_trade_quote(db, stock_id="2330", requested_at=now)
    assert result.resolved.quote.last_trade_price == Decimal("178")


def test_missing_z_retains_original_trade_across_many_receipts(db: Session) -> None:
    from app.market.public_quote_repository import read_current_stock_price_states
    from app.market.providers.twse_mis_current_breadth import _build_payload
    from datetime import timedelta
    record = _records()["2330"]
    start = datetime(2026, 8, 25, 10, 0, tzinfo=TAIWAN_TZ)
    raw = _raw_with_message_updates(record, t="10:00:00", tlong=str(int(start.timestamp() * 1000)), ts="0", z="2400", tv="1", v="10")
    first = acquire_taiwan_public_last_trade_quote(db, stock_id="2330", policy=RealtimePolicy.PREFER_LIVE,
        requested_at=start, acquisition=_executor(raw, start))
    original = first.resolved.quote
    assert original is not None
    for offset in (1, 2, 3):
        now = start + timedelta(minutes=offset)
        raw = _raw_with_message_updates(record, t=now.strftime("%H:%M:%S"), tlong=str(int(now.timestamp()*1000)), ts="0", z="-", tv="0", v="10")
        acquire_taiwan_public_last_trade_quote(db, stock_id="2330", policy=RealtimePolicy.PREFER_LIVE,
            requested_at=now, acquisition=_executor(raw, now))
    db.expire_all()
    result = read_taiwan_public_last_trade_quote(db, stock_id="2330", requested_at=now)
    assert result.resolved.quote.last_trade_price == original.last_trade_price
    assert result.resolved.quote.lineage.event_at == original.lineage.event_at
    assert result.resolved.quote.lineage.raw_receipt_id == original.lineage.raw_receipt_id
    assert result.resolved.quote.latest_observation_lineage.event_at == now
    assert result.resolved.quote.latest_observation_lineage.raw_receipt_id != original.lineage.raw_receipt_id
    assert project_taiwan_public_last_trade_quote(result)["freshness"]["is_stale"]
    states = read_current_stock_price_states(db, venue="TWSE", requested_at=now)
    payload = _build_payload("TWSE", ["2330"], [{"c":"2330", "d":"20260825", "t":"10:03:00", "z":"-", "y":"2390", "ts":"0", "tv":"0", "v":"10"}], 0, prior_states=states)
    assert payload["price_states"]["2330"]["price"] == original.last_trade_price
    assert payload["price_states"]["2330"]["lineage"]["raw_receipt_id"] == original.lineage.raw_receipt_id
    assert original.open_price is not None
    assert payload["price_states"]["2330"]["open_price"] == original.open_price
    assert read_current_stock_price_states(db, venue="TWSE", requested_at=now + timedelta(days=1)) == {}


@pytest.mark.parametrize("legacy", [False, True])
def test_public_quote_projects_actual_ohl_from_same_breadth_receipt(db, legacy):
    from app.market.providers.twse_mis_current_breadth import _build_payload
    from test_tw_breadth_semantics import acquire
    from test_tw_breadth_convergence import NOW, message

    payload = _build_payload("TWSE", ["2330"], [message(z="92.9", o="97.4", h="98.3", l="91.4")], 0)
    if legacy:
        for key in ("open_price", "high_price", "low_price"):
            payload["price_states"]["2330"].pop(key)
    acquire(db, payload, NOW)
    result = read_taiwan_quote_evidence_projection(db=db, stock_id="2330", requested_at=NOW)
    assert tuple(float(result[key]) for key in ("open_price", "high_price", "low_price")) == (97.4, 98.3, 91.4)
    assert float(result["ohlc_summary"]["open"]) == 97.4


def test_recorded_breadth_receipt_delivers_session_bounds_through_native_scheduler(db, tmp_path):
    from contextlib import nullcontext
    from dataclasses import replace
    from app.jobs.exit_plan_scheduler import run_exit_plan_cycle
    from app.market.providers.twse_mis_current_breadth import _build_payload
    from app.research.exit_plan_service import ExitPlanService
    from execution_runtime.application import ExecutionApplication
    from execution_runtime.headless import dispatch
    from execution_runtime.protection import order_terms
    from execution_runtime.runtime import ExecutionRuntime
    from execution_runtime.tests.fake_sdk import ACCOUNT, FakeSession
    from test_tw_current_market_platform import (CurrentBreadthAdapter, _binding, _payload_reader,
        TaiwanCurrentBreadthAcquisitionExecutor, TW_CURRENT_BREADTH_CAPABILITY_ID,
        TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR, refresh_taiwan_current_breadth)

    record = _records()["2330"]
    received = datetime.fromisoformat(record["received_at"])
    msg = parse_twse_mis_quote_payload(_raw(record), target_symbol="2330")
    payload = _build_payload("TWSE", ["2330"], [msg], 0)
    adapter = CurrentBreadthAdapter(_binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
        _payload_reader(payload, [], "archived-mis"), clock=lambda: received)
    refresh_taiwan_current_breadth(db, venue="TWSE", requested_at=received,
        descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,), acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
        completion_clock=lambda: received)
    raw_id = db.query(TaiwanCurrentBreadthSnapshot).one().raw_result_id
    db.commit()
    now = received.replace(minute=41)
    day = now.date().isoformat()
    sdk = FakeSession()
    with ExecutionRuntime(tmp_path / "journal.sqlite", account_id=ACCOUNT, trade_date=day,
            session_factory=lambda: replace(sdk.binding(), trade_date=day), clock=lambda: now, strategy_effects=False) as runtime:
        app = ExecutionApplication(runtime)
        def control(value):
            return dispatch(app, value["request"], selected_account=ACCOUNT)
        order = dict(symbol="2330", action="Buy", condition="CASH", lot="Odd", quantity_shares=50,
            price="2400", protection={"enabled": True, "stop_loss": "2300", "take_profit": "2500", "exit_limit_price": "2300"})
        selection = dict(candidate_id="archived", candidate_revision=1, pending_id="archived",
                         pending_revision=1, pending_digest="a" * 64)
        result = dispatch(app, {"id": "archived", "argv": ["desk-submit", "--order-json", json.dumps(order),
            "--selection-json", json.dumps(selection)]}, selected_account=ACCOUNT)
        sid = result["result"]["execution"]["strategy_id"]
        for _ in range(2):
            cycle = run_exit_plan_cycle(lambda: nullcontext(db), lambda session: ExitPlanService(session, control=control), clock=lambda: now)
            assert cycle["status"] == "DELIVERED"
            assert cycle["protection"][0]["reasons"] == []
        market = runtime.strategy_status(sid)["market_evidence"]
        assert market["source"]["lineage"]["raw_receipt_id"] == f"raw_fetch_result:{raw_id}"
        assert market["limits"] == {"lower": msg["w"], "upper": msg["u"]}
        assert market["market_order_allowed"] is False
        assert order_terms(market, 50, "Sell", now)["price"] == msg["w"]
        with runtime._journal.connection(readonly=True) as con:
            assert con.execute("SELECT COUNT(*) FROM journal WHERE kind='STRATEGY_MARKET_OBSERVED'").fetchone()[0] == 1
        from datetime import timedelta
        now += timedelta(seconds=30)
        renewed = run_exit_plan_cycle(lambda: nullcontext(db), lambda session: ExitPlanService(session, control=control), clock=lambda: now)
        assert renewed["protection"][0]["status"] == "DELIVERED"
        assert runtime.strategy_status(sid)["market_evidence"] == market  # identical validity and provenance
        assert runtime.verify()
        assert len(sdk.broker.attempts) == 1


def test_session_close_candidate_bound_is_applied_after_role_filter(db: Session) -> None:
    record = _records()["2330"]
    acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    close_row = db.query(TaiwanStockQuoteSnapshot).one()
    close_values = {
        column.name: getattr(close_row, column.name)
        for column in TaiwanStockQuoteSnapshot.__table__.columns
        if column.name != "id"
    }
    active_bindings = [
        binding
        for binding in TW_REALTIME_SOURCE_BINDINGS
        if binding.descriptor.capability_id
        == TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.capability_id
        and binding.descriptor.provider_key != close_row.provider
    ][:2]
    for offset, binding in enumerate(active_bindings, start=1):
        source = SourceRegistry(
            source_name=binding.source,
            source_type=binding.source_type,
            category="market_data",
            enabled=True,
            priority=binding.descriptor.priority,
            parser_type=binding.parser_version,
            auth_type=binding.auth_type,
            reliability_level=binding.reliability_level,
        )
        db.add(source)
        db.flush()
        raw = RawFetchResult(
            source_id=source.id,
            fetched_at=datetime(2026, 8, 25, 5, 20 + offset, tzinfo=timezone.utc),
            content_hash=f"active-{offset}",
            parser_version=binding.parser_version,
            raw_text="{}",
        )
        db.add(raw)
        db.flush()
        db.add(
            TaiwanStockQuoteSnapshot(
                **{
                    **close_values,
                    "source_id": source.id,
                    "raw_result_id": raw.id,
                    "provider": binding.descriptor.provider_key,
                    "source": binding.source,
                    "raw_contract_version": binding.parser_version,
                    "market_session": "continuous",
                    "session_phase": "regular_live",
                    "quote_time": datetime(
                        2026, 8, 25, 13, 20 + offset, tzinfo=TAIWAN_TZ
                    ),
                }
            )
        )
    db.commit()

    projection = project_taiwan_session_close(
        read_taiwan_session_close(
            db,
            stock_id="2330",
            requested_at=datetime(2026, 8, 25, 14, 0, tzinfo=TAIWAN_TZ),
        )
    )

    assert projection["status"] == "session_final"
    assert projection["provider"] == "twse_mis"
    assert projection["price"] == 2400.0


def test_session_close_remains_final_before_next_presentation_rollover(
    db: Session,
) -> None:
    record = _records()["2330"]
    requested_at = datetime(2026, 8, 26, 0, 51, tzinfo=TAIWAN_TZ)

    result = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=requested_at,
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 16, 51, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(result)

    assert result.requirement.session is MarketSession.POST_CLOSE
    assert projection["status"] == "session_final"
    assert projection["available"] is True
    assert projection["trade_date"] == datetime(2026, 8, 25).date()
    assert projection["price"] == 2400.0


def test_post_close_receipt_cannot_promote_an_earlier_last_trade(
    db: Session,
) -> None:
    record = _records()["2330"]
    result = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(record, t="13:20:00", **{"%": "13:20:00"}),
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(result)
    assert projection["status"] == "unavailable"
    assert projection["available"] is False
    assert projection["price"] is None
    assert "SESSION_CLOSE_EVENT_TIME_INVALID" in projection["limitations"]
    assert projection["price"] is None
    assert projection["event_time"] == datetime(
        2026, 8, 25, 13, 20, tzinfo=TAIWAN_TZ
    )


def test_post_close_trial_cannot_be_promoted_to_session_close(
    db: Session,
) -> None:
    record = _records()["6173"]
    result = acquire_taiwan_session_close(
        db,
        stock_id="6173",
        requested_at=datetime(2026, 8, 21, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(
                record,
                t="13:30:00",
                ts="1",
                **{"%": "13:30:00"},
            ),
            datetime(2026, 8, 21, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(result)
    assert projection["status"] == "unavailable"
    assert projection["available"] is False


def test_quote_persistence_uses_preopen_event_session_not_request_session(
    db: Session,
) -> None:
    record = _records()["2330"]
    acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 9, 1, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(record, t="08:20:00", **{"%": "08:20:00"}),
            datetime(2026, 8, 25, 1, 1, tzinfo=timezone.utc),
        ),
    )

    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert row.market_session == "pre_open"
    assert row.session_phase == "waiting_preopen"


def test_future_event_time_cannot_be_promoted_to_session_close(
    db: Session,
) -> None:
    record = _records()["2330"]
    result = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(
                record,
                t="13:35:00",
                **{"%": "13:35:00"},
            ),
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(result)
    assert projection["status"] == "unavailable"
    assert projection["available"] is False
    assert {
        "SESSION_CLOSE_EVENT_TIME_INVALID",
        "PUBLIC_LAST_TRADE_REQUIRED_FIELD_MISSING",
    }.intersection(projection["limitations"])


def test_cumulative_volume_regression_cannot_finalize_same_trade_event(
    db: Session,
) -> None:
    record = _records()["2330"]
    resolving = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 31, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(record, v="13000"),
            datetime(2026, 8, 25, 5, 31, tzinfo=timezone.utc),
        ),
    )
    assert project_taiwan_session_close(resolving)["status"] == "resolving"
    first_row = db.query(TaiwanStockQuoteSnapshot).one()
    first_raw_result_id = first_row.raw_result_id
    first_volume = first_row.total_volume_lots

    regressed = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(record, v="12000"),
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(regressed)
    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert projection["status"] == "unavailable"
    assert row.market_session == "closing_auction"
    assert row.raw_result_id == first_raw_result_id
    assert row.total_volume_lots == first_volume
    assert db.query(RawFetchResult).count() == 2
    assert (
        "PUBLIC_QUOTE_CUMULATIVE_VOLUME_REGRESSION_REJECTED"
        in regressed.persistence.limitations
    )


def test_non_trading_day_reads_previous_session_without_false_today_promotion(
    db: Session,
) -> None:
    record = _records()["2330"]
    acquired = acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 28, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(
                record,
                d="20260828",
                **{"^": "20260828"},
            ),
            datetime(2026, 8, 28, 5, 34, tzinfo=timezone.utc),
        ),
    )
    assert project_taiwan_session_close(acquired)["status"] == "session_final"

    weekend = project_taiwan_session_close(
        read_taiwan_session_close(
            db,
            stock_id="2330",
            requested_at=datetime(2026, 8, 30, 10, 0, tzinfo=TAIWAN_TZ),
        )
    )
    assert weekend["status"] == "session_final"
    assert weekend["trade_date"] == datetime(2026, 8, 28).date()
    assert weekend["freshness"]["expected_trade_date"] == datetime(
        2026, 8, 28
    ).date()

    after_new_completed_session = project_taiwan_session_close(
        read_taiwan_session_close(
            db,
            stock_id="2330",
            requested_at=datetime(2026, 8, 31, 13, 34, tzinfo=TAIWAN_TZ),
        )
    )
    assert after_new_completed_session["status"] == "unavailable"


def _publish_official_close(
    db: Session, symbol: str, close: float, at: datetime, *,
    ohl: tuple[float, float, float] | None = None, volume: int = 1000000,
    trade_date: date | None = None,
) -> None:
    trade_date = trade_date or at.date()
    template = FIXTURE_PATH.with_name("twse_mi_index_allbut0999_excerpt_20260827.json")
    wire = json.loads(template.read_text(encoding="utf-8"))["payload"]
    wire["date"] = trade_date.strftime("%Y%m%d")
    table = wire["tables"][0]
    table["title"] = "每日收盤行情"
    opening, high, low = ohl or (close, close, close)
    row = {
        "證券代號": symbol, "證券名稱": symbol, "成交股數": str(volume),
        "成交筆數": "1000", "成交金額": str(close * volume),
        "開盤價": str(opening), "最高價": str(high), "最低價": str(low), "收盤價": str(close),
    }
    table["data"] = [[row.get(field, "--") for field in table["fields"]]]
    response = FakeResponse(json.dumps(wire, ensure_ascii=False))
    response.url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
    acquisition = TaiwanOfficialDailyAcquisitionExecutor(
        fetchers={TWSE_RWD_DAILY_RESOURCE_ID: lambda _route: response}, clock=lambda: at,
    )
    result = refresh_taiwan_official_daily_venue(
        db, venue="TWSE", trade_date=trade_date, requested_at=at, acquisition=acquisition, max_external_calls=1,
    )
    assert result["parsed_count"] == 1
    assert result["replaced_trade_dates"] == [trade_date]


def test_official_daily_reconciles_session_close_and_wins_on_mismatch(
    db: Session,
) -> None:
    record = _records()["2330"]
    acquire_taiwan_session_close(
        db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 5, 34, tzinfo=timezone.utc),
        ),
    )
    _publish_official_close(db, "2330", 2400, datetime(2026, 8, 25, 15, 16, tzinfo=TAIWAN_TZ))

    matched = read_taiwan_quote_evidence_projection(
        db=db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 15, 20, tzinfo=TAIWAN_TZ),
    )
    matched_session = matched["data_core_components"]["quote.session_close"]
    assert matched_session["reconciliation_status"] == "matched"
    assert matched_session["official_daily"] is True
    assert matched_session["finalization"] == "session_final"
    assert matched_session["reconciliation"]["official_close_finalization"] == "final"
    assert matched["official_close_available"] is True
    assert float(matched["last_price"]) == 2400.0

    _publish_official_close(db, "2330", 2399, datetime(2026, 8, 25, 15, 20, 30, tzinfo=TAIWAN_TZ))
    mismatched = read_taiwan_quote_evidence_projection(
        db=db,
        stock_id="2330",
        requested_at=datetime(2026, 8, 25, 15, 21, tzinfo=TAIWAN_TZ),
    )
    mismatched_session = mismatched["data_core_components"][
        "quote.session_close"
    ]
    assert mismatched_session["reconciliation_status"] == "mismatched"
    assert mismatched_session["decision_usable"] is False
    assert "SESSION_CLOSE_OFFICIAL_DAILY_MISMATCH" in mismatched_session[
        "limitations"
    ]
    assert float(mismatched["last_price"]) == 2399.0
    assert float(mismatched["last_trade_price"]) == 2400.0
    assert float(mismatched["headline_price"]) == 2399.0
    assert mismatched["headline_basis"] == "official_close"
    assert mismatched["quote_semantics"] == "official_close"


def test_3711_acceptance_is_independent_of_fixed_capture_universe(
    db: Session,
) -> None:
    record = _records()["2330"]
    raw_text = _raw_with_message_updates(
        record,
        c="3711",
        ch="3711.tw",
        d="20260827",
        t="13:30:00",
        z="605.0000",
        y="592.0000",
        o="600.0000",
        h="608.0000",
        l="590.0000",
        tv="100",
        s="100",
        v="1000",
        n="日月光投控",
        nf="日月光投資控股股份有限公司",
        **{"@": "3711.tw", "%": "13:30:00", "^": "20260827"},
    )
    _publish_official_close(db, "3711", 592, datetime(2026, 8, 26, 15, 20, tzinfo=TAIWAN_TZ))

    acquired = acquire_taiwan_session_close(
        db,
        stock_id="3711",
        requested_at=datetime(2026, 8, 27, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            raw_text,
            datetime(2026, 8, 27, 5, 34, tzinfo=timezone.utc),
        ),
    )
    assert project_taiwan_session_close(acquired)["price"] == 605.0

    outward = read_taiwan_quote_evidence_projection(
        db=db,
        stock_id="3711",
        requested_at=datetime(2026, 8, 27, 14, 0, tzinfo=TAIWAN_TZ),
    )
    session_close = outward["data_core_components"]["quote.session_close"]
    official_close = outward["data_core_components"]["quote.official_close"]
    assert outward["last_price"] == 605.0
    assert outward["headline_price"] == 605.0
    assert outward["headline_basis"] == "session_close"
    assert outward["quote_semantics"] == "completed_session_close"
    assert session_close["trade_date"] == datetime(2026, 8, 27).date()
    assert session_close["finalization"] == "session_final"
    assert official_close["trade_date"] == datetime(2026, 8, 26).date()
    assert float(official_close["price"]) == 592.0
    assert outward["official_close_status"] == "pending"


def test_tpex_actual_trade_can_be_confirmed_as_session_close(db: Session) -> None:
    record = _records()["6173"]
    result = acquire_taiwan_session_close(
        db,
        stock_id="6173",
        requested_at=datetime(2026, 8, 21, 13, 34, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw_with_message_updates(
                record,
                t="13:30:00",
                ts="0",
                z="221.0000",
                tv="10",
                s="10",
                v="100",
                **{"%": "13:30:00"},
            ),
            datetime(2026, 8, 21, 5, 34, tzinfo=timezone.utc),
        ),
    )
    projection = project_taiwan_session_close(result)
    assert projection["status"] == "session_final"
    assert projection["price"] == 221.0
    assert projection["authority"] == "official_exchange_realtime"


def test_preopen_trial_is_persisted_but_cannot_satisfy_last_trade(
    db: Session,
) -> None:
    record = _records()["6173"]
    result = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="6173",
        policy=RealtimePolicy.REQUIRE_LIVE,
        requested_at=datetime(2026, 8, 21, 8, 59, 25, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 21, 0, 59, 25, tzinfo=timezone.utc),
        ),
    )
    assert result.acquisition.status.value == "partial"
    assert result.persistence.committed
    assert result.resolved.health.status is ResolvedEvidenceStatus.POLICY_UNSATISFIED
    assert result.resolved.quote is None
    assert result.candidate_rejections[0].missing_fields == ("last_trade_price",)
    row = db.query(TaiwanStockQuoteSnapshot).one()
    assert row.last_price is None
    assert row.total_volume_lots == 0
    assert row.observation_state == "indicative"
    assert row.trade_state == "indicative_observed"


def test_timeout_writes_failure_receipt_without_creating_or_clearing_quote(
    db: Session,
) -> None:
    def timeout(_route, _instrument):
        raise TimeoutError("bounded timeout")

    result = acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 10, 0, tzinfo=TAIWAN_TZ),
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(
            fetchers={TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.resource_id: timeout},
            clock=lambda: datetime(2026, 8, 25, 2, 0, tzinfo=timezone.utc),
        ),
    )
    assert result.acquisition.status.value == "failed"
    assert result.persistence.committed
    assert result.persistence.receipts_written == 1
    assert result.resolved.health.status is ResolvedEvidenceStatus.MISSING
    assert db.query(TaiwanStockQuoteSnapshot).count() == 0
    raw = db.query(RawFetchResult).one()
    assert raw.status_code is None
    assert "TimeoutError" in str(raw.error_message)
    assert raw.content_hash == hashlib.sha256(b"").hexdigest()
    source = db.query(SourceRegistry).one()
    assert "TimeoutError" in str(source.last_error_message)


def test_legacy_snapshot_without_lineage_fails_closed(db: Session) -> None:
    db.add(
        TaiwanStockQuoteSnapshot(
            provider="twse_mis",
            market="TWSE",
            stock_id="2330",
            session_phase="regular_live",
            trade_date=datetime(2026, 8, 25).date(),
            quote_time=datetime(2026, 8, 25, 10, 0, tzinfo=TAIWAN_TZ),
            last_price=2400,
            source="twse_mis_quote_depth",
            fetched_at=datetime(2026, 8, 25, 2, 0, tzinfo=timezone.utc),
        )
    )
    db.commit()
    read = TaiwanPublicQuoteRepository(db).load_latest_quote(
        InstrumentKey(
            market=Market.TW,
            symbol="2330",
            instrument_type=InstrumentType.STOCK,
            venue="TWSE",
        )
    )
    assert read.observation is None
    assert read.limitations == ("PUBLIC_QUOTE_LINEAGE_MISSING",)


def test_transaction_commit_failure_rolls_back_raw_and_quote(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _records()["2330"]

    def fail_commit() -> None:
        raise RuntimeError("forced commit failure")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="forced commit failure"):
        acquire_taiwan_public_last_trade_quote(
            db,
            stock_id="2330",
            policy=RealtimePolicy.PREFER_LIVE,
            requested_at=datetime(2026, 8, 25, 13, 29, 55, tzinfo=TAIWAN_TZ),
            acquisition=_executor(
                _raw(record),
                datetime(2026, 8, 25, 5, 30, 1, tzinfo=timezone.utc),
            ),
        )
    assert db.query(SourceRegistry).count() == 0
    assert db.query(RawFetchResult).count() == 0
    assert db.query(TaiwanStockQuoteSnapshot).count() == 0
    assert db.query(DataQualityCheck).count() == 0


def test_public_quote_router_is_provider_neutral() -> None:
    source = (
        Path(__file__).parents[1]
        / "app"
        / "routers"
        / "tw_public_quotes.py"
    ).read_text(encoding="utf-8")
    assert "app.market.providers" not in source
    assert ".commit(" not in source
    assert ".rollback(" not in source
    assert "provider:" not in source


def test_public_quote_get_route_handler_returns_persisted_actual_data_without_io(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _records()["2330"]
    acquire_taiwan_public_last_trade_quote(
        db,
        stock_id="2330",
        policy=RealtimePolicy.PREFER_LIVE,
        requested_at=datetime(2026, 8, 25, 13, 29, 55, tzinfo=TAIWAN_TZ),
        acquisition=_executor(
            _raw(record),
            datetime(2026, 8, 25, 5, 30, 1, tzinfo=timezone.utc),
        ),
    )
    original_read = read_taiwan_public_last_trade_quote
    monkeypatch.setattr(
        tw_public_quotes,
        "read_taiwan_public_last_trade_quote",
        lambda route_db, *, stock_id: original_read(
            route_db,
            stock_id=stock_id,
            requested_at=datetime(2026, 8, 25, 13, 30, 2, tzinfo=TAIWAN_TZ),
        ),
    )

    result = tw_public_quotes.get_public_last_trade_quote("2330", db)
    payload = result.model_dump(mode="json")
    assert payload["contract_version"] == "omi.market.data_result.v1"
    assert payload["result_kind"] == "quote"
    assert payload["requirement"]["realtime_policy"] == "cache_only"
    assert payload["acquisition"]["external_calls"] == 0
    assert payload["resolved"]["health"]["status"] == "selected"
    assert payload["resolved"]["quote"]["last_trade_price"] == "2400.0"
    assert payload["resolved"]["quote"]["lineage"]["cache_hit"] is True

def test_cold_preopen_limits_demand_persists_without_last_trade(db, monkeypatch):
    from app.market import public_quote_platform as platform
    from app.research.exit_plan_service import protection_market_evidence

    now = datetime(2026, 8, 21, 8, 59, 25, tzinfo=TAIWAN_TZ)
    executor = _executor(_raw(_records()["6173"]), now.astimezone(timezone.utc))
    monkeypatch.setattr(platform, "TaiwanPublicQuoteAcquisitionExecutor", lambda: executor)
    result = platform.acquire_taiwan_price_limits(db, stock_id="6173", requested_at=now)
    assert result.persistence.committed
    assert db.query(TaiwanStockQuoteSnapshot).one().last_price is None
    snapshot = platform.read_taiwan_quote_snapshot(db, stock_id="6173", requested_at=now, require_price_limits=True)
    quote = snapshot.resolved.quote
    assert quote is not None and quote.price_limits is not None
    value = str(quote.price_limits.lower)
    evidence = protection_market_evidence(dict(symbol="6173", targets=[value]), now, quote)
    assert not evidence["reasons"]
    assert evidence["targets"][value]


def test_scheduler_cold_trial_reaches_native_once_without_watchlist(db, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from app.market import public_quote_platform as platform
    from app.jobs.exit_plan_scheduler import run_exit_plan_cycle
    from app.research.exit_plan_service import ExitPlanService
    from execution_runtime.headless import dispatch
    from execution_runtime.tests.test_exit_plan import ExitHarness
    from execution_runtime.tests.test_strategy import idle

    now = datetime(2026, 8, 21, 8, 59, 25, tzinfo=TAIWAN_TZ)
    completed = now + timedelta(seconds=1)
    calls = []
    def executor():
        calls.append(now)
        h.now = completed.astimezone(timezone.utc)
        return _executor(_raw(_records()["6173"]), completed.astimezone(timezone.utc))
    monkeypatch.setattr(platform,"TaiwanPublicQuoteAcquisitionExecutor",executor)
    h = ExitHarness(tmp_path / "cold.sqlite", enabled=False)
    try:
        h.now = now.astimezone(timezone.utc)
        h.open()
        service = ExitPlanService(db, control=lambda v: dispatch(h.app, v["request"], selected_account=h.runtime.account_id),
                                  clock=lambda:h.now)
        spec = dict(plan_id="cold", symbol="6173", venue="TPEX", lot="Common", quantity=1000,
                    entry_limit="220", valid_from=h.day, position_type="cash", account_ref=service.trade_status()["account_ref"])
        draft = service.trade_change("cold","create",spec)
        service.trade_change("cold","arm",dict(request_id="once",expected_revision=1,expected_digest=draft["digest"]))
        second = service.trade_change("other","create",dict(spec,plan_id="other"))
        service.trade_change("other","arm",dict(request_id="other",expected_revision=1,expected_digest=second["digest"]))
        for _ in range(2):
            cycle = run_exit_plan_cycle(lambda:nullcontext(db),lambda _:service,clock=lambda:h.now)
            assert len(cycle["protection"]) == 2
            assert all(r["status"] == "DELIVERED" and not r["reasons"] for r in cycle["protection"])
            idle(h.runtime)
            assert len(h.broker.attempts) == 2
        assert calls == [now]
        assert db.query(TaiwanStockQuoteSnapshot).one().last_price is None
        assert len(h.broker.attempts) == 2
        assert h.broker.attempts[0]["price"] == 220
    finally:
        h.close()
