import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.db.models import AppSetting
from app.research import futures_study as study
from app.settings.futures_research import Limits, read_limits, save_limits
from app.market.providers.taifex_index_margin import parse_margins


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    AppSetting.__table__.create(engine)
    monkeypatch.setattr(study, "read_contract_months", lambda db, symbol: dict(
        trade_date="2026-12-18", status="current", rows=[dict(contract_month="202701")]))
    with Session(engine) as session:
        yield session
    engine.dispose()


def scenario(**values):
    return study.Scenario(**{**dict(symbol="TMF", contract="TMF", direction="short", month="202701",
                                    entry=30000, stop=30100, tp=29750), **values})


def test_limits_and_single_exit(db):
    assert read_limits(db).max_contracts == 1 and db.query(AppSetting).count() == 0
    raw = study.evaluate(db, scenario())
    assert raw["status"] == "unverified" and raw["margin_twd"] is None
    limits = Limits(margin_twd=50000, loss_twd=1000, max_contracts=1)
    assert save_limits(db, limits) == limits
    result = study.evaluate(db, scenario(held=0, broker_margin=50000))
    assert result["status"] == "within_input_limits" and not result["execution_ready"]
    assert result["exit_quantity"] == 1 and result["reward_risk"] == 2.5
    assert result["target_profit"] == 2500 and result["stop_loss"] == 1000
    assert len(study.evaluate(db, scenario(held=1, broker_margin=50001, stop=30101))["blocked"]) == 3
    assert study.evaluate(db, scenario(direction="long", tp=30500, stop=29950))["stop_loss"] == 500


@pytest.mark.parametrize("bad", [dict(month="202702"), dict(stop=29000), dict(tp=30001),
                                  dict(entry=30000.2), dict(quantity=0), dict(contract="TXF"), dict(tp2=1)])
def test_invalid_plan(db, bad):
    with pytest.raises(ValueError):
        study.evaluate(db, scenario(**bad))


def test_stock_contract(db, monkeypatch):
    monkeypatch.setattr(study, "read_contracts", lambda code: dict(
        status="stale", as_of="2026-12-18", contracts=[dict(code="QFF", shares=100, initial_pct=13.5)]))
    save_limits(db, Limits(margin_twd=10000, loss_twd=500, max_contracts=2))
    s = scenario(symbol="2330",contract="QFF", entry=1000, stop=1005, tp=990, held=0)
    result = study.evaluate(db, s)
    assert result["margin_twd"] == 13500 and result["status"] == "excluded"
    assert result["pending"] and result["stop_loss"] == 500


def test_index_margin_layout():
    html = "更新日期：2026/08/12<table>"
    for symbol, amount in [("商品別","原始保證金"),("臺股期貨","701,000"),("小型臺指","175,250"),("微型臺指期貨","35,050")]:
        html += f"<tr><td>{symbol}</td><td>結算保證金</td><td>維持保證金</td><td>{amount}</td></tr>"
    assert parse_margins(html+"</table>")["initial_twd"]["TMF"] == 35050
    with pytest.raises(ValueError):
        parse_margins(html.replace("原始","維持"))


@pytest.mark.parametrize("bad", [0, -1, True, 1.2, "100"])
def test_no_implicit_limit_coercion(bad):
    with pytest.raises(ValueError):
        Limits(margin_twd=bad, loss_twd=1, max_contracts=1)
