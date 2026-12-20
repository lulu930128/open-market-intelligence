from unittest.mock import Mock, patch

from app.portfolio import risk


def test_partial_gross_net_and_sector_budget():
    positions = [dict(id=i, symbol=s, side=side, quantity=1, currency="USD")
                 for i, (s, side) in enumerate([("A", "long"), ("A", "short"), ("B", "long"),
                                               ("C", "long"), ("D", "long")])]
    ledger = dict(holdings=positions, unconfirmed_positions=[3], revision=1, latest_observation={"complete": False})
    def read(db, **args):
        return Mock(price=100, currency="USD", research_usable=args["symbol"] != "D")
    with patch.object(risk, "holdings_summary", return_value=ledger), patch.object(
            risk, "read_us_classification", return_value={"profiles": {"A": {"sector": "Energy", "taxonomy": "SIC"}}}
    ), patch.object(risk, "read_portfolio_market_valuation", side_effect=read) as reader:
        result = risk.read_risk(None, "us", budget=200, sector_limit=50, symbol_limit=70)
    assert reader.call_count == 3
    assert result["gross"] == 300 and result["net"] == 100
    assert result["budget_utilization"] == 150
    assert result["included"] == 3 and not result["last_observation_complete"]
    assert result["sectors"][0]["above_limit"] is True
    assert result["sectors"][1]["above_limit"] is None
    assert result["symbols"][0]["above_limit"] is False


def test_absent_rows_do_not_imply_flat():
    with patch.object(risk, "holdings_summary", return_value=dict(
            holdings=[], unconfirmed_positions=[], revision=0, latest_observation=None)):
        result = risk.read_risk(None, "us", budget=200)
    assert result["gross"] is result["net"] is result["budget_utilization"] is None


def test_taiwan_industry_normalization_and_unmapped():
    db = Mock()
    db.execute.return_value.all.return_value = [("A", "01"), ("B", "水泥工業"), ("C", "99")]
    ledger = dict(holdings=[dict(id=i, symbol=s, side="long", quantity=1, currency="TWD")
                            for i, s in enumerate("ABC")],
                  unconfirmed_positions=[], revision=1, latest_observation=None)
    with patch.object(risk, "holdings_summary", return_value=ledger), patch.object(
            risk, "read_portfolio_market_valuation", return_value=Mock(
                price=100, currency="TWD", research_usable=True)):
        result = risk.read_risk(db, "tw")
    assert [(s["label"], s["amount"]) for s in result["sectors"]] == [("水泥工業", 200), (None, 100)]
