from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import PortfolioReceipt
from app.portfolio.position_cost import PositionCostInput, save_position_cost
from app.portfolio.receipts import RevisionConflict
from app.portfolio.verified_close import verified_close_valuation


def request(**fields):
    return PositionCostInput(**dict(dict(market="US", position_id="pos-" + "1"*64,
        cost_activity_id="a"*64, symbol="TEST", quantity=3, average_cost="120.25",
        expected_revision=0, request_id=uuid4()), **fields))


@pytest.mark.parametrize("price", ["0", "-1", "1e2", "NaN", "1.2345678", "01", 23])
def test_invalid_manual_price(price):
    with pytest.raises(ValidationError):
        request(average_cost=price)


def test_cost_api_conflict_does_not_replace_average():
    from fastapi import FastAPI
    from offline_plan_http import OfflineClient
    from sqlalchemy.pool import StaticPool
    from app.routers import portfolio
    from app.db.session import get_db

    db_engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    PortfolioReceipt.__table__.create(db_engine)
    app = FastAPI()
    app.include_router(portfolio.router, prefix="/api/portfolio")
    client = OfflineClient(app)
    body = request().model_dump(mode="json")
    row = dict(symbol="TEST", account_ref="acct", position_type="cash", last_verified_quantity=3,
               cost_activity_id=body["cost_activity_id"], position_id=body["position_id"])
    book = dict(contract="omi.trade-plans.v1", market="US", account_ref="acct", positions=[row])
    with Session(db_engine) as db, patch.object(portfolio, "invoke", return_value=book) as read, patch(
        "app.portfolio.verified_close._close", return_value=(None, None)
    ):
        app.dependency_overrides[get_db] = lambda: db
        url = "/api/portfolio/position-cost"
        assert client.post(url, json=dict(body, action="Buy")).status_code == 422
        read.assert_not_called()
        response = client.post(url, json=body)
        assert response.status_code == 200 and response.json()["saved"] is True
        assert client.post(url, json=body).json() == response.json()
        assert client.post(url, json=dict(body, average_cost="99")).status_code == 409
        assert verified_close_valuation(db, "US", row)["average_cost"] == "120.25"
        for call in read.call_args_list:
            assert call.args == (None, "trade_status") and call.kwargs == {"market": "US"}


def test_cost_precedence_receipt_scope_and_clear():
    engine = create_engine("sqlite://")
    PortfolioReceipt.__table__.create(engine)
    p = dict(account_ref="account", position_id="pos-" + "1"*64, symbol="TEST", position_type="cash",
             last_verified_quantity=3, cost_activity_id="a"*64, last_verified_at="2026-12-18T10:00:00Z")
    book = dict(market="US", account_ref="account", contract="omi.trade-plans.v1", positions=[p])
    with Session(engine) as db, patch("app.portfolio.verified_close._close",
                                      return_value=(Decimal("127.50"), date(2026, 12, 18))):
        def save(r):
            return save_position_cost(db, r, book, verified_close_valuation)

        def read(**changes):
            return verified_close_valuation(db, "US", dict(p, **changes))

        assert read()["cost_source"] is None
        for field in [dict(quantity=1), dict(symbol="OTHER"), dict(cost_activity_id="b"*64)]:
            with pytest.raises(RevisionConflict):
                save(request(**field))
        initial = request()
        revision = save(initial)["revision"]
        assert save(initial)["revision"] == revision
        assert read()["total_cost"] == "360.75" and read()["unrealized_pnl"] == "21.75"
        assert read()["cost_source"] == "manual"
        for changed in [dict(account_ref="other"), dict(cost_activity_id="b"*64),
                        dict(last_verified_quantity=4), dict(position_id="pos-"+"2"*64)]:
            assert read(**changed)["average_cost"] is None
        with pytest.raises(RevisionConflict):
            save(request())
        p["display_fill_cost"] = dict(quantity=3, currency="USD", basis="VERIFIED_ENTRY_FILLS",
                                      average_cost="194.60", as_of=p["last_verified_at"])
        assert read()["cost_source"] == "fills"
        p["display_fill_cost"].update(basis="VERIFIED_ORDER_AVERAGE", order_count=1)
        assert read()["cost_source"] == "fills"
        assert read(display_fill_cost=dict(p["display_fill_cost"], quantity=2))["cost_source"] == "manual"
        assert read(display_fill_cost=dict(p["display_fill_cost"], currency="TWD"))["cost_source"] == "manual"
        assert read(last_verified_average_cost="194", last_verified_cost_basis="broker")["cost_source"] == "broker"
        with pytest.raises(RevisionConflict):
            save(request(expected_revision=revision))
        del p["display_fill_cost"]
        changed = save(request(average_cost="195", expected_revision=revision))
        assert read()["average_cost"] == "195"
        cleared = save(request(average_cost=None, expected_revision=changed["revision"]))
        assert read()["cost_revision"] == cleared["revision"] and read()["total_cost"] is None
