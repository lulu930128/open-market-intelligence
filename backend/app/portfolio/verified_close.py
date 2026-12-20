"""Read-only cash position marks at completed, unadjusted closes."""
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation

from app.db.models import PortfolioHolding, PortfolioReceipt, utc_now
from app.portfolio.position_cost import display_cost
from app.market.daily_ohlcv_platform import read_taiwan_official_daily
from app.market.taiwan_rules import expected_daily_price_date
from app.market.trading_calendar import TAIWAN_TZ
from app.us_market.valuation import read_us_valuation_price


def _positive(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def _close(db, market, symbol, now):
    if market == "US":
        value = read_us_valuation_price(db, symbol=symbol, requested_at=now)
        if (value.facts_usable and value.source_kind == "canonical_completed_daily_close"
                and value.as_of and "PRICE_BASIS_RAW" in value.limitations):
            return _positive(value.price), value.as_of
    else:
        expected = expected_daily_price_date(now=now.astimezone(TAIWAN_TZ))
        try:
            result = read_taiwan_official_daily(db, stock_id=symbol, requested_at=now, limit=1,
                                                from_date=expected, to_date=expected).resolved
        except ValueError:
            return None, None
        if result.health.facts_usable and result.bars:
            bar = result.bars[-1]
            if (bar.price_basis == "raw" and bar.finalization.value in ("final", "corrected")
                    and bar.end_at.astimezone(TAIWAN_TZ).date() == expected):
                return _positive(bar.close_price), expected
    return None, None


def _string(value):
    return format(value, "f") if value is not None else None


def _timestamp(value):
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else value
        return moment if isinstance(moment, datetime) and moment.tzinfo else None
    except ValueError:
        return None


def _object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _newer_cash(db, position, previous, now):
    account = position.get("account_ref")
    if not account or account == "unbound" or not previous:
        return None
    holding, receipt = PortfolioHolding, PortfolioReceipt
    pair = (db.query(holding, receipt).join(receipt, holding.revision == receipt.revision)
            .filter(holding.account_ref == account, receipt.account_ref == account,
                    holding.market == "tw", receipt.market == "tw", receipt.kind == "inventory",
                    receipt.observation_accepted.is_(True), holding.symbol == position["symbol"],
                    holding.side == "long", holding.position_type == "cash", holding.currency == "TWD",
                    holding.quantity == position["last_verified_quantity"], holding.quantity_unit == "SHARES",
                    holding.source == "kgi_native", holding.is_active.is_(True),
                    holding.reconciliation_status == "observed").one_or_none())
    if not pair:
        return None
    item, packet = pair
    when = _timestamp(item.confirmed_at)
    result = _object(packet.result_json)
    evidence = _object(item.evidence_json)
    broker = evidence.get("broker_observation")
    if (not when or not previous < when <= now or item.observed_at != when
            or result.get("status") not in ("partial", "complete", "available")
            or result.get("observation_accepted") is not True
            or result.get("unresolved_count") != 0 or not evidence.get("snapshot_id")
            or packet.operation_id != "native:" + str(evidence["snapshot_id"])
            or evidence.get("manual_fields") != [] or evidence.get("quantity_source") != "kgi_native"
            or evidence.get("cost_source") != "kgi_native" or not evidence.get("cost_basis")
            or not isinstance(broker, dict) or broker.get("reason_codes") != []
            or broker.get("quantity") != item.quantity or broker.get("quantity_unit") != "SHARES"
            or broker.get("cost_basis") != evidence["cost_basis"] or broker.get("cost_amount") != item.cost_amount
            or _timestamp(broker.get("received_at")) != when or not _positive(item.cost_amount)):
        return None
    # A verified positive row can stand alone. Never infer absent positions from this receipt.
    return when, _positive(item.cost_amount), "complete" if result.get("complete") is True else "partial"


def verified_close_valuation(db, market, position, *, requested_at=None):
    """Apply broker, verified fills, then owner cost. Never use order limits or quotes for cost."""
    qty = position.get("last_verified_quantity")
    symbol = position.get("symbol")
    if (market not in ("TW", "US") or position.get("position_type") != "cash"
            or type(qty) is not int or qty <= 0 or not symbol):
        return None
    basis = position.get("last_verified_cost_basis")
    average = (_positive(position.get("last_verified_average_cost"))
               if isinstance(basis, str) and basis.strip() else None)
    cost = average * qty if average is not None else None
    now = requested_at or utc_now()
    observed = _timestamp(position.get("last_verified_at"))
    source = "native"
    batch_status = None
    newer = _newer_cash(db, position, observed, now) if market == "TW" else None
    if newer:
        observed, cost, batch_status = newer
        average = cost / qty
        source = "portfolio"
    cost_source = "broker" if cost is not None else None
    cost_at = observed.isoformat() if observed and cost is not None else None
    revision = 0
    if cost is None:
        average, cost_source, cost_at, revision = display_cost(db, market, position)
        cost = average * qty if average is not None else None
    close, day = _close(db, market, symbol, now)
    value = close * qty if close is not None else None
    pnl = value - cost if value is not None and cost is not None else None
    return dict(close=_string(close), close_date=day.isoformat() if close is not None else None,
                quantity_source=source, quantity_as_of=observed.isoformat() if observed else None,
                portfolio_batch_status=batch_status,
                cost_as_of=cost_at, cost_source=cost_source, cost_revision=revision,
                cost_activity_id=position.get("cost_activity_id"),
                market_value=_string(value), average_cost=_string(average), total_cost=_string(cost),
                unrealized_pnl=_string(pnl), currency="USD" if market == "US" else "TWD")
