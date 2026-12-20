"""Cross-sectional research only. No refresh or execution-price resolution."""
from collections import defaultdict
from statistics import median
from math import isfinite
from sqlalchemy import and_, or_

from app.db.models import (InstitutionalTradeDaily, MarketDailyPrice, RawFetchResult,
                           SourceRegistry, StockMaster, utc_now, USDailyPrice)
from app.market.daily_price_repository import taiwan_official_daily_release_qualified_filter
from app.market.taiwan_industries import normalize_tw_industry_label
from app.market.trading_calendar import previous_taiwan_trading_day
from app.market_data.contracts import InstrumentType
from app.us_market.daily_price_eligibility import us_daily_expected_receipt_filter, us_daily_sql_eligibility_filters
from app.us_market.trading_calendar import previous_us_trading_day


def sessions(market, basis, count):
    previous = previous_taiwan_trading_day if market == "TW" else previous_us_trading_day
    days = [basis]
    for _ in range(count - 1):
        days.append(previous(days[-1], include_value=False))
    return days


def price_panel(db, market, symbols, dates):
    """Legacy scan diagnostics only. Omit disagreeing candidates, never pick a provider."""
    tw = market == "TW"
    p = MarketDailyPrice if tw else USDailyPrice
    symbol = p.stock_id if tw else p.symbol
    query = (db.query(symbol, p.trade_date, p.close_price, p.trade_volume)
             .select_from(p).join(RawFetchResult, RawFetchResult.id == p.raw_result_id)
             .join(SourceRegistry, SourceRegistry.id == p.source_id)
             .filter(symbol.in_(symbols), p.trade_date.in_(dates), p.close_price > 0))
    if tw:
        query = query.filter(taiwan_official_daily_release_qualified_filter(), p.trade_volume > 0)
    else:
        query = query.filter(*us_daily_sql_eligibility_filters(instrument_type=InstrumentType.STOCK),
                             p.price_basis == "raw",
                             or_(*(and_(p.trade_date == d, us_daily_expected_receipt_filter(d)) for d in dates)))
    panel = {}
    for key, day, price, volume in query:
        pair = (float(price), float(volume) if volume else None)
        if not isfinite(pair[0]) or (key, day) in panel and panel[key, day] != pair:
            panel[key, day] = None
        else:
            panel[key, day] = pair
    return panel


def metadata(db, market, symbols, dates):
    industries, flows = {}, {}
    if market == "TW":
        for key, raw in db.query(StockMaster.stock_id, StockMaster.industry).filter(StockMaster.stock_id.in_(symbols)):
            industry = normalize_tw_industry_label(raw)
            if industry not in {"-", "unmapped_raw_industry", "未分類"}:
                industries[key] = industry
        t = InstitutionalTradeDaily
        for key, day, net in db.query(t.stock_id, t.trade_date, t.total_institutional_net).filter(
                t.stock_id.in_(symbols), t.trade_date.in_(dates)):
            flows[key, day] = float(net) if net is not None and (key, day) not in flows else None
    else:
        from app.us_market.classification import read_us_classification
        profiles = read_us_classification(db, now=utc_now(), member_symbols=symbols)["profiles"]
        industries = {s: r["sector"] if r["taxonomy"] == "SIC" else "Provider / " + r["sector"]
                      for s, r in profiles.items() if r["sector"]}
    return industries, flows


def observation_features(points):
    if len(points) < 26:
        return None
    return {str(i): [points[-1-i]["close"], points[-1-i].get("volume")] for i in (0, 1, 5, 20, 25)}


def metrics(closes, sector, net, market, source):
    row = dict(sector=sector, price_source=source, flow=None, flow_kind=None)
    if net is not None:
        row.update(flow=net, flow_kind="institutional_net_shares")
    if not all(closes.get(str(i)) and closes[str(i)][0] > 0 for i in (0, 5, 20, 25)):
        return row
    price, volume = closes["0"]
    if market == "US" and closes.get("1") and volume and closes["1"][1]:
        prior, prior_volume = closes["1"]
        row.update(flow=round((1 if price > prior else -1 if price < prior else 0) * volume/prior_volume, 3),
                   flow_kind="signed_volume_ratio_proxy")
    row.update(ret=100*(price/closes["20"][0]-1), prior=100*(closes["5"][0]/closes["25"][0]-1))
    return row


def cross_section(rows):
    valid = [r for r in rows.values() if "ret" in r]
    result = dict(sample=len(valid), breadth=None, label="評估樣本不足", sectors=[])
    if len(valid) < 10:
        return result
    center, prior = (median(r[k] for r in valid) for k in ("ret", "prior"))
    breadth = round(100*sum(r["ret"] > 0 for r in valid)/len(valid), 2)
    result.update(breadth=breadth, median20=round(center, 3),
                  label="評估樣本" + ("偏強" if breadth >= 60 else "偏弱" if breadth <= 40 else "分歧"))
    groups = defaultdict(list)
    for row in valid:
        if row["sector"]:
            groups[row["sector"]].append(row)
    for name, group in groups.items():
        if len(group) < 3:
            continue
        strength = round(median(r["ret"] for r in group)-center, 3)
        flows = [r["flow"] for r in group if r["flow"] is not None]
        participation = round(100*sum(v > 0 for v in flows)/len(flows), 2) if len(flows) >= 3 else None
        result["sectors"].append(dict(name=name, rs20=strength, sample=len(group),
                                      positive_flow_pct=participation, flow_sample=len(flows)))
        for row in group:
            row.update(sector_rs=strength, sector_positive_pct=participation)
    result["sectors"].sort(key=lambda s: (-s["rs20"], s["name"]))
    for r in valid:
        rs = r["ret"]-center
        r.update(rs20=round(rs, 4), acceleration=round(rs-(r["prior"]-prior), 4))
    return result
