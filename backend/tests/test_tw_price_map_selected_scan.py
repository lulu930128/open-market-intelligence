"""Public GET and omi.ask share the targeted Map proof; the universe scanner stays header-only."""
from datetime import date
from pathlib import Path
from unittest.mock import Mock

from fastapi import FastAPI
from sqlalchemy import text, update

from app.db.models import MarketDailyPrice, StockMaster, TaiwanPriceMapSnapshot
from app.db.session import get_db
from app.jobs.taiwan_price_map_snapshot_scheduler import produce_taiwan_price_map_snapshots
from app.market import price_map_snapshot_repository as repository, trading_calendar as calendar
from app.routers import ai, market
from test_research_trade_journal_http import OfflineClient
from test_tw_price_map_busy_recovery import wal
from test_tw_price_map_screening import BASIS, NOW, official_daily, payload, sessions


def test_explicit_scan_and_ask_confirm_equivalence_while_market_scan_stays_cheap(wal, monkeypatch):
    from app.market import tw_price_map_screening as screening
    with wal() as db:
        source_id = db.query(MarketDailyPrice.source_id).scalar()
        db.add(StockMaster(stock_id="2331", market="TWSE", instrument_type="stock", is_active=True))
        db.add(MarketDailyPrice(stock_id="2331", source_id=source_id, trade_date=BASIS, close_price=100))
        db.commit()
        official_daily(db)
    symbols = ["2331", "2330"]
    first = produce_taiwan_price_map_snapshots(session_factory=wal, clock=lambda: NOW,
        stock_ids=tuple(symbols), builder=lambda **kw: payload(stock_id=kw["stock_id"]),
        allow_historical_repair=False)
    assert first["published"] == 2
    old = repository.read_price_map_external_revision()
    monkeypatch.setitem(calendar.TAIWAN_EMERGENCY_MARKET_CLOSURES, date(2026, 12, 30),
        calendar.TaiwanEmergencyMarketClosure(name="Future test closure", reason_code="fixture", source="fixture"))
    assert repository.read_price_map_external_revision() != old
    proof = Mock(wraps=repository.read_price_map_dependency_fingerprint)
    monkeypatch.setattr(repository, "read_price_map_dependency_fingerprint", proof)
    monkeypatch.setattr(screening, "datetime", Mock(now=lambda tz: NOW))
    monkeypatch.setattr("app.ai.tools._now", lambda: NOW)
    monkeypatch.setattr("requests.sessions.Session.request", Mock(side_effect=AssertionError("external fetch")))
    monkeypatch.setattr("app.jobs.service.submit_job_task", Mock(side_effect=AssertionError("reader submitted a job")))
    app = FastAPI()
    app.include_router(market.router, prefix="/api/market")
    app.include_router(ai.router, prefix="/api/ai")
    def readonly():
        with wal() as db:
            db.execute(text("PRAGMA query_only=ON"))
            try:
                yield db
            finally:
                db.execute(text("PRAGMA query_only=OFF"))
    app.dependency_overrides[get_db] = readonly
    client = OfflineClient(app)
    query = [("lane", "completed_daily"), ("relation", "within_zone")]
    path = "/api/market/screening/price-map"
    broad = client.request("GET", path, params=query)
    assert broad.status_code == 200 and broad.body["coverage"]["excluded_reason_counts"] == {"SNAPSHOT_REVISION_STALE": 2}
    proof.assert_not_called()
    selected = [*query, *(("stock_ids", s) for s in symbols)]
    http = client.request("GET", path, params=selected)
    assert http.status_code == 200 and http.body["coverage"]["matched_symbols"] == 2
    assert [c.kwargs["stock_id"] for c in proof.call_args_list] == symbols

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2]))
    from agents.omi_mcp_server import server
    def post(endpoint, payload):
        assert endpoint == "/api/ai/ask" and not payload["allow_write"] and not payload["allow_external_fetch"]
        response = client.post(endpoint, payload)
        assert response.status_code == 200
        return response.body
    monkeypatch.setattr(server, "_api_post", post)
    ask = server._call_tool("omi.ask", {"question": "Selected stocks' completed price map",
        "mode": "data_only", "output": "evidence_only", "target": {"type": "market", "market": "TW"},
        "realtime_policy": "cache_only", "allow_external_fetch": False, "refresh_policy": {"mode": "off", "before_answer": False},
        "selection": {"include": ["screening.price_map"], "parameters": {"screening.price_map": {
            **dict(query), "universe": {"stock_ids": symbols}}}}})
    assert ask["evidence"]["data"]["screening.price_map"]["coverage"] == http.body["coverage"]
    assert [c.kwargs["stock_id"] for c in proof.call_args_list] == symbols * 2
    with wal.begin() as db:
        assert {row.corporate_revision for row in db.query(TaiwanPriceMapSnapshot)} == {old}
        db.execute(update(MarketDailyPrice).where(MarketDailyPrice.stock_id == "2331").values(close_price=105))
    after = client.request("GET", path, params=selected)
    assert after.status_code == 200 and after.body["coverage"]["excluded_reason_counts"] == {"SNAPSHOT_REVISION_STALE": 1}
    assert [row["stock_id"] for row in after.body["rows"]] == ["2330"]
