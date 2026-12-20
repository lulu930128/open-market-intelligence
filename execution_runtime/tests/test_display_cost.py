"""Display-only estimates against an isolated SDK-shaped US session."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from execution_runtime.application import ExecutionApplication
from execution_runtime.review import Draft
from execution_runtime.runtime import ExecutionRuntime
from .fake_sdk import Frame, DAY
from .fake_us_sdk import DualFactory, US_ACCOUNT, SYMBOL, us_command
from .test_us_quote_observation import Quote


@pytest.fixture
def desk(tmp_path):
    factory = DualFactory()
    broker = factory.us
    broker.shares = 0
    broker.StockPositionReport = lambda: Frame(
        [dict(symbol=SYMBOL, Qty=broker.shares, market="US", currency="USD", customer_id=US_ACCOUNT)],
        {"symbol", "Qty", "currency"})
    broker.get_position = lambda: Frame(
        [dict(symbol=SYMBOL, market="US", quantity_td=broker.shares)], {"symbol", "market", "quantity_td"})

    def bind():
        session = factory()
        session.api.USQuote = Quote()
        return replace(session, account_id=US_ACCOUNT,
                       us=replace(session.us, environment="PRODUCTION", report_timezone=None),
                       native_session=True)

    broker.clock = datetime.fromisoformat(DAY).replace(hour=14, tzinfo=timezone.utc)
    rt = ExecutionRuntime(tmp_path / "fixture.sqlite", market="US", account_id=US_ACCOUNT,
                          trade_date=DAY, session_factory=bind, clock=lambda: broker.clock,
                          strategy_effects=False, native_prices=True)
    with patch("execution_runtime.runtime.Thread.start"):
        rt.start()
    rt._strategy_worker = None
    try:
        rt.reconcile()
        broker.clock += timedelta(seconds=1)
        app = ExecutionApplication(rt)
        draft = app.draft(Draft(us_command(environment="PRODUCTION"), "fixture-owner", "MANUAL"))
        preview = app.preview(draft["review_id"], expected_revision=1)
        app.confirm(preview["review_id"], expected_revision=preview["review_revision"],
                    expected_digest=preview["snapshot"]["digest"])
        broker.clock += timedelta(seconds=2)
        broker.shares = 2
        broker.rows[0].update(exe_qty="2", exe_avg_price="12.35")
        yield rt, broker
    finally:
        rt.close()


def read(rt):
    rt.reconcile()
    return next(p for p in rt.trade_status()["positions"] if p["symbol"] == SYMBOL)


def test_order_average_and_manual_round_trip(desk):
    rt, broker = desk
    pos = read(rt)
    assert pos["display_fill_cost"] == dict(
        average_cost="12.35", quantity=2, currency="USD", basis="VERIFIED_ORDER_AVERAGE",
        as_of=pos["last_verified_at"], fill_count=None, order_count=1, fees_included=False)
    assert pos["last_verified_average_cost"] is None
    broker.clock += timedelta(hours=1)
    assert read(rt)["cost_activity_id"] == pos["cost_activity_id"]
    broker.rows[0].pop("exe_avg_price")
    broker.rows.append(dict(broker.rows[0], orderno="old", orig_seqnum="sold",
                            BuySell="S", trade_date="2025/01/02 10:00:00"))
    same = read(rt)
    assert same["cost_activity_id"] == pos["cost_activity_id"]
    assert same["display_fill_cost"]["average_cost"] == "12.35"
    for side in ("S", "B"):
        broker.rows.append(dict(broker.rows[0], orderno="manual-" + side, orig_seqnum="ext-" + side,
                                BuySell=side))
    new = read(rt)
    assert new["cost_activity_id"] != pos["cost_activity_id"]
    assert new["display_fill_cost"] is None
    broker.rows.clear()
    assert read(rt)["cost_activity_id"] == new["cost_activity_id"]


def test_contradictory_order_average_suppresses_cost(desk):
    rt, broker = desk
    assert read(rt)["display_fill_cost"]["average_cost"] == "12.35"
    broker.rows[0]["exe_avg_price"] = "12.25"
    assert read(rt)["display_fill_cost"] is None
    assert read(rt)["display_fill_cost"] is None


@pytest.mark.parametrize("changes", [
    {"exe_avg_price": None}, {"exe_avg_price": "NaN"}, {"exe_avg_price": "18.00"},
    {"exe_qty": "1"}, {"orig_seqnum": "another"}, {"BuySell": "S"},
    {"customer_id": "different"}, {"trade_date": "2025/01/02 10:00:00"},
])
def test_uncertain_order_never_estimates(desk, changes):
    rt, broker = desk
    broker.rows[0].update(changes)
    assert read(rt)["display_fill_cost"] is None
