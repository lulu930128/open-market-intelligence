import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.market.providers.tw_etf import (
    EtfTurnoverReferences, TaiwanEtfProviderError, daily_turnover_currency, parse_etf_listings, parse_etf_trading_units,
)
from app.market.providers.tw_official_daily import parse_odd_lot_activity
from app.market.providers.tw_trading_status import _notice_events
from app.market_data.eod_coverage import CoverageComputation, UniverseMember


DAY = date(2026, 11, 25)


def test_currency_listings_remain_separate_securities_and_dates():
    payload = {"stat": "OK", "fields": ["上市日期", "證券代號", "證券簡稱", "發行人"],
        "data": [["2015.04.01(新臺幣)<br>2017.10.24(美元)", "00636(新臺幣)<br>00636K(美元)",
                  "A50(新臺幣)<br>A50+U(美元)", "issuer"]]}
    records = parse_etf_listings("TWSE", json.dumps(payload))
    assert records["00636"].listed == date(2015, 4, 1)
    assert records["00636K"].listed == date(2017, 10, 24)
    reference = EtfTurnoverReferences({}, records, DAY)
    assert daily_turnover_currency("etf", "00636K", reference, instrument_name="A50+U") == "USD"
    assert daily_turnover_currency("etf", "00636K", reference, instrument_name="different") is None
    assert daily_turnover_currency("etf", "00636K", EtfTurnoverReferences({}, records, date(2017, 10, 23)),
                                   instrument_name="A50+U") is None
    assert daily_turnover_currency("etf", "00636K", EtfTurnoverReferences({"00636K": ("CNY", 100)}, records, DAY),
                                   instrument_name="A50+U") is None
    payload["data"][0][0] = "2015.04.01"
    with pytest.raises(ValueError):
        parse_etf_listings("TWSE", json.dumps(payload))


def test_currency_uses_dated_exchange_pair_and_round_lot():
    report = {"stat": "ok", "tables": [
        {"title": "雙幣ETF代號對照及交易資訊", "hints": "115年11月25日",
         "fields": ["代號", "簡稱", "幣別", "交易單位"] * 2,
         "data": [["00636", "native", "TWD", 1000, "00636K", "foreign", "USD", 100]]},
        {"title": "每日公告匯率", "data": [["20261125", "4.992", "33.23"]]}]}
    units = parse_etf_trading_units(json.dumps(report), DAY)
    assert units["00636K"] == ("USD", 100)
    assert daily_turnover_currency("etf", "00636K", units) == "USD"
    assert daily_turnover_currency("etf", "00625K", units) is None
    with pytest.raises(TaiwanEtfProviderError):
        parse_etf_trading_units(json.dumps(report), date(2026, 11, 24))

    # TPEx already dated today's trading-unit table, with yesterday's FX rates.
    pair = report["tables"][0]
    del pair["hints"]
    report["date"] = "20261126"
    pair["subtitle"] = "115/11/26"
    today = date(2026, 11, 26)
    assert parse_etf_trading_units(json.dumps(report), today) == units
    # A requested historical date and its FX rates cannot backdate a current mapping.
    report["date"] = "20261125"
    with pytest.raises(TaiwanEtfProviderError):
        parse_etf_trading_units(json.dumps(report), DAY)
    del pair["subtitle"]
    with pytest.raises(TaiwanEtfProviderError):
        parse_etf_trading_units(json.dumps(report), DAY)


def test_regular_session_requires_exact_reconciliation_across_both_odd_lot_lanes():
    from app.market.daily_price_repository import verified_odd_lot_only
    reports = {"intraday": (7, "a" * 64, {"4572": (20, 2202, 5)}),
               "after": (8, "b" * 64, {"4572": (17, 1776, 2)})}
    result = verified_odd_lot_only("4572", (37, 3978, 7), reports)
    assert result["after"]["raw_result_id"] == 8 and result["intraday"]["activity"] == (20, 2202, 5)
    for disagreement in ((38, 3978, 7), (37, 3979, 7), (37, 3978, 8), (0, 0, 0)):
        assert verified_odd_lot_only("4572", disagreement, reports) is None
    assert verified_odd_lot_only("4572", (37, 3978, 7), {"intraday": reports["intraday"]}) is None
    assert verified_odd_lot_only("9999", (37, 3978, 7), reports) is None


def test_odd_lot_requires_exact_session_and_distinguishes_absent_and_zero():
    body = {"stat": "ok", "date": "20261125", "type": "ALL", "title": "盤中零股交易行情單",
            "fields": ["證券代號", "證券名稱", "成交股數", "成交金額", "成交筆數"],
            "data": [["1234", "one", "0", "0", "0"], ["2345", "unknown", "--", "--", "--"],
                     ["　", "合計", "0", "0", "0"]], "total": 3}
    values = parse_odd_lot_activity(json.dumps(body), "TWSE", "intraday", DAY)
    assert values == {"1234": (0, 0, 0), "2345": None}
    for other in ({**body, "total": 4}, {**body, "date": "20261124"}, {**body, "title": "盤後零股"}):
        with pytest.raises(ValueError):
            parse_odd_lot_activity(json.dumps(other), "TWSE", "intraday", DAY)


def test_explained_regular_price_gap_satisfies_collection_and_retains_missing_price():
    scope = CoverageComputation(market="TW", dataset_id="tw.daily", scope_key="test", universe_source="test",
        expected_trade_date=DAY, latest_data_date=DAY, universe_hash="fixture",
        members=(UniverseMember("1234", "TWSE"), UniverseMember("5678", "TWSE")), current_symbols=frozenset({"1234"}),
        stale_symbols=frozenset({"5678"}), missing_symbols=frozenset(), partial_symbols=frozenset(),
        collection_dispositions={"5678": {"reason": "VERIFIED_ODD_LOT_ONLY"}}, published_breadth={"TWSE": True})
    assert scope.postcondition_met and scope.unresolved_symbols == ()
    assert scope.current_count == 1 and scope.stale_count == 1 and scope.status == "partial"


def test_dated_suspension_classification_keeps_missing_price_and_disjoint_total():
    scope = CoverageComputation(market="TW", dataset_id="tw.daily", scope_key="test", universe_source="test",
        expected_trade_date=DAY, latest_data_date=DAY, universe_hash="fixture",
        members=(UniverseMember("4804", "TPEX"), UniverseMember("8084", "TPEX")), current_symbols=frozenset(),
        missing_symbols=frozenset({"4804", "8084"}), stale_symbols=frozenset(), partial_symbols=frozenset(),
        collection_dispositions={"4804": {"reason": "OFFICIAL_SUSPENSION", "receipt_id": "dated"}},
        published_breadth={"TPEX": True})
    detail = scope.detail()
    counts = detail["classification_counts"]
    assert counts["halted_or_suspended"] == counts["missing"] == 1
    assert detail["classification_total"] == sum(counts.values()) == 2
    assert scope.missing_count == 2 and scope.unresolved_symbols == ("8084",)
    assert detail["symbol_classifications"][0]["bar_freshness"] == "missing"
    assert detail["collection_disposition_counts"] == {"OFFICIAL_SUSPENSION": 1}


def test_tpex_status_holiday_skips_transport_and_date_echo_is_required(tmp_path, monkeypatch):
    from app.market.tw_corporate_events import refresh_tpex_daily_status
    from app.market.providers import _http
    from app.market.providers.tw_trading_status import TPEX_STATUS_REPORTS
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs["params"]["date"])
        return SimpleNamespace(content=b'{"stat":"ok","date":"20261124"}', url=TPEX_STATUS_REPORTS["daily"],
                               raise_for_status=lambda: None)
    monkeypatch.setattr(_http, "get", get)
    for day, status in [(date(2026, 11, 22), "not_applicable"), (DAY, "error")]:
        result = refresh_tpex_daily_status(day, timeout_seconds=3, cache_path=tmp_path / "events.json")
        assert result["status"] == status
        assert result["request_count"] == len(calls)
    assert calls == ["2026/11/25"]


def test_exchange_notice_uses_trading_halt_only_and_requires_matching_document():
    subject = "受益憑證（證券代號：0050）分割相關時程及作業。"
    ref = "臺證上二字第1140008401號"
    record = {"主旨": subject, "發文日期": "中華民國114年5月14日", "發文機關": "臺灣證券交易所股份有限公司",
              "發文字號": ref, "公告事項": "受益憑證停止在市場買賣日期：自114年6月11日起至114年6月17日。\n"
              "停止受益人名簿記載變更起迄日期：自114年6月13日起至114年6月17日。\n"
              "新受益憑證上市開始買賣暨舊受益憑證終止上市日期：114年6月18日。"}
    kw = dict(subject=subject, reference=ref, instrument=SimpleNamespace(symbol="0050", instrument_type="etf"),
              receipt={"url": "https://www.twse.com.tw", "content_hash": "0"*64, "receipt_id": "r", "fetched_at": "2025-06-19T00:00:00Z"})
    halted, resumed, basis = _notice_events(record, **kw)
    assert basis["notice_only"] and basis["subtype"] == "etf_split_or_reverse"
    assert basis["start_date"] == resumed["start_date"]
    assert (halted["start_date"], halted["end_date"], resumed["start_date"]) == ("2025-06-11", "2025-06-17", "2025-06-18")
    other = {**record, "公告事項": record["公告事項"].split("\n", 1)[1]}
    assert _notice_events(other, **kw) == []
    with pytest.raises(ValueError):
        _notice_events({**record, "發文字號": "different"}, **kw)


def test_terminal_listing_notice_does_not_resume_or_transfer_prices_to_successor():
    subject = "上市公司（公司代號：2867）上市有價證券停止買賣暨終止上市日期。"
    row = {"主旨": subject, "發文機關": "臺灣證券交易所", "發文日期": "115年7月28日",
           "發文字號": "fixture", "公告事項": "一、轉換股份予其他公司（公司代號：2884）。\n"
           "二、停止買賣開始日期：民國115年8月20日。\n三、終止上市日期：民國115年9月1日。\n"
           "四、最後交易日期：民國115年8月19日。\n六、終止上市證券代號、簡稱及辦理股務機構：\n(一)代號：2867。"}
    args = dict(subject=subject, reference="fixture", instrument=SimpleNamespace(symbol="2867"),
                receipt={"url": "https://www.twse.com.tw", "content_hash": "0"*64, "receipt_id": "r",
                         "fetched_at": "2026-11-26T09:00:00Z"})
    events = _notice_events(row, **args)
    assert [(e["stock_id"], e["event_type"], e["start_date"], e["end_date"]) for e in events] == [
        ("2867", "suspension", "2026-08-20", "2026-08-31"),
        ("2867", "delisting", "2026-09-01", "2026-09-01"),
    ]
    assert not _notice_events({**row, "公告事項": row["公告事項"].replace("代號：2867", "代號：2884")}, **args)
    with pytest.raises(ValueError, match="INTERVAL_CONFLICT"):
        _notice_events({**row, "公告事項": row["公告事項"].replace("8月19日", "8月21日")}, **args)
