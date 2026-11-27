"""Canonical validation must not lazy-load receipts or their raw payloads."""
from datetime import date

import hashlib
import json

import pytest
from sqlalchemy import event

from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
from test_tw_daily_candidate_repository import db, _source_and_raw, _daily_row, _query


def test_candidate_lineage_is_loaded_in_one_bounded_query(db):
    source, raw = _source_and_raw(db, source_name=TWSE_DAILY_TRADING_SOURCE_NAME, parser_type="twse_daily", priority=10)
    raw.parser_version = "twse_stock_day_all.v2"
    raw.status_code = 200
    row = _daily_row(source=source, raw=raw, trade_date=date(2026, 8, 21))
    row.official, row.authority, row.release_status, row.finalization = True, "exchange", "released", "final"
    db.add(row)
    db.commit()
    db.expunge_all()
    statements = []
    def observe(_conn, _cursor, sql, _params, _ctx, _many):
        statements.append(sql)
    event.listen(db.get_bind(), "before_cursor_execute", observe)
    try:
        repository = TaiwanOfficialDailyBarRepository(db)
        result = repository.load_daily_bars(_query())
        assert result.series
        assert len(statements) == 1
        db.expunge_all()
        statements.clear()
        assert repository.latest_candidate_start_date(
            instrument=_query().instrument, end_date=date(2026, 8, 21), max_rows=80,
        ) == date(2026, 8, 21)
        assert len(statements) == 1
        assert "raw_text" not in statements[0]
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", observe)


@pytest.mark.parametrize("fault", [None, "early", "hash", "volume", "symbol", "url", "wrong_source"])
def test_legacy_official_monthly_receipt_requires_qualified_original_values(db, fault):
    from datetime import datetime, timezone
    from app.market.backfill import _TWSE_MONTH_FIELDS, _build_twse_stock_day_url
    source, raw = _source_and_raw(db, source_name=TWSE_DAILY_TRADING_SOURCE_NAME,
                                  parser_type="twse_daily", priority=1)
    day = date(2026, 8, 21)
    raw.parser_version, raw.status_code = "twse_stock_day_v1", 200
    raw.url = _build_twse_stock_day_url("3711" if fault == "url" else "2330", day.replace(day=1))
    raw.raw_text = json.dumps({"stat":"OK", "title":"115年08月 " + ("3711" if fault == "symbol" else "2330") + " 個股日成交資訊",
        "fields":_TWSE_MONTH_FIELDS, "data":[["115/08/21", "1,000,000","105000000","100","110","95","105","+1","543"]]})
    raw.content_hash = "bad" if fault == "hash" else hashlib.sha256(raw.raw_text.encode()).hexdigest()
    if fault == "early":
        raw.fetched_at = datetime(2026,8,21,6,tzinfo=timezone.utc)
    row = _daily_row(source=source,raw=raw,trade_date=day,trade_volume=999 if fault == "volume" else 1000000)
    row.trade_value, row.price_change, row.transaction_count = 105000000, 1, 543
    if fault == "wrong_source":
        other, _ = _source_and_raw(db,source_name="unrelated",parser_type="fixture",priority=10)
        raw.source_id = other.id
    db.add(row)
    db.commit()
    result = TaiwanOfficialDailyBarRepository(db).load_daily_bars(_query())
    if fault:
        assert not result.series and result.rejections
    else:
        bar = result.series[0].bars[0]
        assert bar.finalization.value == "final" and int(bar.volume.value) == 1000000
        assert bar.lineage.raw_receipt_id == f"raw_fetch_result:{raw.id}"
        assert row.official is None
