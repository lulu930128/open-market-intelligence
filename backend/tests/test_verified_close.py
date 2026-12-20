import json
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.portfolio import verified_close as module


def position(**kwargs):
    return dict(dict(symbol="TEST", position_type="cash", account_ref="acct",
                     last_verified_quantity=7, last_verified_at="2026-12-15T01:00:00+00:00"), **kwargs)


@pytest.mark.parametrize("changes", [dict(last_verified_quantity=q) for q in (None, 0, -1, True)] +
                         [dict(position_type="short_selling")])
def test_skip_unverified_or_non_cash(changes):
    assert module.verified_close_valuation(None, "TW", position(**changes)) is None


def test_us_missing_cost_and_decimal_mark():
    evidence = SimpleNamespace(price=Decimal("12.12"), facts_usable=True, as_of=date(2026, 12, 18),
                               source_kind="canonical_completed_daily_close", limitations=["PRICE_BASIS_RAW"])
    with patch.object(module, "read_us_valuation_price", return_value=evidence):
        p = position(last_verified_average_cost="13.01")
        mark = module.verified_close_valuation(None, "US", p)
        assert mark["market_value"] == "84.84" and mark["unrealized_pnl"] is None
        p["last_verified_cost_basis"] = "confirmed"
        mark = module.verified_close_valuation(None, "US", p)
        assert mark["unrealized_pnl"] == "-6.23" and mark["currency"] == "USD"
        evidence.facts_usable = False
        mark = module.verified_close_valuation(None, "US", p)
        assert mark["close"] is mark["market_value"] is mark["unrealized_pnl"] is None
        assert mark["total_cost"] == "91.07"


def test_verified_portfolio_snapshot_is_projection_only():
    db = MagicMock()
    stamp = datetime(2026, 12, 17, tzinfo=timezone.utc)
    observation = dict(quantity=7, quantity_unit="SHARES", received_at=stamp.isoformat(), cost_basis="AVG_PRICE0",
                       cost_amount=105, reason_codes=[])
    evidence = dict(snapshot_id="s", broker_observation=observation, quantity_source="kgi_native",
                    cost_source="kgi_native", cost_basis="AVG_PRICE0", manual_fields=[])
    item = SimpleNamespace(confirmed_at=stamp, observed_at=stamp, quantity=7, cost_amount=105,
                           evidence_json=json.dumps(evidence))
    receipt = SimpleNamespace(operation_id="native:s", result_json=json.dumps(
        dict(complete=False, status="partial", observation_accepted=True, unresolved_count=0)))
    db.query().join().filter().one_or_none.return_value = (item, receipt)
    p = position()
    def read():
        return module.verified_close_valuation(db, "TW", p, requested_at=stamp)
    with patch.object(module, "_close", return_value=(Decimal("16"), stamp.date())):
        assert read()["quantity_source"] == "portfolio"
        assert read()["portfolio_batch_status"] == "partial"
        assert read()["unrealized_pnl"] == "7"
        assert p == position()
        evidence["manual_fields"] = ["cost_amount"]
        item.evidence_json = json.dumps(evidence)
        assert read()["quantity_source"] == "native" and read()["total_cost"] is None
        item.evidence_json = json.dumps(dict(evidence, manual_fields=[]))
        p["last_verified_at"] = stamp.isoformat()
        assert read()["quantity_source"] == "native"


def test_catalog_mark_is_optional_and_cannot_replace_native_evidence():
    from sqlalchemy.exc import OperationalError
    from app.routers import trade_plans

    row = position(position_id="pos", broker_reported_quantity=None, managed_quantity=None,
                   allocations={}, allocation_upper={}, pending_inventory={}, disputed_quantity=None,
                   unmanaged_quantity=None, open_order_reserved_quantity=None, executable_quantity=None,
                   state="RECONCILING", protection_enabled=False, reconciliation_status="UNKNOWN",
                   unmanaged_state=None, unmanaged_protection_enabled=False)
    book = dict(contract="omi.trade-plans.v1", account_ref="acct", market="TW", positions=[row], plans=[])
    db = MagicMock()
    with patch.object(trade_plans, "invoke", return_value=book), patch.object(
        trade_plans, "verified_close_valuation"
    ) as value:
        value.side_effect = OperationalError("unavailable", {}, Exception())
        result = trade_plans.catalog(db).positions[0]
        assert result.close_valuation is None and result.executable_quantity is None
        assert result.last_verified_quantity == 7 and result.broker_reported_quantity is None
        value.reset_mock()
        book["account_ref"] = "another"
        assert trade_plans.catalog(db).positions[0].close_valuation is None
        value.assert_not_called()
