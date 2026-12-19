"""Explicit, resumable public daily history capture for the isolated Vegas study."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Event, local

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import settings
from app.market.taiwan_rules import expected_daily_price_date
from app.market.tw_universe import list_taiwan_stock_universe
from app.us_market.trading_calendar import expected_us_daily_price_date
from app.us_market.providers.yahoo import YAHOO_CHART_URL


def universe(market):
    if not settings.postgres_publication_id:
        raise RuntimeError("Published OMI catalog required")
    with create_engine(settings.database_url).connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL search_path=omi,public")
        if conn.exec_driver_sql("SELECT publication_id FROM omi_release.main_publication").scalar() != settings.postgres_publication_id:
            raise RuntimeError("Publication mismatch")
        if market == "TW":
            with Session(bind=conn) as db:
                return [s.stock_id + (".TW" if s.market == "TWSE" else ".TWO")
                        for s in list_taiwan_stock_universe(db, markets=("TWSE", "TPEX"))]
        return list(conn.exec_driver_sql("""
            SELECT symbol FROM us_stock_master
            WHERE is_active AND NOT is_test_issue AND asset_type='stock'
            AND symbol ~ '^[A-Z]{1,5}$'
            ORDER BY symbol IN ('AAPL','MSFT','NVDA','TSLA','AMD','AMZN','GOOGL','META','RTX','AVGO') DESC, symbol
        """).scalars())


def capture(market, directory, symbols):
    directory.mkdir(parents=True, exist_ok=True)
    stopped = Event()
    worker = local()

    def fetch(symbol):
        if not re.fullmatch(r"[A-Z0-9]+(?:\.TWO?)?", symbol):
            return "invalid"
        target = directory / (symbol + ".json.gz")
        if target.exists():
            return "cached"
        if stopped.is_set():
            return "deferred"
        if not hasattr(worker, "session"):
            worker.session = requests.Session()
        try:
            response = worker.session.get(YAHOO_CHART_URL.format(symbol=symbol),
                params={"range": "5y", "interval": "1d", "events": "div,splits"},
                headers={"User-Agent": "OpenMarketIntelligence/1.1 (+local research)"}, timeout=15)
            if response.status_code in (401, 403, 429):
                stopped.set()
            if not response.ok:
                return str(response.status_code)
            raw = response.content
            result = json.loads(raw)["chart"]["result"][0]
            if result["meta"]["symbol"] != symbol or not result.get("timestamp"):
                return "identity_or_empty"
            receipt = {"url": response.url, "market": market, "symbol": symbol,
                       "received": datetime.now(timezone.utc).isoformat(),
                       "sha256": hashlib.sha256(raw).hexdigest()}
            pending = target.with_suffix("." + str(os.getpid()) + ".part")
            with gzip.open(pending, "wb", compresslevel=3) as out:
                out.write(json.dumps(receipt).encode() + b"\n" + raw)
            pending.replace(target)
            return "imported"
        except (requests.RequestException, ValueError, TypeError, KeyError, IndexError) as exc:
            return type(exc).__name__

    from collections import Counter
    counts = Counter()
    with ThreadPoolExecutor(max_workers=3) as pool:
        for i, status in enumerate(pool.map(fetch, symbols), 1):
            counts[status] += 1
            if i % 250 == 0 or i == len(symbols):
                print(market, i, len(symbols), dict(counts), flush=True)
    if stopped.is_set():
        raise SystemExit("Provider paused")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=["TW", "US"])
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    basis = expected_daily_price_date() if args.market == "TW" else expected_us_daily_price_date()
    destination = ROOT / "data" / "vegas-research" / args.market / str(basis)
    capture(args.market, destination, universe(args.market)[:args.limit])
