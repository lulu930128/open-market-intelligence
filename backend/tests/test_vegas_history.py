"""Regression tests for imported history, separate from canonical eligibility."""
from datetime import date, timedelta
import gzip
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from app.research import vegas_history as study


@pytest.fixture(scope="module")
def importer():
    return runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/publish-vegas-study.py"))


def test_report_gap_requires_unchanged_price_scale(importer):
    days = [date(2025, 8, 4), date(2025, 8, 1), date(2025, 7, 31)]
    record = SimpleNamespace(open_price=100, high_price=102, low_price=99, close_price=100, trade_volume=1000)
    reports = {("TWSE", d): ({"2330": record}, str(d)) for d in days}
    rows = {d: [50, 51, 49.5, 50, 45, 100] for d in days[::2]}
    fill = importer["fill_report_gaps"]
    receipts = fill(rows, days, "TWSE", "2330", reports)
    assert rows.pop(days[1]) == [50, 51, 49.5, 50, 45, 1000]
    assert len(receipts["2025-08-01"]) == 3
    rows[days[0]][4] = 46
    assert not fill(rows, days, "TWSE", "2330", reports)
    rows[days[0]][3:5] = [100, 90]
    assert not fill(rows, days, "TWSE", "2330", reports)


def test_exclude_partial_and_invalid_bars(importer, tmp_path):
    days = [date(2026, 12, 17), date(2026, 12, 16)]
    meta = dict(symbol="AAPL", exchangeName="NMS", exchangeTimezoneName="America/New_York",
                instrumentType="EQUITY", currency="USD", dataGranularity="1d")
    quote = dict(open=[99]*3, high=[101]*3, low=[98]*3, close=[100]*3, volume=[0, 100, 200])
    result = dict(meta=meta, timestamp=[1797431400, 1797517800, 1797604200],
                  indicators={"quote": [quote], "adjclose": [{"adjclose": [98, 99, 100]}]})
    data = json.dumps({"chart": {"result": [result]}}).encode()
    header = json.dumps(dict(market="US", symbol="AAPL", sha256=hashlib.sha256(data).hexdigest()))
    path = tmp_path / "receipt.gz"
    path.write_bytes(gzip.compress(header.encode() + b"\n" + data))
    load = importer["load_rows"]
    _, bars, _, _ = load(path, "US", "AAPL", "NASDAQ", days, {})
    assert [b[0] for b in bars] == ["2026-12-17"]
    with pytest.raises(ValueError, match="identity"):
        load(path, "US", "AAPL", "NYSE", days, {})
    path.write_bytes(gzip.compress(header.encode() + b"\n" + data + b" "))
    with pytest.raises(ValueError, match="receipt"):
        load(path, "US", "AAPL", "NASDAQ", days, {})


def test_research_chart_and_filter_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "HISTORY_ROOT", tmp_path)
    first = date(2024, 1, 1)
    bars = [[str(first + timedelta(days=i)), 100, 101, 99, 100, 90, 1000] for i in range(676)]
    bars[-1][1:6] = [101, 110, 100, 110, 99]
    latest = study.calculate_history(bars)[-1]
    assert latest.signal == "breakout"
    folder = tmp_path / "US" / str(latest.day) / "normalized"
    folder.mkdir(parents=True)
    raw = json.dumps(bars).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = folder / (digest + ".json.gz")
    path.write_bytes(gzip.compress(raw))
    item = study.StudyRow(symbol="ABC", name=None, sessions=676, receipt="test", close=110,
                          history=digest, repairs={}, latest=latest)
    snapshot = study.Study(market="US", basis=latest.day, universe=1, checked=1, rejected={}, qualified=[item])
    (tmp_path / "US/latest.json").write_text(snapshot.model_dump_json())
    assert study.screen_history("TW", "breakout") is None
    assert study.screen_history("US", "pullback")["items"] == []
    assert study.screen_history("US", "breakout")["items"][0]["symbol"] == "ABC"
    assert study.history_chart("US", "ABC", first) is None
    chart = study.history_chart("US", "ABC", latest.day)
    assert chart["points"][-1] == latest
    assert chart["candles"][-1]["close"] == pytest.approx(110)
    path.write_bytes(gzip.compress(b"[]"))
    with pytest.raises(ValueError, match="digest"):
        study.history_chart("US", "ABC", latest.day)
