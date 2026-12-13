from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Base, StockMaster, MarketIntradayBar
from app.market.providers.fugle_http import FugleHttpAdapter, FugleHttpPayload
from app.market.providers.fugle_realtime import fugle_cumulative_fields
from app.market.public_quote_platform import build_taiwan_public_quote_requirement
from app.market.public_quote_repository import TaiwanPublicQuoteRepository
from app.market.public_quote_transaction import TaiwanPublicQuoteTransaction
from app.market.intraday_transaction import TaiwanIntradayBarTransaction
from app.market.tw_intraday_platform import build_taiwan_intraday_requirement
from app.market.tw_intraday_capabilities import FUGLE_HTTP_INTRADAY_DESCRIPTOR
from app.market.tw_realtime_capabilities import FUGLE_HTTP_QUOTE_DESCRIPTOR
from app.market.tw_bar_service import TaiwanBarService
from app.market.trading_calendar import TAIWAN_TZ
from app.market_data.contracts import InstrumentKey
from app.market_data.policies import RealtimePolicy
from app.market_data.provider_catalog import plan_data_acquisition_v2
from app.ai.market_context.taiwan_bar_projection import project_taiwan_bar_series
from app.ai.market_context.taiwan_projection import _compact_intraday_history
from app.market.tw_intraday_value import reconcile_taiwan_intraday_volume

NOW = datetime(2026, 10, 28, 9, 2, 30, tzinfo=TAIWAN_TZ)
INSTRUMENT = InstrumentKey(market="TW", symbol="6488", venue="TPEX", instrument_type="stock")


def quote_payload():
    return {"symbol": "6488", "type": "EQUITY", "exchange": "TPEX", "market": "OTC",
        "date": NOW.date().isoformat(), "lastTrade": {"price": 100, "size": 2, "time": int(NOW.timestamp() * 1e6)},
        "total": {"tradeVolume": 6, "tradeValue": 602000, "time": int(NOW.timestamp() * 1e6)}}


def candles_payload():
    return {**{k: v for k, v in quote_payload().items() if k not in {"total", "lastTrade"}},
        "timeframe": "1", "data": [{"date": NOW.replace(minute=i, second=0).isoformat(),
            "open": 99, "high": 103, "low": 98, "close": 102, "volume": i + 1,
            "average": 777} for i in range(3)]}


def acquire(payload, *, bars=False):
    req = (build_taiwan_intraday_requirement(instrument=INSTRUMENT, interval="1m", range_value="1d",
        policy=RealtimePolicy.PREFER_LIVE, requested_at=NOW, acquiring=True) if bars else
        build_taiwan_public_quote_requirement(instrument=INSTRUMENT, policy=RealtimePolicy.PREFER_LIVE, requested_at=NOW))
    descriptor = FUGLE_HTTP_INTRADAY_DESCRIPTOR if bars else FUGLE_HTTP_QUOTE_DESCRIPTOR
    route = plan_data_acquisition_v2(req, (descriptor,)).routes[0]
    adapter = FugleHttpAdapter(clock=lambda: NOW, reader=lambda *args: FugleHttpPayload(
        raw_text=json.dumps(payload), status_code=200, external_calls=1))
    return req, adapter.acquire_route(req, route)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(StockMaster(stock_id="6488", stock_name="test", market="TPEX", instrument_type="stock", is_active=True))
        session.commit()
        yield session
    engine.dispose()


@pytest.mark.parametrize("market,venue,kind,ok", [
    ("TIB", "TWSE", "stock", True), ("TIB", "TPEX", "stock", False),
    ("TIB", "TWSE", "etf", False), ("ESB", "TPEX", "stock", False), ("OTC", "TWSE", "stock", False),
])
def test_fugle_innovation_board_checks_canonical_venue_and_type(market, venue, kind, ok):
    from app.market.providers.fugle_realtime import _validate_stock_payload_identity
    instrument = InstrumentKey(market="TW", symbol="4590", venue=venue, instrument_type=kind)
    payload = dict(quote_payload(), symbol="4590", market=market, exchange=venue)
    if ok:
        _validate_stock_payload_identity(payload, instrument)
    else:
        with pytest.raises(ValueError):
            _validate_stock_payload_identity(payload, instrument)


@pytest.mark.parametrize("fault", [None, "no_close", "trial", "stale", "total", "last", "future", "tamper"])
def test_completed_total_never_moves_last_trade_or_becomes_exchange_price(db, fault):
    from app.market.public_quote_acquisition import TaiwanPublicQuoteAcquisitionExecutor
    from app.market.public_quote_platform import acquire_taiwan_session_close, read_taiwan_session_close
    from app.db.models import RawFetchResult
    close = NOW.replace(hour=13, minute=30, second=0)
    after = NOW.replace(hour=7) + timedelta(days=1)
    payload = dict(quote_payload(), isClose=True, closeTime=int(NOW.timestamp()*1e6),
                   closePrice=100, lastUpdated=int(close.timestamp()*1e6))
    if fault == "no_close":
        payload.pop("isClose")
    if fault == "trial":
        payload["isTrial"] = True
    if fault == "stale":
        payload["date"] = (NOW - timedelta(days=1)).date().isoformat()
    if fault == "total":
        payload["total"]["time"] -= 1
    if fault == "last":
        payload["lastTrade"]["price"] += 1
    if fault == "future":
        payload["lastUpdated"] = int(after.timestamp()*1e6) + 1
    adapter = FugleHttpAdapter(clock=lambda: after,
        reader=lambda *args: FugleHttpPayload(json.dumps(payload), 200, None, 1))
    result = acquire_taiwan_session_close(db, stock_id="6488", requested_at=after,
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(fugle=adapter), board_lot_evidence=True)
    assert result.acquisition.external_calls == 1 and result.persistence.committed, result.acquisition
    from app.market.public_quote_platform import project_taiwan_session_close
    assert not project_taiwan_session_close(result)["available"]
    owner = TaiwanPublicQuoteRepository(db)
    if fault == "tamper":
        db.query(RawFetchResult).one().raw_text += " "
        db.commit()
    assert owner.confirmed_board_lot_close(INSTRUMENT, trade_date=NOW.date(), requested_at=close) is None
    read = owner.confirmed_board_lot_close(INSTRUMENT, trade_date=NOW.date(), requested_at=after)
    if fault:
        assert read is None
    else:
        assert read.observation.lineage.event_at == NOW and read.observation.lineage.authority.value == "vendor"
        assert read.observation.cumulative_quantity.value == 6000
        assert read.raw_result_id == result.persistence.raw_result_ids[0]
        cached = read_taiwan_session_close(db, stock_id="6488", requested_at=after)
        assert not project_taiwan_session_close(cached)["available"]


def test_quote_totals_persist_reread_with_separate_event_clock(db):
    payload = quote_payload()
    payload["lastTrade"]["time"] -= 60_000_000
    req, result = acquire(payload)
    assert result.observations[0].cumulative_turnover_value == Decimal(602000)
    assert TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(req, result).committed
    quote = TaiwanPublicQuoteRepository(db).load_quote_candidates(INSTRUMENT, requested_at=NOW)[0].observation
    assert quote.cumulative_quantity.value == 6000
    assert quote.cumulative_turnover_value == 602000
    assert quote.cumulative_turnover_currency == "TWD"
    assert quote.cumulative_event_at == NOW
    assert quote.lineage.event_at == NOW - timedelta(minutes=1)
    assert quote.lineage.authority.value == "vendor"
    assert quote.cumulative_scope == "regular_board_lot"


def test_completed_session_http_rollover_and_history_share_one_provider_key(db):
    from app.market.tw_intraday_capabilities import intraday_session_descriptors, FUGLE_HISTORY_RESOURCE_ID
    from app.db.models import RawFetchResult
    owner = TaiwanIntradayBarTransaction(db)
    def collect(now, payload):
        req = build_taiwan_intraday_requirement(instrument=INSTRUMENT, interval="1m", range_value="1d",
            policy=RealtimePolicy.PREFER_LIVE, requested_at=now, acquiring=True, target_trade_date=NOW.date())
        catalog = intraday_session_descriptors(target=NOW.date(), now=now, fugle_available=True)
        route = plan_data_acquisition_v2(req, catalog).routes[0]
        def reader(kind, symbol, timeout, **kwargs):
            if route.resource_id == FUGLE_HISTORY_RESOURCE_ID:
                assert kind == "historical_candles" and kwargs == dict(from_date=NOW.date(), to_date=NOW.date())
            else:
                assert kind == "candles"
            return FugleHttpPayload(json.dumps(payload), 200, None, 1)
        result = FugleHttpAdapter(clock=lambda: now, reader=reader).acquire_route(req, route)
        return req, result
    preopen = NOW.replace(hour=7) + timedelta(days=1)
    req, latest = collect(preopen, candles_payload())
    assert latest.receipts[0].source == "fugle_intraday_candles" and len(latest.observations) == 3
    owner.persist_bar_acquisition(req, latest)
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    repo = TaiwanIntradayBarRepository(db)
    assert repo.historical_report_days(INSTRUMENT, {NOW.date()}) == set()
    bad = dict(candles_payload(), date=preopen.date().isoformat())
    assert not collect(preopen, bad)[1].observations
    historical = candles_payload()
    historical.pop("date")
    old_req, old = collect(NOW + timedelta(days=60), historical)
    assert len(old.observations) == 3 and old.observations[0].volume.value == 1000
    assert old.receipts[0].source == "fugle_historical_candles"
    owner.persist_bar_acquisition(old_req, old)
    owner.persist_bar_acquisition(req, latest)
    assert repo.historical_report_days(INSTRUMENT, {NOW.date()}) == {NOW.date()}
    assert db.query(RawFetchResult).count() == 3
    assert [r.source for r in db.query(MarketIntradayBar)] == ["fugle_historical_candles"] * 3
    historical["data"][0]["date"] = preopen.isoformat()
    assert not collect(NOW + timedelta(days=60), historical)[1].observations


@pytest.mark.parametrize("fault", [None, "sha", "different_day", "wrong_total", "positive_minute",
                                   "other_target", "unreleased", "rejected", "no_pointer"])
def test_auction_only_has_no_regular_minutes_and_requires_matching_receipts(db, fault):
    from hashlib import sha256
    from app.db.models import SourceRegistry, RawFetchResult, JobRun
    from app.market.providers.tw_intraday_bars import NSTOCK_MINUTE_URL
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    from app.market.tw_intraday_capabilities import (
        FUGLE_HTTP_INTRADAY_SOURCE, NSTOCK_INTRADAY_SOURCE, FUGLE_INTRADAY_PROVIDER,
        NSTOCK_INTRADAY_PROVIDER, intraday_source_binding, minute_materialization_target,
    )
    after = NOW.replace(hour=16)
    close = NOW.replace(hour=13, minute=30, second=0)
    payload = candles_payload()
    payload["data"] = [dict(payload["data"][0], date=close.isoformat())]
    if fault == "positive_minute":
        payload["data"].append(candles_payload()["data"][0])
    if fault == "different_day":
        payload["date"] = (NOW.date() + timedelta(days=1)).isoformat()
    witness = {"data": [{"股票代號": "6488", "交易日": "20261028",
                "總成交量": "2" if fault == "wrong_total" else "1", "分K": [
                    {"交易日": "20261028", "交易時間": "133000", "開盤價": "99", "最高價": "103",
                     "最低價": "98", "收盤價": "102", "成交量": "1"}]}]}
    ids = []
    for provider, source, report, url in (
            (FUGLE_INTRADAY_PROVIDER, FUGLE_HTTP_INTRADAY_SOURCE, payload,
             "https://api.fugle.tw/marketdata/v1.0/stock/intraday/candles/6488"),
            (NSTOCK_INTRADAY_PROVIDER, NSTOCK_INTRADAY_SOURCE, witness, NSTOCK_MINUTE_URL + "?stock_id=6488")):
        binding = intraday_source_binding(provider=provider, source=source)
        origin = SourceRegistry(source_name=source, source_type=binding.source_type, category="market_data")
        db.add(origin)
        db.flush()
        raw = json.dumps(report)
        receipt = RawFetchResult(
            source_id=origin.id, url=url, method="GET", status_code=200, parser_version=binding.parser_version,
            raw_text=raw, content_hash="0" * 64 if fault == "sha" else sha256(raw.encode()).hexdigest(),
            error_message="rejected" if fault == "rejected" else None,
            fetched_at=(after if fault != "unreleased" else after + timedelta(seconds=1)).astimezone(timezone.utc))
        db.add(receipt)
        db.flush()
        ids.append(receipt.id)
    db.add(JobRun(target=minute_materialization_target("TPEX", "6489" if fault == "other_target" else "6488",
                                                      NOW.date()), job_type="tw.bootstrap_intraday_base_1m",
                  status="error" if not fault else "success", created_at=close.astimezone(timezone.utc),
                  result_json=json.dumps({"last_raw_result_ids": ids if fault != "no_pointer" else []})))
    db.commit()
    gaps = TaiwanIntradayBarRepository(db).reconciled_empty_minutes(INSTRUMENT, NOW.date(), after, ())
    assert len(gaps) == (0 if fault else 265)
    assert close not in gaps and not db.query(MarketIntradayBar).count()
    if not fault:
        assert set(gaps.values()) == {tuple(f"raw_fetch_result:{i}" for i in ids)}


def test_provisional_last_minute_does_not_close_completed_repair(db):
    from app.market.tw_intraday_acquisition import TaiwanIntradayAcquisitionExecutor
    from app.market.tw_intraday_platform import refresh_taiwan_intraday_bars
    from app.db.models import MarketIntradayBarLineage

    payload = candles_payload()
    start = NOW.replace(minute=0, second=0)
    payload["data"] = [dict(payload["data"][0], date=(start + timedelta(minutes=i)).isoformat())
                       for i in range(265)]
    calls = []
    def collect(at):
        def fetch(*args, **kwargs):
            calls.append(at)
            return FugleHttpPayload(json.dumps(payload), 200, None, 1)
        return refresh_taiwan_intraday_bars(
            db, stock_id="6488", target_trade_date=at.date(), requested_at=at,
            descriptors=(FUGLE_HTTP_INTRADAY_DESCRIPTOR,),
            acquisition=TaiwanIntradayAcquisitionExecutor(
                clock=lambda: at, fugle=FugleHttpAdapter(clock=lambda: at, reader=fetch)))

    before = start + timedelta(minutes=264, seconds=30)
    after = start.replace(hour=15)
    collect(before)
    assert db.query(MarketIntradayBarLineage).filter_by(finalization="provisional").count() == 1
    collect(after)
    assert calls == [before, after]
    assert db.query(MarketIntradayBarLineage).filter_by(finalization="final").count() == 265
    collect(after)
    assert calls == [before, after]


def _history_pair(db, *, mutate=None, symbol="6488", received=None, gate=None):
    from app.market.tw_intraday_acquisition import TaiwanIntradayAcquisitionExecutor
    from app.market.tw_intraday_platform import refresh_taiwan_intraday_bars
    calls = []
    days = (NOW.date(), NOW.date() + timedelta(days=1))
    first = candles_payload()
    first.pop("date")
    first["symbol"] = symbol
    first["data"] += [dict(v, date=(datetime.fromisoformat(v["date"]) + timedelta(days=1)).isoformat())
                      for v in first["data"]]
    if mutate:
        mutate(first)
    at = received or NOW + timedelta(days=40)
    def read(kind, target, timeout, **kw):
        if gate is not None:
            gate.wait(timeout=12)
        assert target == symbol and kind == "historical_candles"
        assert kw == dict(from_date=days[0], to_date=days[1])
        calls.append(target)
        return FugleHttpPayload(json.dumps(first), 200, None, 1)
    result = refresh_taiwan_intraday_bars(db, stock_id=symbol, target_trade_date=days[1],
        requested_at=at, repair_days=days, acquisition=TaiwanIntradayAcquisitionExecutor(
            clock=lambda: at, fugle=FugleHttpAdapter(clock=lambda: at, reader=read)))
    assert len(calls) == 1
    return days, at, result


def exercise_tpex_regular_activity(db, symbol, monkeypatch, fault=None):
    from types import SimpleNamespace
    from app.db.models import RawFetchResult, TaiwanIntradayRepairItem as Item
    from app.jobs import taiwan_intraday_demand as demand, taiwan_intraday_repair as repair
    from app.market.daily_ohlcv_platform import acquire_tpex_regular_activity
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.providers import _http, tw_official_daily as official

    days, at, result = _history_pair(db, symbol=symbol)
    assert result.persistence.committed
    target = days[0]
    request = {"trade_date": target.isoformat(), "consumer": "completed_session_repair"}
    partial = {"current_session_bar_count": 3, "missing_ranges": [{"bucket_count": 262}]}
    instrument = INSTRUMENT.model_copy(update={"symbol": symbol})
    assert demand._needs_tpex_regular_activity(db, request, partial, instrument, at)
    assert not demand._needs_tpex_regular_activity(db, dict(request, repair_days=["a"]), partial, instrument, at)
    assert not demand._needs_tpex_regular_activity(db, dict(request, consumer="viewer"), partial, instrument, at)
    positive = [symbol, "Test", "102", "+1", "99", "103", "98", "6,000", "600000", "4"]
    table = {
        "date": "115/10/28", "title": "上櫃股票每日收盤行情(不含定價)", "category": "所有證券(不含權證、牛熊證)",
        "fields": ["代號", "名稱", "收盤 ", "漲跌", "開盤", "最高", "最低", "成交股數", "成交金額(元)", "成交筆數"],
        "data": [positive], "totalCount": 1,
    }
    if fault == "volume":
        positive[7] = "7,000"
    if fault == "price":
        positive[5] = "104"
    if fault == "duplicate":
        table.update(data=[positive, positive], totalCount=2)
    if fault == "wrong_day":
        table["date"] = "115/10/29"
    if fault == "wrong_scope":
        table["title"] = "上櫃股票行情"
    if fault == "truncated":
        table["totalCount"] = 2
    raw = json.dumps({"stat": "ok", "date": "20261028", "tables": [table]})
    def get(url, **kw):
        assert url == official.tpex_regular_activity_url(target)
        assert not db.in_transaction()
        return SimpleNamespace(raise_for_status=lambda: None, status_code=200, content=raw.encode())
    monkeypatch.setattr(_http, "get", get)
    fetch = official.fetch_tpex_regular_receipt
    monkeypatch.setattr(official, "fetch_tpex_regular_receipt", lambda *args:
                        fetch(*args).model_copy(update={"fetched_at": at}))
    summary, saved = acquire_tpex_regular_activity(db, trade_date=target, requested_at=at, timeout_seconds=10)
    assert saved.committed and not saved.observations_written and summary.external_calls == 1
    assert len(saved.raw_result_ids) == 1
    owner = TaiwanOfficialDailyBarRepository(db)
    assert not owner.tpex_regular_activity(target, as_of=at - timedelta(seconds=1))
    assert not owner.tpex_regular_activity(days[1], as_of=at)
    if fault == "hash":
        db.get(RawFetchResult, saved.raw_result_ids[0]).raw_text = raw + " "
        db.commit()
    qualified = fault in (None, "volume", "price")
    assert bool(owner.tpex_regular_activity(target, as_of=at)) == qualified
    series = TaiwanBarService(db).read_bars(
        instrument_id=symbol, interval="1m", requested_at=at,
        from_time=NOW.replace(minute=0, second=0), to_time=NOW.replace(hour=13, minute=30, second=0))
    assert len(series.bars) == 3
    proven = [x for x in series.bucket_coverage if x.status.value == "verified_no_trade"]
    if fault:
        assert not proven
        return
    assert len(proven) == 262 and f"raw_fetch_result:{saved.raw_result_ids[0]}" in proven[0].evidence_refs
    assert not demand._needs_tpex_regular_activity(db, request, partial, instrument, at)
    row, state = repair.checkpoint(db, "test-tpex-receipt-" + symbol)
    due = at + timedelta(hours=8)
    frozen = {}
    for index, status in enumerate(("pending", "active", "complete", "unfillable", "pending")):
        code = str(int(symbol) + index)
        frozen[code] = {"venue": "TPEX", "instrument_type": "stock"}
        db.add(Item(trade_date=target, stock_id=code, status=status, acquisition_lane="repair",
                    next_check_at=due, last_reason="WAITING_FOR_NEW_MINUTE_EVIDENCE"))
    db.commit()
    repair._wake_regular_activity(db, row, state, target, frozen, at)
    assert state["tpex_regular_receipt"]["rechecks"] == 1
    assert repair._scheduler_time(db.get(Item, (target, symbol)).next_check_at) == at
    assert all(repair._scheduler_time(db.get(Item, (target, s)).next_check_at) == due for s in frozen if s != symbol)
    db.get(Item, (target, symbol)).next_check_at = due
    db.commit()
    repair._wake_regular_activity(db, row, state, target, frozen, at)
    assert repair._scheduler_time(db.get(Item, (target, symbol)).next_check_at) == due


@pytest.mark.parametrize("fault", [None, "volume", "price", "duplicate", "wrong_day", "wrong_scope", "truncated", "hash"])
def test_tpex_venue_proof_matches_only_exact_stored_ohlcv(db, monkeypatch, fault):
    exercise_tpex_regular_activity(db, "6488", monkeypatch, fault)


def exercise_verified_secondary_bars(db, symbol, fault=None):
    from unittest.mock import patch
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    from app.market.providers.tw_intraday_bars import IntradayProviderPayload, NStockIntradayAdapter, NSTOCK_MINUTE_URL
    from app.market.tw_intraday_capabilities import NSTOCK_INTRADAY_DESCRIPTOR

    inst = INSTRUMENT.model_copy(update={"symbol": symbol})
    close = NOW.replace(hour=13, minute=30, second=0)
    requested = close + timedelta(minutes=10)
    req = build_taiwan_intraday_requirement(instrument=inst, interval="1m", range_value="1d",
        policy=RealtimePolicy.PREFER_LIVE, requested_at=requested, acquiring=True, target_trade_date=NOW.date())
    route = plan_data_acquisition_v2(req, (NSTOCK_INTRADAY_DESCRIPTOR,)).routes[0]
    points = [{"交易日": "20261028", "交易時間": t, "開盤價": "99", "最高價": "103",
               "最低價": "98", "收盤價": "102", "成交量": str(q)}
              for t, q in zip(("090000", "090100", "090200", "133000"), (2, 2, 3, 1))]
    if fault == "price":
        points[0]["最高價"] = "104"
    elif fault == "opposite":
        points[0]["成交量"], points[1]["成交量"] = "3", "1"
    elif fault == "closing":
        points[-1]["成交量"] = "2"
    elif fault == "other_bucket":
        points[0]["交易時間"] = "090300"
    raw = json.dumps({"data": [{"股票代號": symbol, "交易日": "20261028", "分K": points,
                                 "總成交量": "9" if fault in {"total", "closing"} else "8"}]})
    payload = IntradayProviderPayload(raw, "available", NSTOCK_MINUTE_URL + "?stock_id=" + symbol, 200)
    data = NStockIntradayAdapter(reader=lambda *a: payload, clock=lambda: requested).acquire_route(req, route)
    secondary = TaiwanIntradayBarTransaction(db).persist_bar_acquisition(req, data)
    assert secondary.observations_written == 3

    def auction(report):
        report["data"].insert(3, dict(report["data"][0], date=close.isoformat()))
    days, at, result = _history_pair(db, symbol=symbol, mutate=auction)
    assert result.persistence.committed
    def confirm(inst, end, cutoff, upper, last, price, lots):
        return 987 if fault != "exchange" and (last, price, lots) == (close, 102, 8) else None
    with patch.object(TaiwanIntradayBarRepository, "_closing_total_receipt", new=(
            lambda owner, *args: confirm(*args))):
        series = TaiwanBarService(db).read_bars(instrument_id=symbol, interval="1m", requested_at=at,
            from_time=NOW.replace(minute=0, second=0), to_time=close)
    proven = "TW_DATED_MINUTE_VOLUME_BELOW_VERIFIED_BOARD_LOTS" in series.limitations
    assert proven == (fault is None)
    assert len(series.bars) >= 3
    if proven:
        assert [b.volume.value for b in series.bars] == [2000, 2000, 3000]
        assert {b.lineage.raw_receipt_id for b in series.bars} == {
            f"raw_fetch_result:{secondary.raw_result_ids[0]}"}
        assert sum(b.status.value == "verified_no_trade" for b in series.bucket_coverage) == 262
    else:
        assert any(b.status.value == "missing_evidence" for b in series.bucket_coverage)


@pytest.mark.parametrize("fault", [None, "price", "opposite", "closing", "other_bucket", "total", "exchange"])
def test_dated_undercount_requires_all_stored_minutes_and_independent_total(db, fault):
    exercise_verified_secondary_bars(db, "6488", fault)


def test_dated_page_persists_once_but_proof_is_scoped_by_day(db):
    from app.market.intraday_repository import TaiwanIntradayBarRepository
    from app.db.models import RawFetchResult
    from unittest.mock import patch
    days, at, result = _history_pair(db)
    assert result.persistence.observations_written == 6 and result.persistence.committed
    assert db.query(MarketIntradayBar).count() == 6 and db.query(RawFetchResult).count() == 1
    owner = TaiwanIntradayBarRepository(db)
    for d in days:
        req = build_taiwan_intraday_requirement(instrument=INSTRUMENT, interval="1m", range_value="1d",
            policy=RealtimePolicy.CACHE_ONLY, requested_at=at, acquiring=False, target_trade_date=d)
        bars = owner.read_bar_candidates(req).candidates[0].bars
        assert len(bars) == 3
        assert not owner.reconciled_empty_minutes(INSTRUMENT, d, at, bars)
        with patch.object(owner, "_closing_total_receipt", return_value=987) as verify:
            gaps = owner.reconciled_empty_minutes(INSTRUMENT, d, at, bars)
        assert len(gaps) == 262 and all(t.date() == d for t in gaps)
        assert verify.call_args.args[-1] == 6
        retry_at, ids = owner.completed_repair_sample(INSTRUMENT, d, at)
        assert retry_at.hour == 16 and retry_at.minute == 30 and retry_at > at
        assert ids == tuple(result.persistence.raw_result_ids)
        assert owner.completed_repair_sample(INSTRUMENT, d, retry_at) is None
        assert owner.historical_report_days(INSTRUMENT, set(days)) == set(days)


@pytest.mark.parametrize("fault", ["scope", "adjusted", "date", "zone"])
def test_history_rejects_cross_window_or_adjusted_page(db, fault):
    def alter(payload):
        if fault == "scope":
            payload["data"][0]["date"] = (NOW - timedelta(days=1)).isoformat()
        if fault == "adjusted":
            payload["adjusted"] = True
        if fault == "date":
            payload["date"] = NOW.date().isoformat()
        if fault == "zone":
            payload["data"][0]["date"] = NOW.replace(tzinfo=None).isoformat()
    _, _, result = _history_pair(db, mutate=alter)
    assert "FUGLE_HISTORY_SCOPE_MISMATCH" in result.acquisition.limitations
    assert not db.query(MarketIntradayBar).count()


def test_history_requires_contiguous_old_completed_days_in_one_typed_page(db):
    from app.market.tw_intraday_platform import refresh_taiwan_intraday_bars, COMPLETED_SESSIONS_PER_PAGE
    from app.market.trading_calendar import next_taiwan_trading_day
    days = [NOW.date()]
    for _ in range(COMPLETED_SESSIONS_PER_PAGE):
        days.append(next_taiwan_trading_day(days[-1]))
    for page in [days, days[:3:2], days[1:3]]:
        with pytest.raises(ValueError, match="TW_INTRADAY_INVALID_REPAIR_PAGE"):
            refresh_taiwan_intraday_bars(db, stock_id="6488", target_trade_date=NOW.date(),
                                        requested_at=NOW + timedelta(days=40), repair_days=tuple(page))


@pytest.mark.parametrize("mutation", ["missing_time", "future", "previous_day", "oddlot", "trial"])
def test_rejected_totals_never_restore_unscoped_lots(mutation):
    payload = quote_payload()
    if mutation == "missing_time": payload["total"].pop("time")
    if mutation == "future": payload["total"]["time"] += 1_000_000
    if mutation == "previous_day": payload["total"]["time"] -= 86_400_000_000
    if mutation == "oddlot": payload["type"] = "oddlot"
    if mutation == "trial": payload["isTrial"] = True
    assert not fugle_cumulative_fields(payload, trade_date=NOW.date(), received_at=NOW)
    _, result = acquire(payload)
    if result.observations:
        assert result.observations[0].cumulative_quantity is None
        assert result.observations[0].cumulative_turnover_value is None


@pytest.mark.parametrize("value,expected", [(None, None), (0, Decimal(0)), (-1, None)])
def test_amount_missing_zero_negative_are_distinct(value, expected):
    payload = quote_payload(); payload["total"]["tradeValue"] = value
    _, result = acquire(payload)
    assert result.observations[0].cumulative_turnover_value == expected
    from app.market.quote_volume import project_taiwan_cumulative_totals
    from app.market_data.contracts import EvidenceFreshness
    quote = result.observations[0].model_copy(update={"cumulative_freshness": EvidenceFreshness.FRESH})
    assert project_taiwan_cumulative_totals(quote)["cumulative_trade_value_evidence"]["fresh_amount_usable"] is (expected is not None)


def test_candles_dedup_sort_partial_and_canonical_outward_amount(db):
    payload = candles_payload()
    payload["data"] = [payload["data"][2], payload["data"][0], payload["data"][1], payload["data"][1]]
    req, result = acquire(payload, bars=True)
    assert len(result.observations) == 3
    assert [bar.start_at.minute for bar in result.observations] == [0, 1, 2]
    assert result.observations[-1].finalization.value == "provisional"
    assert all(bar.turnover_value is None for bar in result.observations)
    owner = TaiwanIntradayBarTransaction(db)
    owner.persist_bar_acquisition(req, result)
    owner.persist_bar_acquisition(req, result)
    assert db.query(MarketIntradayBar).count() == 3
    series = TaiwanBarService(db).read_bars(instrument_id="6488", interval="1m",
        from_time=NOW.replace(minute=0, second=0), to_time=NOW, requested_at=NOW, include_partial=True)
    projected = _compact_intraday_history(project_taiwan_bar_series(series), point_limit=30)
    assert len(projected["points"]) == 2  # canonical range ends before the forming bucket closes
    assert projected["points"][0]["approx_trade_value"] == 101000
    assert projected["points"][0]["trade_value_method"] == "hlc3_times_volume_shares"
    assert projected["approx_vwap"] == 101
    assert projected["official_vwap"] is None
    assert projected["trade_value_coverage"]["estimated_count"] == 2
    assert projected["window_trade_value"] == 303000


@pytest.mark.parametrize("body", [[], None, 42, "object"])
def test_legal_json_non_object_returns_typed_failure(body):
    _, result = acquire(body)
    assert result.summary.status.value == "failed"
    assert result.receipts[0].error_message == "FUGLE_SCHEMA_OBJECT_REQUIRED"
    assert result.provider_health[0].operational.value == "failed"


def test_conflicting_duplicate_missing_volume_and_missing_price_are_not_fabricated():
    payload = candles_payload()
    payload["data"][0]["volume"] = None
    payload["data"][1].pop("high")
    payload["data"].append({**payload["data"][2], "volume": 10})
    _, result = acquire(payload, bars=True)
    # The equity candle contract requires evidence of a positive trade.
    assert not result.observations
    assert "FUGLE_REJECTED_BAR_COUNT:3" in result.summary.limitations


@pytest.mark.parametrize("scope,delta,status,reason", [
    ("observed_window", 0, "not_comparable", "partial_window"),
    ("session_prefix", 1, "not_comparable", "event_time_unaligned"),
    ("session_prefix", 0, "matched", "aligned_prefix"),
])
def test_reconciliation_needs_complete_aligned_prefix(scope, delta, status, reason):
    series = {"trade_value_coverage": {"scope": scope, "providers": ["nstock"]},
        "bar_volume_scope": "regular_session_board_lot_observed_window",
        "bar_volume_sum_shares": 6000, "bar_volume_trade_date": NOW.date().isoformat(),
        "bar_volume_latest_time": NOW.isoformat()}
    quote = {"cumulative_trade_value_evidence": {"scope": "regular_session_board_lot_cumulative",
        "volume_shares": 6000, "trade_date": NOW.date().isoformat(), "provider": "fugle_marketdata",
        "event_time": (NOW + timedelta(seconds=delta)).isoformat()}}
    result = reconcile_taiwan_intraday_volume(series, quote)
    assert (result["status"], result["reason"]) == (status, reason)
    quote["cumulative_trade_value_evidence"]["volume_shares"] = 5000
    if scope == "session_prefix" and delta == 0:
        correction = reconcile_taiwan_intraday_volume(series, quote)
        assert correction["difference_shares"] == -1000
        assert correction["reason"] == "source_correction_or_scope_difference"


def ws_acquire(payload, req):
    from hashlib import sha256
    from app.market.providers.fugle_realtime import FugleStreamRecord, fugle_quote_acquisition
    raw = json.dumps({"data": payload})
    record = FugleStreamRecord("aggregates", "6488", payload, raw,
        sha256(raw.encode()).hexdigest(), NOW, NOW, 0)
    return fugle_quote_acquisition(record, req)


def test_ws_without_date_roundtrip_and_same_event_incomplete_replacement(db):
    payload = quote_payload(); payload.pop("date")
    req, _ = acquire(quote_payload())
    owner = TaiwanPublicQuoteTransaction(db)
    owner.persist_quote_acquisition(req, ws_acquire(payload, req))
    quote = TaiwanPublicQuoteRepository(db).load_quote_candidates(INSTRUMENT, requested_at=NOW)[0].observation
    assert quote.cumulative_turnover_value == 602000
    # Complete HTTP may replace WS; a subsequent incomplete WS may not erase it.
    _, http = acquire(quote_payload()); owner.persist_quote_acquisition(req, http)
    payload["total"].pop("tradeValue")
    receipt = owner.persist_quote_acquisition(req, ws_acquire(payload, req))
    assert "FUGLE_SAME_EVENT_INCOMPLETE_SOURCE_REPLACEMENT_REJECTED" in receipt.limitations
    quote = TaiwanPublicQuoteRepository(db).load_quote_candidates(INSTRUMENT, requested_at=NOW)[0].observation
    assert quote.cumulative_turnover_value == 602000
    assert quote.lineage.source == "fugle_intraday_quote"


@pytest.mark.parametrize("policy", [RealtimePolicy.PREFER_LIVE, RealtimePolicy.REQUIRE_LIVE])
def test_fresh_mis_price_without_amount_triggers_only_authorized_amount_fetch(db, policy):
    from types import SimpleNamespace
    from app.market.providers.tw_public_quote import TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR
    from app.market.public_quote_acquisition import TaiwanPublicQuoteAcquisitionExecutor
    from app.market.public_quote_platform import acquire_taiwan_public_last_trade_quote, read_taiwan_public_last_trade_quote
    from app.market.quote_volume import project_taiwan_cumulative_totals
    raw = json.dumps({"msgArray": [{"c": "6488", "ex": "otc", "d": "20261028", "t": "09:02:30",
        "z": "100", "tv": "2", "v": "6", "ts": "0"}]})
    fake_mis = TaiwanPublicQuoteAcquisitionExecutor(clock=lambda: NOW, fetchers={TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR.resource_id:
        lambda *a: SimpleNamespace(text=raw, status_code=200, headers={}, url="https://mis.twse.com.tw/stock/api/getStockInfo.jsp")})
    acquire_taiwan_public_last_trade_quote(db, stock_id="6488", policy=policy, requested_at=NOW,
        acquisition=fake_mis, descriptors=(TWSE_MIS_PUBLIC_QUOTE_DESCRIPTOR,))
    before = read_taiwan_public_last_trade_quote(db, stock_id="6488", requested_at=NOW)
    assert before.resolved.quote.last_trade_price == 100
    assert before.resolved.quote.cumulative_turnover_value is None
    calls = []
    fugle = FugleHttpAdapter(clock=lambda: NOW, reader=lambda *args: (
        calls.append(args) or FugleHttpPayload(json.dumps(quote_payload()), 200, external_calls=1)))
    result = acquire_taiwan_public_last_trade_quote(db, stock_id="6488", policy=policy, requested_at=NOW,
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(clock=lambda: NOW, fugle=fugle),
        descriptors=(FUGLE_HTTP_QUOTE_DESCRIPTOR,), timeout_seconds=3, max_external_calls=1)
    assert len(calls) == 1 and result.acquisition.external_calls == 1
    after = read_taiwan_public_last_trade_quote(db, stock_id="6488", requested_at=NOW)
    assert len(calls) == 1  # cache-only reread never acquires
    assert after.resolved.quote.last_trade_price == before.resolved.quote.last_trade_price
    evidence = project_taiwan_cumulative_totals(after.resolved.quote)["cumulative_trade_value_evidence"]
    assert evidence["value"] == 602000 and evidence["provider"] == "fugle_marketdata"
    assert evidence["official"] is False


def stored_series(db):
    req, acquired = acquire(candles_payload(), bars=True)
    TaiwanIntradayBarTransaction(db).persist_bar_acquisition(req, acquired)
    return TaiwanBarService(db).read_bars(instrument_id="6488", interval="1m",
        from_time=NOW.replace(minute=0, second=0), to_time=NOW, requested_at=NOW, include_partial=True)


@pytest.mark.parametrize("first_volume,first_amount,expected", [(None, 100000, 102), (0, 100000, 102), (0, 0, 102), (1000, 100000, 101)])
def test_amount_denominator_uses_only_matching_volume_and_mixed_never_doubles(db, first_volume, first_amount, expected):
    from app.market.tw_intraday_value import project_taiwan_intraday_values
    from app.market_data.contracts import Quantity
    series = stored_series(db)
    first = series.bars[0].model_copy(update={"turnover_value": Decimal(first_amount), "turnover_currency": "TWD",
        "volume": Quantity(value=first_volume, unit="share") if first_volume is not None else None})
    second = series.bars[1].model_copy(update={"volume": Quantity(value=1000, unit="share"),
        "high_price": Decimal(102), "low_price": Decimal(102), "close_price": Decimal(102)})
    from types import SimpleNamespace
    prefix = SimpleNamespace(status=SimpleNamespace(value="complete_prefix"), snapshot_bar_count=2)
    result = project_taiwan_intraday_values(series.model_copy(update={"bars": (first, second), "current_session_coverage": prefix}))
    assert result.metadata["approx_vwap"] == expected
    assert result.points[0].trade_value == first_amount and result.points[0].approx_trade_value is None
    assert result.metadata["official_vwap"] is None
    if first_volume == 0 and first_amount:
        assert "ZERO_VOLUME_POSITIVE_AMOUNT_EXCLUDED_FROM_VWAP" in result.metadata["trade_value_coverage"]["limitations"]
        assert result.metadata["trade_value_coverage"]["scope"] == "session_prefix"
        assert result.metadata["estimated_cumulative_trade_value"] is None


@pytest.mark.parametrize("interval", ["1d", "1w", "1mo"])
def test_daily_turnover_never_generates_intraday_scope_or_vwap(db, interval):
    projected = project_taiwan_bar_series(stored_series(db).model_copy(update={"requested_interval": interval}))
    assert "approx_vwap" not in projected and "bar_volume_scope" not in projected


def test_provisional_cutoff_never_claims_future_end(db):
    from app.market.tw_intraday_value import project_taiwan_intraday_values
    series = stored_series(db)
    _, acquired = acquire(candles_payload(), bars=True)
    result = project_taiwan_intraday_values(series.model_copy(update={"bars": acquired.observations}))
    assert result.points[-1].trade_value_asof == NOW
    assert result.metadata["bar_volume_latest_time"] == NOW.isoformat()
    assert result.metadata["trade_value_coverage"]["scope"] == "observed_window"


@pytest.fixture
def continuation_clock(monkeypatch):
    from app.ai import agentic_common, capability_contract, tools

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(capability_contract, "datetime", FrozenDateTime)
    monkeypatch.setattr(tools, "_now", lambda: NOW)
    calendar_status = tools.build_taiwan_calendar_status
    monkeypatch.setattr(tools, "build_taiwan_calendar_status", lambda: calendar_status(NOW))
    monkeypatch.setattr(agentic_common, "_now", lambda: NOW)


@pytest.mark.parametrize("explicit_date", [False, True])
def test_public_generated_continuation_binds_window_before_io(db, monkeypatch, explicit_date, continuation_clock):
    from app.ai import ask as ask_module
    from app.ai.schemas import AiAskRequest
    params = {"intraday_interval": "1m", "session_scope": "regular"}
    if explicit_date:
        params["trade_date"] = NOW.date().isoformat()
    payload = AiAskRequest(contract_version="omi.decision.v4", question="6488 分K",
        target={"type": "tw_stock", "id": "6488", "market": "TW"},
        mode="data_only", output="evidence_only", payload_level="full",
        selection={"include": ["intraday.bars"], "max_response_bytes": 200000},
        analysis_horizon="intraday",
        realtime_policy="prefer_live", market_data_params=params,
        allow_external_fetch=False, allow_llm=False, allow_write=False)
    monkeypatch.setattr(ask_module.portfolio_service, "get_position_context_for_scope", lambda *a, **kw: None)
    response = ask_module.ask(db, payload)
    plan = response["continuation"]["fill_plan"]
    action = next(item for item in plan["actions"] if item["capability"] == "intraday.bars")
    invoke = action["invoke"]["arguments"]
    assert invoke["market_data_params"]["trade_date"] == NOW.date().isoformat()
    # A valid invocation reaches the pure read; mutations fail before any IO.
    class ReadStarted(BaseException): pass
    calls = []
    monkeypatch.setattr(ask_module.tools, "acquire_taiwan_quote_evidence_projection", lambda **kw: calls.append(kw))
    monkeypatch.setattr(ask_module, "_read_data_only", lambda *a, **kw: (_ for _ in ()).throw(ReadStarted()))
    with pytest.raises(ReadStarted):
        ask_module.ask(db, AiAskRequest(**invoke))
    import copy
    for mutation in ("interval", "date", "extended", "all", "target", "action", "capability", "unselected", "next_session"):
        invalid = copy.deepcopy(invoke)
        if mutation == "interval": invalid["market_data_params"]["intraday_interval"] = "5m"
        if mutation == "date": invalid["market_data_params"]["trade_date"] = "2026-10-27"
        if mutation in {"extended", "all"}: invalid["market_data_params"]["session_scope"] = mutation
        if mutation == "target": invalid["target"]["id"] = "2330"
        if mutation == "action": invalid["continuation"]["selected_action_ids"] = ["fill_invalid"]
        if mutation == "capability": invalid["selection"] = {"include": ["daily.ohlcv"]}
        if mutation == "unselected": invalid["continuation"]["selected_action_ids"] = []
        with monkeypatch.context() as m:
            if mutation == "next_session":
                from app.ai import capability_contract as contract
                original = contract._taiwan_fill_window
                m.setattr(contract, "_taiwan_fill_window", lambda p: {**original(p), "fill_plan_session": "2026-10-29"})
            try:
                ask_module.ask(db, AiAskRequest(**invalid))
            except ValueError:
                pass
            else:
                # An unknown instrument may fail target resolution before the
                # continuation validator; the pure read sentinel still forbids IO.
                assert mutation == "target"
    assert calls == []


def test_current_session_projection_continuation_roundtrips_public_scope(db, monkeypatch, continuation_clock):
    from app.ai import ask as ask_module, capability_contract as contract
    from app.ai.schemas import AiAskRequest
    from app.market import tw_intraday_platform
    from test_omi_mcp_server import load_server_module
    from unittest.mock import Mock, patch

    eligibility = tw_intraday_platform.completed_taiwan_intraday_repair_eligibility
    monkeypatch.setattr(tw_intraday_platform, "completed_taiwan_intraday_repair_eligibility",
        lambda trade_date, **kw: eligibility(trade_date, now=NOW))
    monkeypatch.setattr(ask_module.portfolio_service, "get_position_context_for_scope", lambda *a, **kw: None)
    series = TaiwanBarService(db).read_bars(instrument_id="6488", interval="1m",
        from_time=NOW.replace(minute=0, second=0), to_time=NOW, requested_at=NOW)
    projected = project_taiwan_bar_series(series, session_scope="current_session", expected_trade_date=NOW.date())
    assert projected["session_scope"] == "current_session" and projected["point_count"] == 0
    context = {"data": {"intraday_bars": projected}, "freshness": {"is_current": False}}
    monkeypatch.setattr(ask_module, "_read_data_only", lambda *a, **kw: ("omi.read_stock_context", context))
    acquire = Mock(side_effect=AssertionError("unexpected quote IO"))
    monkeypatch.setattr(ask_module.tools, "acquire_taiwan_quote_evidence_projection", acquire)
    payload = AiAskRequest(contract_version="omi.decision.v4", question="6488 intraday evidence",
        target={"type": "tw_stock", "id": "6488", "market": "TW"}, mode="data_only", output="evidence_only",
        selection={"include": ["intraday.bars"], "max_response_bytes": 350000}, payload_level="full",
        realtime_policy="cache_only", allow_external_fetch=False, allow_llm=False, allow_write=False,
        market_data_params={"trade_date": NOW.date().isoformat(), "intraday_interval": "1m", "session_scope": "regular"},
        refresh_policy={"before_answer": False})
    response = ask_module.ask(db, payload)
    plan = response["continuation"]["fill_plan"]
    action = next(item for item in plan["actions"] if item["capability"] == "intraday.bars")
    assert action["reason"] == "current_session_intraday"
    invoke = action["invoke"]["arguments"]
    assert invoke["market_data_params"]["session_scope"] == "regular"
    assert response["execution"]["tool_runs"] == []

    # Exercise the existing transport projection without reading local credentials.
    with patch.dict("os.environ", {}, clear=True):
        server = load_server_module()
    monkeypatch.setattr(server, "_default_allow_external_fetch", lambda args: True)
    public_args = {key: value for key, value in invoke.items() if key != "allow_external_fetch"}
    public_args.update(mode="data_only", payload_level="full", tool_budget={
        "max_calls": 1, "max_external_fetches": 1, "max_total_seconds": 12},
        refresh_policy={"before_answer": True, "mode": "stale_first"})
    schema = server.ASK_TOOL["inputSchema"]["properties"]
    assert set(public_args) <= set(schema)
    assert public_args["market_data_params"]["session_scope"] in schema["market_data_params"]["properties"]["session_scope"]["enum"]
    forwarded = server._ask_payload(public_args)
    assert forwarded["continuation"] == invoke["continuation"]
    assert forwarded["market_data_params"]["session_scope"] == "regular"
    assert forwarded["allow_llm"] is False and forwarded["allow_write"] is False
    assert forwarded["allow_external_fetch"] is True
    trusted = ask_module.AiAskServerPolicy(can_external_fetch=True)
    # A full cache-only round trip succeeds without acquisition or job dispatch.
    cached = ask_module.ask(db, AiAskRequest(**{**forwarded, "realtime_policy": "cache_only"}), server_policy=trusted)
    assert cached["execution"]["tool_runs"] == []
    assert cached["continuation"]["fill_plan"]["plan_id"] == plan["plan_id"]

    class ReadStarted(BaseException): pass
    monkeypatch.setattr(ask_module, "_read_data_only", lambda *a, **kw: (_ for _ in ()).throw(ReadStarted()))
    # The authorized 1/1/12 command passes binding validation before the read seam.
    with pytest.raises(ReadStarted):
        ask_module.ask(db, AiAskRequest(**forwarded), server_policy=trusted)
    for changed_window in ({"trade_date": "2026-10-27"}, {"intraday_interval": "5m"},
                           {"session_scope": "extended"}, {"session_scope": "all"}):
        invalid = {**forwarded, "market_data_params": {**forwarded["market_data_params"], **changed_window}}
        with pytest.raises(ValueError, match="unknown or non-executable fill action"):
            ask_module.ask(db, AiAskRequest(**invalid), server_policy=trusted)
    acquire.assert_not_called()
    current = invoke["market_data_params"]
    action_id = lambda params, target=invoke["target"]: contract.fill_action_id(
        capability_id="intraday.bars", target=target, market_data_params=params)
    assert action_id({**current, "session_scope": "current_session"}) == action["action_id"]
    assert action_id({k: v for k, v in current.items() if k != "session_scope"}) == action["action_id"]
    for scope in ("extended", "all"):
        assert action_id({**current, "session_scope": scope}) != action["action_id"]
    previous = {**current, "trade_date": "2026-10-27"}
    assert action_id({**previous, "session_scope": "current_session"}) != action_id(previous)
    us_target = {"type": "us_stock", "id": "TSM", "market": "US"}
    assert action_id({**current, "session_scope": "current_session"}, us_target) != action_id(current, us_target)


def test_quote_elapsed_consumes_same_request_deadline(db, monkeypatch):
    from app.ai import ask as ask_module
    from app.ai.schemas import AiAskRequest
    clock = [0.0]
    seen = []
    monkeypatch.setattr(ask_module, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ask_module.portfolio_service, "get_position_context_for_scope", lambda *a, **kw: None)
    def slow_quote(**kwargs):
        seen.append(kwargs)
        clock[0] = 26.0
        return {}
    monkeypatch.setattr(ask_module.tools, "acquire_taiwan_quote_evidence_projection", slow_quote)
    monkeypatch.setattr(ask_module, "_read_data_only", lambda *a, **kw: ("reader", {"freshness": {"is_current": False}}))
    class StageReached(BaseException): pass
    def stage(**kwargs):
        budget = kwargs["payload"].tool_budget
        assert budget["max_calls"] == budget["max_external_fetches"] == budget["max_total_seconds"] == 0
        raise StageReached()
    monkeypatch.setattr(ask_module.ask_stages, "execute_tool_stages", stage)
    with pytest.raises(StageReached):
        ask_module.ask(db, AiAskRequest(contract_version="omi.decision.v4", question="6488",
            target={"type": "tw_stock", "id": "6488", "market": "TW"}, mode="data_only", output="evidence_only",
            selection={"include": ["quote.snapshot", "intraday.bars"]}, realtime_policy="prefer_live",
            allow_external_fetch=True,
            tool_budget={"max_calls": 4, "max_external_fetches": 2, "max_total_seconds": 25}),
            server_policy=ask_module.AiAskServerPolicy(can_external_fetch=True))
    assert seen[0]["timeout_seconds"] == 25 and seen[0]["max_external_calls"] == 1


def test_cumulative_clock_is_independent_of_price_and_drives_amount_demand(db):
    from app.market.public_quote_platform import acquire_taiwan_public_last_trade_quote, read_taiwan_public_last_trade_quote
    from app.market.public_quote_acquisition import TaiwanPublicQuoteAcquisitionExecutor
    from app.market.quote_volume import project_taiwan_cumulative_totals
    payload = quote_payload(); payload["total"]["time"] -= 600_000_000
    req, acquired = acquire(payload)
    TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(req, acquired)
    cached = read_taiwan_public_last_trade_quote(db, stock_id="6488", requested_at=NOW)
    amount = project_taiwan_cumulative_totals(cached.resolved.quote)["cumulative_trade_value_evidence"]
    assert amount["freshness"] == "stale" and amount["fresh_amount_usable"] is False
    assert cached.resolved.candidates[0].freshness.value in {"live", "fresh"}
    calls = []
    adapter = FugleHttpAdapter(clock=lambda: NOW, reader=lambda *a: calls.append(a) or FugleHttpPayload(json.dumps(quote_payload()), 200, external_calls=1))
    acquire_taiwan_public_last_trade_quote(db, stock_id="6488", policy=RealtimePolicy.PREFER_LIVE, requested_at=NOW,
        acquisition=TaiwanPublicQuoteAcquisitionExecutor(clock=lambda: NOW, fugle=adapter), descriptors=(FUGLE_HTTP_QUOTE_DESCRIPTOR,))
    assert len(calls) == 1
    # Reverse clocks: a fresh amount must not make the old price live.
    payload = quote_payload(); payload["lastTrade"]["time"] -= 600_000_000
    req, acquired = acquire(payload)
    db.query(__import__('app.db.models', fromlist=['TaiwanStockQuoteSnapshot']).TaiwanStockQuoteSnapshot).delete()
    db.commit()
    TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(req, acquired)
    cached = read_taiwan_public_last_trade_quote(db, stock_id="6488", requested_at=NOW)
    assert cached.resolved.candidates[0].freshness.value == "stale"
    assert project_taiwan_cumulative_totals(cached.resolved.quote)["cumulative_trade_value_evidence"]["fresh_amount_usable"] is True


@pytest.mark.parametrize("seconds,calls", [(0, 1), (1, 0)])
def test_cold_session_close_zero_budget_never_resurrects_defaults(db, seconds, calls):
    from app.market.taiwan_quote_evidence import acquire_taiwan_quote_evidence_bundle
    from unittest.mock import Mock
    adapter = Mock()
    bundle = acquire_taiwan_quote_evidence_bundle(db, stock_id="6488", requested_at=NOW.replace(hour=15),
        requested_capabilities=("quote.session_close",), acquisition=adapter,
        timeout_seconds=seconds, max_external_calls=calls)
    assert not adapter.mock_calls
    assert "ACQUISITION_BUDGET_ZERO" in bundle.session_close.acquisition.limitations


def test_public_continuation_runs_existing_job_persists_rereads_and_replay_deduplicates(db, monkeypatch, continuation_clock):
    from test_tw_bar_service import use_regular_trading_session
    use_regular_trading_session(monkeypatch, NOW)
    from app.ai import ask as ask_module
    from app.ai.schemas import AiAskRequest
    from app.jobs import taiwan_intraday_demand as demand
    from app.market.tw_intraday_acquisition import TaiwanIntradayAcquisitionExecutor
    from sqlalchemy.orm import sessionmaker
    monkeypatch.setattr(ask_module.portfolio_service, "get_position_context_for_scope", lambda *a, **kw: None)
    monkeypatch.setattr(demand, "_now", lambda: NOW)
    factory = sessionmaker(db.get_bind())
    monkeypatch.setattr(demand.jobs, "SessionLocal", factory)
    requests = []
    def reader(*args):
        requests.append(args)
        return FugleHttpPayload(json.dumps(candles_payload()), 200, external_calls=1)
    fake = FugleHttpAdapter(clock=lambda: NOW, reader=reader)
    monkeypatch.setattr(demand, "TaiwanIntradayAcquisitionExecutor", lambda **kw: TaiwanIntradayAcquisitionExecutor(fugle=fake, **kw))
    def sync_submit(task, job_id, **kwargs):
        task(job_id)
        db.expire_all()
    monkeypatch.setattr(demand.jobs, "submit_job_task", sync_submit)
    server = ask_module.AiAskServerPolicy(can_external_fetch=True)
    payload = AiAskRequest(contract_version="omi.decision.v4", question="6488 intraday evidence",
        target={"type": "tw_stock", "id": "6488", "market": "TW"}, mode="data_only", output="evidence_only",
        selection={"include": ["intraday.bars"], "max_response_bytes": 200000}, payload_level="full",
        realtime_policy="prefer_live", allow_external_fetch=True, allow_write=False, allow_llm=False,
        refresh_policy={"before_answer": False, "mode": "stale_first"})
    planned = ask_module.ask(db, payload, server_policy=server)
    invoke = planned["continuation"]["fill_plan"]["actions"][0]["invoke"]["arguments"]
    invoke.update(mode="data_only", allow_llm=False, allow_write=False,
        refresh_policy={"before_answer": True, "mode": "stale_first"}, payload_level="full")
    response = ask_module.ask(db, AiAskRequest(**invoke), server_policy=server)
    assert len(requests) == 1
    assert db.query(MarketIntradayBar).count() == 3
    assert response["execution"]["tool_runs"][0]["status"] == "success", response["execution"]["tool_runs"]
    intraday = response["evidence"]["data"]["intraday.bars"]
    assert intraday["points"] and intraday["points"][0]["approx_trade_value"] is not None
    assert intraday["volume_reconciliation"]["reason"] == "quote_cumulative_unavailable"
    repeated = ask_module.ask(db, AiAskRequest(**invoke), server_policy=server)
    assert len(requests) == 1 and db.query(MarketIntradayBar).count() == 3
    assert repeated["evidence"]["data"]["intraday.bars"]["points"]
    assert repeated["execution"]["tool_runs"][0]["job"]["deduplicated"] is True
    quote_req, quote_result = acquire(quote_payload())
    TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(quote_req, quote_result)
    cache_payload = payload.model_copy(update={"selection": {"include": ["quote.snapshot", "intraday.bars"],
        "max_response_bytes": 200000}, "realtime_policy": "cache_only", "allow_external_fetch": False})
    cached = ask_module.ask(db, cache_payload, server_policy=server)
    outward_quote = cached["evidence"]["data"]["quote.snapshot"]
    assert outward_quote["cumulative_trade_value"] == 602000
    assert outward_quote["cumulative_trade_value_evidence"]["source"] == "fugle_intraday_quote"
    assert cached["execution"]["tool_runs"] == []


@pytest.mark.parametrize("status,reason", [(401, "FUGLE_AUTH_FAILED"), (403, "FUGLE_PLAN_RESTRICTED"), (429, "FUGLE_RATE_LIMITED")])
def test_http_failures_are_typed_and_429_does_not_retry(monkeypatch, status, reason):
    from app.market.providers import fugle_http as http
    from types import SimpleNamespace
    from threading import Lock
    monkeypatch.setattr(http.settings, "fugle_api_key", "offline-fixture")
    monkeypatch.setattr(http, "_windows", http.defaultdict(http._RateWindow))
    monkeypatch.setattr(http, "_transport", Lock())
    calls = []
    monkeypatch.setattr(http, "get", lambda *a, **kw: calls.append(a) or SimpleNamespace(status_code=status, text="do not expose provider body"))
    result = http.read_fugle_http("quote", "6488", 1)
    assert result.error == reason and result.external_calls == 1 and result.raw_text is None
    if status == 429:
        second = http.read_fugle_http("candles", "6488", 1)
        assert second.error == reason and second.external_calls == 0
    assert len(calls) == 1


def test_timed_out_http_retains_single_flight_without_waiting_or_late_persistence(monkeypatch):
    from app.market.providers import fugle_http as http
    from threading import Lock, Event
    from types import SimpleNamespace
    release, finished = Event(), Event()
    monkeypatch.setattr(http.settings, "fugle_api_key", "offline-fixture")
    monkeypatch.setattr(http, "_windows", http.defaultdict(http._RateWindow))
    monkeypatch.setattr(http, "_transport", Lock())
    def delayed(*a, **kw):
        try:
            release.wait(2)
            return SimpleNamespace(status_code=200, text=json.dumps(quote_payload()))
        finally:
            finished.set()
    monkeypatch.setattr(http, "get", delayed)
    try:
        first = http.read_fugle_http("quote", "6488", 0)
        second = http.read_fugle_http("candles", "6488", 1)
        assert first.error == "FUGLE_TIMEOUT" and first.raw_text is None
        assert second.error == "FUGLE_PREVIOUS_TRANSPORT_IN_FLIGHT" and second.external_calls == 0
    finally:
        release.set()
        assert finished.wait(2)
