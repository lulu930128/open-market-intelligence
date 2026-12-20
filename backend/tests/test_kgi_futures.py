from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.market import tw_futures as tw
from app.market.providers.kgi_futures import KgiFuturesFeed, decode_tick


def tick(**updates):
    data = dict(exchange="TAIFEX", symbol="TXFL5", datetime="20251209001112",
                open=28000, high=28100, low=27900, close=28001, volume=2, total_volume=120)
    return SimpleNamespace(**{**data, **updates})


def test_read_only_callback_and_overnight(monkeypatch):
    now = datetime(2025, 12, 9, 0, 11, 13, tzinfo=tw.TAIWAN_TZ)
    monkeypatch.setattr(tw, "taiwan_now", lambda: now)
    feed = KgiFuturesFeed()
    sdk = Mock()
    feed.bind(SimpleNamespace(FutQuote=sdk), entitlement_verified=True)
    assert tw.kgi_futures_readiness(feed=feed)["state"] == "AWAITING_TICK"
    callback = sdk.set_cb_tick.call_args.args[0]
    callback(tick())
    callback(tick(datetime="20251209001111", close=28007))
    assert tw.kgi_futures_readiness(feed=feed)["ready"]
    row, = tw.fetch_taiwan_futures_quotes(symbols="TXF", provider="kgi", session="after_hours", kgi_feed=feed)
    assert row["provider"] == "kgi" and row["contract_month"] == "202512"
    assert row["quote_time"] == now - timedelta(seconds=1)
    assert row["trade_date"] == (now - timedelta(days=1)).date()
    assert row["last_price"] == 28001 and row["bid_price"] is None
    assert tw.kgi_futures_readiness(feed=feed, session="regular")["state"] == "SESSION_MISMATCH"
    assert tw.kgi_futures_readiness(feed=feed, symbols="MXF")["state"] == "TXF_ONLY"
    now += timedelta(minutes=4)
    assert tw.kgi_futures_readiness(feed=feed)["state"] == "STALE_TICK"
    callback(tick(close=0))
    assert tw.kgi_futures_readiness(feed=feed)["state"] == "INVALID_TICK"
    feed.close()
    callback(tick())
    assert tw.kgi_futures_readiness(feed=feed)["state"] == "LEASE_CLOSED"
    assert len(sdk.mock_calls) == 1


def test_separate_entitlement_and_futures_interface():
    feed = KgiFuturesFeed()
    api = SimpleNamespace(Quote=Mock())
    with pytest.raises(PermissionError):
        feed.bind(api, entitlement_verified=False)
    with pytest.raises(TypeError):
        feed.bind(api, entitlement_verified=True)
    assert not api.Quote.mock_calls
    assert tw.resolve_taiwan_futures_quote_provider("auto") == tw.TAIFEX_PROVIDER
    assert decode_tick(tick(symbol="TXFA6")).month == "202601"


@pytest.mark.parametrize("updates", [
    dict(exchange="TWSE"), dict(symbol="TMFL5"), dict(symbol="TXFL4"), dict(symbol="TXFL5-M"),
    dict(datetime="202512090012"), dict(close=float("nan")), dict(open=28000.5),
    dict(low=28100), dict(volume=0), dict(total_volume=1),
])
def test_reject_invalid_or_unrelated_ticks(updates):
    with pytest.raises(ValueError):
        decode_tick(tick(**updates))
