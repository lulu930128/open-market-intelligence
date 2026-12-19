"""Build an atomic, research-only snapshot from local Yahoo daily receipts."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
import gzip
import hashlib
import json
from pathlib import Path
import sys
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import settings
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.taiwan_rules import expected_daily_price_date
from app.market.trading_calendar import previous_taiwan_trading_day, has_taiwan_calendar_year
from app.market.tw_universe import list_taiwan_stock_universe
from app.market.providers.tw_official_daily import (
    parse_tpex_dated_daily_payload, parse_twse_rwd_official_daily_payload,
)
from app.research.vegas_history import HISTORY_ROOT, Study, StudyRow, calculate_history, valid_bar
from app.us_market.sources import YAHOO_EXCHANGE_CODES
from app.us_market.trading_calendar import previous_us_trading_day, expected_us_daily_price_date


def references(market, dates):
    if not settings.postgres_publication_id:
        raise RuntimeError("Published catalog required")
    with create_engine(settings.database_url).connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL search_path=omi,public")
        if conn.exec_driver_sql("SELECT publication_id FROM omi_release.main_publication").scalar() != settings.postgres_publication_id:
            raise RuntimeError("Publication mismatch")
        if market == "TW":
            with Session(bind=conn) as db:
                catalog = {s.stock_id: (s.stock_name, s.market)
                           for s in list_taiwan_stock_universe(db, markets=("TWSE", "TPEX"))}
            prices = conn.exec_driver_sql("""
                SELECT stock_id, venue, trade_date, close_price FROM market_daily_price
                WHERE canonical_market='TW' AND instrument_type='stock' AND official
                AND authority='exchange' AND release_status='released'
                AND finalization IN ('final','corrected') AND trade_date=ANY(%s)
            """, (dates[:5],))
        else:
            catalog = {s: (name, venue) for s, name, venue in conn.exec_driver_sql("""
                SELECT symbol, security_name, exchange FROM us_stock_master
                WHERE is_active AND NOT is_test_issue AND asset_type='stock' AND symbol ~ '^[A-Z]{1,5}$'
            """)}
            prices = conn.exec_driver_sql("""
                SELECT symbol, NULL, trade_date, close_price FROM us_daily_price
                WHERE provider='alpaca' AND trade_date=ANY(%s)
            """, (dates[:5],))
        reference = defaultdict(dict)
        for symbol, venue, day, close in prices:
            if close and symbol in catalog and (venue is None or venue == catalog[symbol][1]):
                reference[symbol][day] = close
    return catalog, reference


def read_receipt(path):
    with gzip.open(path, "rb") as stream:
        receipt = json.loads(stream.readline())
        raw = stream.read()
    if hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
        raise ValueError("receipt")
    return receipt, raw


def daily_reports(directory):
    reports = {}
    for path in directory.glob("*.json.gz"):
        venue, day_text = path.name.removesuffix(".json.gz").split("-", 1)
        day = date.fromisoformat(day_text)
        receipt, raw = read_receipt(path)
        parsed = (parse_tpex_dated_daily_payload(raw.decode(), expected_date=day)
                  if venue == "TPEX" else parse_twse_rwd_official_daily_payload(raw.decode()))
        if parsed.venue != venue or any(row.trade_date != day for row in parsed.records):
            raise ValueError("Official report mismatch")
        reports[venue, day] = ({row.symbol: row for row in parsed.records}, receipt["sha256"])
    return reports


def fill_report_gaps(rows, dates, venue, symbol, reports):
    # Require a stable provider/official price ratio on both original
    # neighbours. Never use a previously reconstructed bar as an anchor.
    provenance = {}
    if not reports:
        return provenance
    original = set(rows)
    for index, day in enumerate(dates[1:-1], 1):
        if day in original or (venue, day) not in reports:
            continue
        left, right = index - 1, index + 1
        while left > 0 and dates[left] not in original:
            left -= 1
        while right < len(dates) - 1 and dates[right] not in original:
            right += 1
        neighbours = (dates[right], dates[left])
        if right - left > 3 or any(d not in original or (venue, d) not in reports for d in neighbours):
            continue
        official = reports[venue, day][0].get(symbol)
        if not official or not official.trade_volume:
            continue
        sides = [reports[venue, d][0].get(symbol) for d in neighbours]
        if not all(sides):
            continue
        scale, other_scale = (rows[d][3] / float(row.close_price) for d, row in zip(neighbours, sides))
        if abs(scale - other_scale) > 0.000001 * scale:
            continue
        before, after = (rows[d][4] / rows[d][3] for d in neighbours)
        if abs(before - after) > 0.000001:
            continue
        close = float(official.close_price) * scale
        rows[day] = [float(official.open_price) * scale, float(official.high_price) * scale, float(official.low_price) * scale,
                     close, close * before, official.trade_volume]
        provenance[day.isoformat()] = {d.isoformat(): reports[venue, d][1] for d in (*neighbours, day)}
    return provenance


def load_rows(path, market, ticker, venue, dates, reports):
    receipt, raw = read_receipt(path)
    if receipt["market"] != market or receipt["symbol"] != ticker:
        raise ValueError("receipt")
    result = json.loads(raw)["chart"]["result"][0]
    meta = result["meta"]
    exchange = meta.get("exchangeName")
    if market == "TW":
        expected = {"TAI": "TWSE", "TWO": "TPEX"}.get(exchange)
        zone, currency = "Asia/Taipei", "TWD"
    else:
        expected = YAHOO_EXCHANGE_CODES.get(exchange)
        zone, currency = "America/New_York", "USD"
    if (not expected or expected != venue or meta.get("symbol") != ticker or meta.get("currency") != currency
            or meta.get("instrumentType") != "EQUITY" or meta.get("exchangeTimezoneName") != zone
            or meta.get("dataGranularity") != "1d"):
        raise ValueError("identity")
    tz = ZoneInfo(zone)
    inputs = result["indicators"]
    quote = inputs["quote"][0]
    columns = [quote[k] for k in ("open", "high", "low", "close")]
    columns.extend([inputs["adjclose"][0]["adjclose"], quote["volume"]])
    rows = {}
    previous = None
    for timestamp, *values in zip(result["timestamp"], *columns, strict=True):
        day = datetime.fromtimestamp(timestamp, tz).date()
        if day > dates[0]:
            continue
        if previous and day <= previous:
            raise ValueError("order")
        previous = day
        if valid_bar(values):
            rows[day] = values
    repairs = fill_report_gaps(rows, dates, venue, ticker.split(".")[0], reports)
    bars = []
    for day in dates:
        if day not in rows:
            break
        bars.append([day.isoformat(), *rows[day]])
    return receipt, bars[::-1], rows, repairs


def atomic_write(path, content):
    pending = path.with_suffix("." + uuid4().hex + ".part")
    pending.write_bytes(content)
    pending.replace(path)


def build(market, basis, publish):
    released = expected_daily_price_date() if market == "TW" else expected_us_daily_price_date()
    if basis > released:
        raise ValueError("Session is not yet published")
    prior = previous_taiwan_trading_day if market == "TW" else previous_us_trading_day
    dates = [basis]
    with exchange_calendar_read_scope():
        if prior(basis) != basis:
            raise ValueError("Not a trading session")
        for _ in range(935):
            dates.append(prior(dates[-1], include_value=False))
        if market == "TW" and not all(has_taiwan_calendar_year(day.year) for day in dates):
            raise ValueError("Missing TW calendar")
    directory = HISTORY_ROOT / market / str(basis)
    target = directory / "normalized"
    catalog, refs = references(market, dates)
    reports = daily_reports(directory.parent / "reports") if market == "TW" else {}
    counts = Counter()
    qualified = []
    total_rows = 0
    if publish:
        target.mkdir(exist_ok=True)
    for symbol, (name, venue) in catalog.items():
        ticker = symbol
        if market == "TW":
            ticker += ".TW" if venue == "TWSE" else ".TWO"
        path = directory / (ticker + ".json.gz")
        if not path.exists():
            counts["missing"] += 1
            continue
        try:
            receipt, bars, rows, repairs = load_rows(path, market, ticker, venue, dates, reports)
        except (KeyError, IndexError, ValueError, TypeError, OSError, EOFError) as error:
            counts[str(error) if str(error) in ("identity", "receipt", "order") else "invalid"] += 1
            continue
        total_rows += len(rows)
        if len(bars) < 170:
            counts["insufficient"] += 1
            continue
        if basis not in refs[symbol]:
            counts["no_reference"] += 1
            continue
        if any(day not in rows or abs(rows[day][3] - close) > 0.0051 for day, close in refs[symbol].items()):
            counts["close_mismatch"] += 1
            continue
        content = json.dumps(bars, separators=(",", ":"), allow_nan=False).encode()
        digest = hashlib.sha256(content).hexdigest()
        if publish:
            artifact = target / (digest + ".json.gz")
            try:
                matches = gzip.decompress(artifact.read_bytes()) == content
            except (FileNotFoundError, gzip.BadGzipFile, EOFError):
                matches = False
            if not matches:
                atomic_write(artifact, gzip.compress(content, compresslevel=2))
        qualified.append(StudyRow(symbol=symbol, name=name, sessions=len(bars), receipt=receipt["sha256"],
            repairs={day: value for day, value in repairs.items() if day >= bars[0][0]},
            history=digest, close=bars[-1][4], latest=calculate_history(bars)[-1]))
    study = Study(market=market, basis=basis, universe=len(catalog), checked=len(catalog)-counts["missing"],
                  rejected=dict(counts), qualified=qualified)
    print(market, basis, "valid rows", total_rows, "checked", study.checked, counts,
          "qualified", len(qualified), "long", sum(r.sessions >= 676 for r in qualified),
          "signals", Counter(r.latest.signal for r in qualified))
    if publish:
        latest = directory.parent / "latest.json"
        if not qualified:
            raise ValueError("Empty study")
        if latest.exists():
            old = Study.model_validate_json(latest.read_bytes())
            if old.basis > basis or (old.basis == basis and old.checked > study.checked):
                raise ValueError("Refusing to regress coverage")
        atomic_write(latest, study.model_dump_json().encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("TW", "US"))
    parser.add_argument("basis", type=date.fromisoformat)
    parser.add_argument("--publish", action="store_true", help="Adopt the local research snapshot")
    args = parser.parse_args()
    build(args.market, args.basis, args.publish)
