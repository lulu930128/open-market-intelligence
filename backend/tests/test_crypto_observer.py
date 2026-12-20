from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.crypto_market.contract import research_instrument
from app.crypto_market.observer import read_daily
from app.db.models import CryptoOhlcvBar


TODAY = datetime(2026, 12, 19, tzinfo=timezone.utc)


def _bar(asset, ago, **overrides):
    i = research_instrument(asset, resource="ohlcv")
    start = TODAY - timedelta(days=ago)
    fields = dict(provider=i.provider, exchange=i.exchange, symbol=i.symbol, provider_symbol=i.provider_symbol,
                  base_asset=i.base_asset, quote_asset=i.quote_asset, instrument_type="spot",
                  interval="1d", bar_time=start, open_price=10, high_price=50, low_price=5,
                  close_price=10+ago, fetched_at=start+timedelta(days=1))
    return CryptoOhlcvBar(**{**fields, **overrides})


def test_daily_registry_identity_and_closed_utc_days():
    engine = create_engine("sqlite://")
    CryptoOhlcvBar.__table__.create(engine)
    with Session(engine) as db:
        db.add_all(_bar("BTC", d) for d in range(24))
        db.add_all([
            _bar("ETH", 1), _bar("ETH", 3), _bar("ETH", 2, fetched_at=TODAY-timedelta(hours=25)),
            _bar("BNB", 2), _bar("BNB", 1, instrument_type="perpetual"),
            _bar("USDT", 1), _bar("TON", 1), _bar("TON", 2, provider_symbol="TONUSDT"),
            _bar("SOL", 1, fetched_at=TODAY+timedelta(hours=3)),
            _bar("XRP", 1, close_price=-1),
        ])
        db.commit()
        data = {r["symbol"]: r for r in read_daily(db, TODAY + timedelta(hours=1))}
        assert not db.dirty and not db.new and not db.deleted
        assert len(data) == 9
        assert data["BTC"]["status"] == "current"
        assert data["BTC"]["bars"] == [((TODAY-timedelta(days=d)).date(), 10+d) for d in range(22, 0, -1)]
        assert data["ETH"]["status"] == "partial" and len(data["ETH"]["bars"]) == 2
        assert data["BNB"]["status"] == "stale"
        assert data["USDT"]["unit"] == "TWD" and data["USDT"]["provider"] == "bitopro"
        assert data["TON"]["current_ticker"] == "GRAM" and data["TON"]["provider_symbol"] == "GRAMUSDT"
        assert len(data["TON"]["bars"]) == 1
        assert all(data[k]["status"] == "missing" for k in ("SOL", "XRP", "LINK"))
