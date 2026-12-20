"""Only parse results may be shared. Every read still needs an exact dated receipt."""

import hashlib
import json
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.market import daily_price_repository as daily
from app.market.providers import tw_official_daily as official
from app.market_data.contracts import InstrumentType


DAY = date(2026, 8, 24)
NOW = datetime(2026, 8, 24, 10, tzinfo=timezone.utc)


def receipt(venue, *, volume="177", regular=False, serial=7):
    if venue == "TWSE":
        resource = official.TWSE_RWD_DAILY_RESOURCE_ID
        fields = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額",
                  "開盤價", "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差"]
        blank = ["sample", volume, "9", "10,849", "--", "--", "--", "--", "", ""]
        priced = ["sample", "1000", "1", "10,000", "10", "10", "10", "10", "+", "0"]
    else:
        resource = official.TPEX_DATED_DAILY_RESOURCE_ID
        fields = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價",
                  "成交股數", "成交金額(元)", "成交筆數"]
        blank = ["sample", "---", "---", "---", "---", "---", "61.29", volume, "10,849", "9"]
        priced = ["sample", "10", "0", "10", "10", "10", "10", "1000", "10000", "1"]
    table = {"date": "20260824", "fields": fields, "data": [
        ["1020", *priced], ["1021", *blank], ["1022", *blank],
        ["1023", *blank], ["1023", *blank], ["1024", *priced], ["1024", *blank],
    ]}
    if regular:
        table["notes"] = ["本統計資訊僅含一般交易，不含零股、盤後定價、鉅額、拍賣、標購。"]
    text = json.dumps({"date": "20260824", "stat": "OK" if venue=="TWSE" else "ok", "tables": [table]})
    return SimpleNamespace(raw_text=text, content_hash=hashlib.sha256(text.encode()).hexdigest(),
                           url=daily._daily_report_url(resource, DAY), id=serial, fetched_at=NOW,
                           parser_version=official.parser_version_for_resource(resource))


@pytest.mark.parametrize("venue", ["TWSE", "TPEX"])
def test_replay_shares_counts_and_never_receipt_or_missing_evidence(monkeypatch, venue):
    monkeypatch.setattr(daily, "_unpriced_by_report", OrderedDict())
    repo = daily.TaiwanOfficialDailyBarRepository(None)
    select = Mock()
    repo._stored_daily_report_rows = select
    name = "parse_twse_rwd_official_daily_payload" if venue=="TWSE" else "parse_tpex_dated_daily_payload"
    parse = Mock(wraps=getattr(official, name))
    monkeypatch.setattr(official, name, parse)

    def read(raw, symbol, cutoff=NOW):
        select.return_value.first.return_value = raw
        instrument = SimpleNamespace(venue=venue, symbol=symbol, instrument_type=InstrumentType.STOCK)
        result = repo.replay_unpriced_day_activity(instrument, DAY, cutoff)
        assert select.call_args.kwargs["as_of"] == cutoff
        return result

    first = receipt(venue)
    assert read(first, "1021")[0].volume == 177
    for symbol in ["1020", "1023", "1024", "1025"]:
        assert not read(first, symbol)
    later = NOW + timedelta(minutes=3)
    second = receipt(venue, serial=8)
    second.fetched_at = later
    evidence, = read(second, "1022", later)
    assert evidence.lineage.raw_receipt_id == "raw_fetch_result:8"
    assert evidence.lineage.fetched_at == later
    assert parse.call_count == 1
    second.raw_text += "tampered"
    assert not read(second, "1022", later)
    assert not read(None, "1022")
    assert parse.call_count == 1
    assert read(receipt(venue, volume="201"), "1022")[0].volume == 201
    assert parse.call_count == 2
    if venue=="TWSE":
        assert not read(receipt(venue, regular=True), "1022")
    for i in range(34):
        read(receipt(venue, volume=str(100+i)), "1021")
    assert len(daily._unpriced_by_report) == 32
