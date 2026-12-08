"""Selected research verifies the same dependencies as its producer without publishing from a GET."""
from datetime import date, timedelta
from unittest.mock import Mock

from sqlalchemy import text, update

from app.db.models import MarketDailyPrice, TaiwanPriceMapSnapshot
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
from app.market import price_map_snapshot_repository as repository, trading_calendar as calendar
from app.market.tw_swing_screening import SwingScreenRequest, SwingReason, read_tw_swing_evidence
from app.research.mid_swing import read_period_maps
from test_tw_price_map_busy_recovery import wal
from test_tw_price_map_screening import BASIS, NOW, official_daily, sessions


def test_selected_map_equivalence_pit_phase_and_original_producer_recovery(wal, monkeypatch):
    frames = ("daily", "weekly", "monthly")
    stock = "2330"
    published = NOW - timedelta(days=2)
    with wal() as db:
        official_daily(db)

    def produce():
        return produce_taiwan_price_map_snapshots(session_factory=wal, stock_ids=(stock,),
            timeframes=frames, clock=lambda: published, allow_historical_repair=False)

    def read(cutoff=published):
        request = SwingScreenRequest(stock_ids=(stock,), as_of_trade_date=BASIS, requested_at=cutoff)
        with wal() as db:
            db.execute(text("PRAGMA query_only=ON"))
            try:
                inputs = read_tw_swing_evidence(db, request=request)
                maps = {"daily": inputs[0].price_map, **read_period_maps(db, request, inputs)[stock]}
                return {t: (m.status, m.reason_codes) for t, m in maps.items()}
            finally:
                db.execute(text("PRAGMA query_only=OFF"))

    assert produce()["published"] == 3
    fingerprint = Mock(wraps=repository.read_price_map_dependency_fingerprint)
    monkeypatch.setattr(repository, "read_price_map_dependency_fingerprint", fingerprint)
    before = read()
    assert set(before) == set(frames) and all(not reasons for _, reasons in before.values())
    assert fingerprint.call_count == 0
    old = repository.read_price_map_external_revision()
    monkeypatch.setitem(calendar.TAIWAN_EMERGENCY_MARKET_CLOSURES, date(2026, 12, 30),
        calendar.TaiwanEmergencyMarketClosure(name="Future test closure", reason_code="test", source="fixture"))
    assert repository.read_price_map_external_revision() != old
    assert read() == before
    assert [(c.kwargs["stock_id"], c.kwargs["timeframe"]) for c in fingerprint.call_args_list] == [
        (stock, frame) for frame in frames]
    with wal() as db:
        assert {r.corporate_revision for r in db.query(TaiwanPriceMapSnapshot)} == {old}
    stale = (SwingReason.SNAPSHOT_REVISION_STALE,)
    assert all(reasons == stale for _, reasons in read(published - timedelta(minutes=1)).values())
    assert all(reasons == stale for _, reasons in read(NOW).values())
    assert fingerprint.call_count == 3
    with wal.begin() as writer:
        writer.execute(update(MarketDailyPrice).where(MarketDailyPrice.stock_id == stock,
            MarketDailyPrice.trade_date == BASIS).values(close_price=103))
    assert all(reasons == stale for _, reasons in read().values())
    assert produce()["published"] == 3
    assert all(not reasons for _, reasons in read().values())
