"""Read-only concentration across active Portfolio rows within one market."""
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.models import StockMaster
from app.market.taiwan_industries import normalize_tw_industry_label
from app.portfolio.service import holdings_summary
from app.portfolio.valuation import read_portfolio_market_valuation, value_position
from app.us_market.classification import read_us_classification


def read_risk(db, market, *, budget=None, sector_limit=None, symbol_limit=None):
    now = datetime.now(timezone.utc)
    ledger = holdings_summary(db, market=market)
    positions = ledger["holdings"]
    currency = {"tw": "TWD", "us": "USD"}[market]
    symbols = sorted({p["symbol"] for p in positions})
    sectors = {}
    if market == "tw":
        for symbol, raw in db.execute(select(StockMaster.stock_id, StockMaster.industry)
                                      .where(StockMaster.stock_id.in_(symbols))).all():
            label = normalize_tw_industry_label(raw, fallback="")
            if label not in {"", "-", "未分類", "unmapped_raw_industry"}:
                sectors[symbol] = label
    elif symbols:
        profiles = read_us_classification(db, now=now, member_symbols=symbols)["profiles"]
        sectors = {k: f'{p["taxonomy"]} · {p["sector"]}' for k, p in profiles.items() if p["sector"]}
    prices = {}
    excluded = []
    gross = defaultdict(float)
    groups = defaultdict(float)
    net = 0.0
    for p in positions:
        symbol = p["symbol"]
        reason = None
        if p["id"] in ledger["unconfirmed_positions"]:
            reason = "unconfirmed"
        elif p["currency"] != currency:
            reason = "currency"
        elif len(symbols) > 100:
            reason = "scope_over_100"
        else:
            if symbol not in prices:
                prices[symbol] = read_portfolio_market_valuation(
                    db, market=market, symbol=symbol, requested_at=now)
            quote = prices[symbol]
            value = value_position(side=p["side"], quantity=p["quantity"], cost_amount=None,
                                   price=float(quote.price) if quote.price is not None else None)
            if not quote.research_usable or quote.currency != currency or value["signed_exposure"] is None:
                reason = "valuation_or_side"
        if reason:
            excluded.append(dict(symbol=symbol, reason=reason))
            continue
        gross[symbol] += value["gross_exposure"]
        groups[sectors.get(symbol) or None] += value["gross_exposure"]
        net += value["signed_exposure"]

    total = sum(gross.values()) or None

    def weights(values, limit):
        rows = []
        for label, amount in sorted(values.items(), key=lambda pair: -pair[1]):
            pct = amount / total * 100 if total else None
            rows.append(dict(label=label, amount=amount, weight=pct,
                             above_limit=pct > limit if pct is not None and limit and label else None))
        return rows

    observation = ledger["latest_observation"] or {}
    return dict(market=market, currency=currency, revision=ledger["revision"], as_of=now,
                scope="ACTIVE_PORTFOLIO_ONLY", execution_ready=False,
                last_observation_complete=observation.get("complete"),
                last_observation_as_of=observation.get("source_as_of"),
                positions=len(positions), included=len(positions)-len(excluded), excluded=excluded,
                gross=total, net=net if total else None,
                budget_utilization=total / budget * 100 if total and budget else None,
                symbols=weights(gross, symbol_limit), sectors=weights(groups, sector_limit),
                valuations={s: q.model_dump(mode="json") for s, q in prices.items()})
