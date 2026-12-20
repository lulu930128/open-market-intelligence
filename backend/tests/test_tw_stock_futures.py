from datetime import datetime, timedelta

import pytest
from app.market import tw_stock_futures as owner
from app.market.providers.taifex_stock_futures import HEADER, parse_table


def table():
    def row(fields):
        return "<tr>" + "".join(f"<td>{x}</td>" for x in fields) + "</tr>"
    def item(index, code, name):
        return row([index, code, "2330", name, "公司", "級距1", "10%", "10.35%", "13.5%"])
    return ("更新日期：2026/12/18<table class='table_f'>" + row(HEADER) +
            item(1, "CDF", "台積電期貨") + item(2, "QFF", "小型台積電期貨") +
            "</table><p>同標的證券之股票期貨</p>")


@pytest.mark.parametrize("before,after", [("QFF", "CDF"), ("13.5%", "-"), ("同標的證券", "其他"), ("更新日期", "")])
def test_invalid_publication(before, after):
    with pytest.raises(ValueError):
        parse_table(table().replace(before, after))


def test_read_only_filter_and_failure_keeps_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(owner, "_SNAPSHOT", tmp_path / "reference.json")
    basis, rows = parse_table(table())
    assert basis.isoformat() == "2026-12-18"
    today = datetime.now(owner._TZ).date()
    monkeypatch.setattr(owner, "fetch_table", lambda: (today, rows))
    assert owner.read_contracts()["status"] == "unavailable"
    assert not owner._SNAPSHOT.exists()
    assert owner.refresh_contracts()["status"] == "available"
    assert owner.read_contracts("9999")["status"] == "not_listed"
    selected = owner.read_contracts("2330")["contracts"]
    assert [(x["code"], x["shares"]) for x in selected] == [("QFF", 100), ("CDF", 2000)]
    assert selected[0]["initial_pct"] == 13.5
    monkeypatch.setattr(owner, "fetch_table", lambda: (today - timedelta(days=5), rows))
    assert owner.refresh_contracts()["refresh_error"] == "unexpected_publication_date"
    assert owner.read_contracts()["as_of"] == today.isoformat()
    monkeypatch.setattr(owner, "_SNAPSHOT", tmp_path / "old.json")
    assert owner.refresh_contracts()["status"] == "stale"
    monkeypatch.setattr(owner, "fetch_table", lambda: parse_table("invalid"))
    assert owner.refresh_contracts()["refresh_error"] == "ValueError"
    assert owner.read_contracts()["contracts"] == selected
