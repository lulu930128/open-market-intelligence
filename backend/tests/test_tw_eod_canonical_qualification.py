from datetime import date, datetime, timezone
from hashlib import sha256
import json

import pytest
from sqlalchemy import event

from app.db.models import RawFetchResult, StockMaster
from app.market.daily_ohlcv_platform import qualify_taiwan_eod_universe
from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
from app.market_data.eod_coverage import compute_eod_coverage
from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
from test_tw_daily_candidate_repository import db, _source_and_raw, _daily_row, _materialized_daily_row, _query


@pytest.mark.parametrize("defect,reason", [
    ("close_only", "DAILY_REQUIRED_OHLC_MISSING"),
    ("early_receipt", "DAILY_RECEIPT_BEFORE_RELEASE"),
    ("wrong_source", "DAILY_SOURCE_NOT_QUALIFIED"),
    ("receipt_identity", "DAILY_LINEAGE_IDENTITY_MISMATCH"),
])
def test_close_present_is_insufficient_and_batch_matches_candidate_qualification(db, defect, reason):
    source, raw = _source_and_raw(db, source_name=TWSE_DAILY_TRADING_SOURCE_NAME, parser_type="twse_daily", priority=10)
    make_row = _materialized_daily_row if defect == "close_only" else _daily_row
    row = make_row(source=source, raw=raw, trade_date=date(2026, 8, 21))
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    if defect == "close_only":
        row.open_price = None
    elif defect == "early_receipt":
        raw.fetched_at = datetime(2026, 8, 21, 7, 14, tzinfo=timezone.utc)
    elif defect == "wrong_source":
        source.source_name = "unqualified_source"
    else:
        other, other_raw = _source_and_raw(db, source_name="other", parser_type="other", priority=99)
        row.raw_result_id = other_raw.id
    db.add(row)
    db.commit()
    coverage = compute_eod_coverage(db, market="TW", expected_trade_date=row.trade_date, taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    assert coverage.current_count == 0
    assert coverage.partial_symbols == {"2330"}
    assert reason in coverage.qualification_reasons["2330"]
    candidates = TaiwanOfficialDailyBarRepository(db).load_daily_bars(_query())
    assert not candidates.series


def test_provider_no_ohlc_absent_symbol_and_transport_failure_remain_separate(db):
    source, raw = _source_and_raw(db, source_name=TWSE_DAILY_TRADING_SOURCE_NAME, parser_type="twse_daily", priority=10)
    from app.market.daily_price_repository import _daily_report_url
    from app.market.providers.tw_official_daily import TWSE_DAILY_RESOURCE_ID, parser_version_for_resource
    report_day = date(2026, 8, 21)
    raw.url = _daily_report_url(TWSE_DAILY_RESOURCE_ID, report_day)
    raw.parser_version = parser_version_for_resource(TWSE_DAILY_RESOURCE_ID)
    raw.fetched_at = datetime(2026, 8, 21, 8, tzinfo=timezone.utc)
    raw.status_code = 200
    raw.raw_text = json.dumps([
        {"Date": "20260821", "Code": "1213", "OpeningPrice": "--", "HighestPrice": "--",
         "LowestPrice": "--", "ClosingPrice": "--", "TradeVolume": "3000"},
        {"Date": "20260821", "Code": "2330", "OpeningPrice": "100", "HighestPrice": "100",
         "LowestPrice": "100", "ClosingPrice": "100", "TradeVolume": "12000"},
    ])
    raw.content_hash = sha256(raw.raw_text.encode()).hexdigest()
    db.add_all([StockMaster(stock_id=symbol, market="TWSE", instrument_type="stock") for symbol in ("1213", "1589")])
    db.add(RawFetchResult(source_id=source.id, fetched_at=datetime(2026, 8, 21, 9, tzinfo=timezone.utc),
                          url=raw.url, parser_version=raw.parser_version, status_code=503, error_message="provider unavailable"))
    db.commit()
    statements = []
    def observe(_conn, _cursor, sql, _params, _ctx, _many):
        statements.append(sql)
    event.listen(db.get_bind(), "before_cursor_execute", observe)
    try:
        coverage = compute_eod_coverage(db, market="TW", expected_trade_date=date(2026, 8, 21), taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", observe)
    assert coverage.missing_symbols == {"1213", "1589"}
    assert coverage.qualification_reasons["1213"] == ("PROVIDER_REQUIRED_OHLC_MISSING",)
    assert coverage.qualification_reasons["1589"] == ("SYMBOL_ABSENT_FROM_DATED_PROVIDER_PAYLOAD",)
    assert {row["transport_status"] for row in coverage.provider_diagnostics} == {"received", "failed"}
    assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements), {sql[:50] for sql in statements}
    # A malformed unidentifiable row cannot rule out one of the requested stocks.
    raw.raw_text = json.dumps([*json.loads(raw.raw_text), {"Code": "", "Date": "20260821"}])
    raw.content_hash = sha256(raw.raw_text.encode()).hexdigest()
    db.add_all(StockMaster(stock_id=str(4000 + i), market="TWSE", instrument_type="stock") for i in range(100))
    db.commit()
    small_universe_query_count = len(statements)
    statements.clear()
    event.listen(db.get_bind(), "before_cursor_execute", observe)
    try:
        partial = compute_eod_coverage(db, market="TW", expected_trade_date=report_day,
                                       taiwan_daily_qualifier=qualify_taiwan_eod_universe)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", observe)
    assert partial.qualification_reasons["1589"] == ("PROVIDER_REPORT_ROW_IDENTITY_INCOMPLETE",)
    assert len(statements) <= small_universe_query_count
    assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements), {sql[:50] for sql in statements}


def test_shared_coverage_fails_closed_without_market_qualification_port(db):
    db.add(StockMaster(stock_id="2330", market="TWSE", instrument_type="stock"))
    db.commit()
    with pytest.raises(ValueError, match="canonical Daily qualification port"):
        compute_eod_coverage(db, market="TW", expected_trade_date=date(2026, 8, 21))
