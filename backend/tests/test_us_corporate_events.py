from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    Base,
    MarketDatasetCoverageCheckpoint,
    ProviderEvent,
    RawFetchResult,
    USCorporateAction,
    USCorporateEvent,
    USStockMaster,
)
from app.us_market.corporate_events import (
    fixed_session_events,
    get_us_stock_event_summary,
    list_us_corporate_events,
    next_earnings_refresh,
    parse_alphavantage_earnings_calendar_csv,
    refresh_us_corporate_events,
)
from app.us_market.errors import USMarketDataFetchError


CSV_HEADER = "symbol,name,reportDate,fiscalDateEnding,estimate,currency\n"


def check_calendar_revision_at_cutoff(db):
    first = datetime(2026, 7, 29, 12, tzinfo=timezone.utc)
    later = first + timedelta(hours=1)
    initial = CSV_HEADER + "CALX,Calendar,2026-08-01,2026-06-30,1.23,USD\n"
    revised = CSV_HEADER + "CALX,Calendar,2026-10-03,2026-06-30,1.26,USD\n"
    source = "https://fixture.invalid/query?apikey=private-fixture-key"
    with patch.object(settings, "alphavantage_api_key", "private-fixture-key"), patch(
        "app.us_market.corporate_events.fetch_alphavantage_earnings_calendar_csv",
        side_effect=[(initial, source), (revised, source), (initial, source), (CSV_HEADER, source)],
    ) as fetch:
        for at in (first, later, first + timedelta(minutes=30)):
            refresh_us_corporate_events(db=db, now=at)
        assert fetch.call_count == 3
        # An older response may commit late without regressing the current projection.
        current = db.query(USCorporateEvent).filter_by(symbol="CALX").one()
        assert current.event_date == date(2026, 10, 3) and "private-fixture-key" not in current.source_url
        interval = timedelta(hours=3)
        assert next_earnings_refresh(db, now=later, interval=interval) == later + interval
        restart = later + timedelta(hours=6)
        assert next_earnings_refresh(db, now=restart, interval=interval) == restart
        with pytest.raises(USMarketDataFetchError):
            refresh_us_corporate_events(db=db, now=later + timedelta(minutes=1))
        assert fetch.call_count == 4
        failed = db.query(ProviderEvent).filter_by(resource="corporate_events", status="error").one()
        assert not failed.raw_result_id and json.loads(failed.detail_json)["response_lines"] == 1
        assert db.query(USCorporateEvent).filter_by(symbol="CALX").one().event_date == date(2026, 10, 3)

        def fixed(at):
            return fixed_session_events(db, symbol="CALX", basis=first.date(), cutoff=at)

        assert not fixed(first - timedelta(microseconds=1))["items"]
        event, = fixed(first)["items"]
        assert event["event_date"] == date(2026, 8, 1) and event["estimated_eps"] == 1.23
        assert event["fetched_at"] == first and not fixed(later)["items"]
        visible = list_us_corporate_events(db=db, symbol="CALX", date_from=first.date(),
            date_to=date(2026, 8, 31), now=first, event_types={"earnings"})
        assert visible["results"] == [event]
        assert visible["sources"]["alphavantage_earnings"]["freshness"] == "current"
        receipt = db.get(RawFetchResult, event["raw_result_ids"][0])
        assert receipt.raw_text == initial and "private-fixture-key" not in receipt.url
        receipt.raw_text = revised
        db.flush()
        assert fixed(first)["status"] == "unknown" and not fixed(first)["absence_verified"]
        assert fetch.call_count == 4
        db.rollback()
    before = db.query(RawFetchResult).count()
    with patch.object(settings, "alphavantage_api_key", "private-fixture-key"), patch(
        "app.us_market.corporate_events.fetch_alphavantage_earnings_calendar_csv", return_value=(initial, source),
    ), patch("app.us_market.corporate_events._upsert_earnings_events", side_effect=RuntimeError("owner failed")):
        with pytest.raises(RuntimeError, match="owner failed"):
            refresh_us_corporate_events(db=db, now=later + timedelta(hours=1))
    assert db.query(RawFetchResult).count() == before
    assert db.query(USCorporateEvent).filter_by(symbol="CALX").one().event_date == date(2026, 10, 3)


def check_calendar_escaped_symbol_and_revocation(db):
    from app.us_market.corporate_action_history import VERSION, announced_actions
    first = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)
    event = {"kind": "forward_splits", "id": "changed", "symbol": "QOLD", "new_symbol": "QA",
             "process_date": "2026-11-24", "ex_date": "2026-11-25", "old_rate": 1, "new_rate": 3}
    for n, events in enumerate(([event], []), start=1):
        body = json.dumps({"version": VERSION, "from_date": "2026-11-01", "pages_complete": True,
                           "events": events, "raw_result_ids": [n]}).replace('"QA"', '"Q\\u0041"')
        db.add(MarketDatasetCoverageCheckpoint(
            dataset_id="us.corporate_actions.history", market="US", scope_kind="instrument_history",
            scope_key="US:QOLD", expected_trade_date=first.date(), universe_source="test", universe_hash=str(n),
            status="complete", checked_at=first + timedelta(minutes=n), detail_json=body))
    db.flush()
    for n in (1, 2):
        params = dict(start=date(2026, 11, 25), end=date(2026, 11, 26),
                      cutoff=(first + timedelta(minutes=n)).astimezone(timezone(timedelta(hours=8))))
        subset = announced_actions(db, symbol="QA", **params)
        assert subset == tuple(a for a in announced_actions(db, **params) if a.event.get("new_symbol") == "QA")
        assert len(subset) == 2 - n


class USCorporateEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_calendar_revision_at_cutoff(self):
        check_calendar_revision_at_cutoff(self.db)

    def test_escaped_symbol_and_revocation(self):
        check_calendar_escaped_symbol_and_revocation(self.db)

    def test_announced_split_uses_process_cutoff_and_replacement_receipt(self):
        from app.us_market.corporate_action_history import VERSION

        first = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)
        split = {"kind": "reverse_splits", "id": "sid", "symbol": "OLD", "new_symbol": "NEW",
                 "process_date": "2026-11-24", "ex_date": "2026-11-25", "old_rate": 6, "new_rate": 1}
        for n, events in enumerate(([split], [split], []), start=1):
            self.db.add(MarketDatasetCoverageCheckpoint(
                dataset_id="us.corporate_actions.history", market="US", scope_kind="instrument_history",
                scope_key="US:OLD", expected_trade_date=first.date(), universe_source="test", universe_hash=str(n),
                status="complete", checked_at=first + timedelta(minutes=n),
                detail_json=json.dumps({"version": VERSION, "from_date": "2026-11-01", "pages_complete": True,
                                        "events": events, "raw_result_ids": [n]})))
        self.db.commit()
        def listing(minute):
            return list_us_corporate_events(db=self.db, symbol="NEW", event_types={"split"},
                date_from=date(2026, 11, 25), date_to=date(2026, 11, 26), now=first + timedelta(minutes=minute))
        self.assertEqual(listing(0)["results"], [])
        result, = listing(2)["results"]
        self.assertEqual((result["symbol"], result["new_symbol"], result["split_ratio"]), ("OLD", "NEW", 1 / 6))
        self.assertEqual(result["first_seen_at"], first + timedelta(minutes=1))
        self.assertEqual(result["raw_result_ids"], [2])
        self.assertEqual(listing(3)["results"], [])
        for minute, expected in [(0, []), (2, [2]), (3, [])]:
            snapshot = fixed_session_events(self.db, symbol="NEW", basis=first.date(),
                                            cutoff=first + timedelta(minutes=minute))
            self.assertEqual([i for item in snapshot["items"] for i in item["raw_result_ids"]], expected)
            self.assertFalse(snapshot["absence_verified"])

    def test_parser_skips_malformed_rows_without_losing_valid_rows(self) -> None:
        records, malformed_count = parse_alphavantage_earnings_calendar_csv(
            CSV_HEADER
            + "AAPL,Apple Inc.,2026-08-01,2026-06-30,1.23,USD\n"
            + "MSFT,Microsoft,not-a-date,2026-06-30,2.00,USD\n"
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(malformed_count, 1)
        self.assertEqual(records[0].event_uid, "us:AAPL:earnings:2026-06-30")
        self.assertEqual(records[0].event_date, date(2026, 8, 1))
        self.assertEqual(records[0].estimated_eps, 1.23)

    def test_parser_rejects_an_unrecognized_csv_contract(self) -> None:
        with self.assertRaises(USMarketDataFetchError):
            parse_alphavantage_earnings_calendar_csv("ticker,date\nAAPL,2026-08-01\n")

    def test_refresh_updates_same_logical_event_when_report_date_is_revised(self) -> None:
        first_payload = (
            CSV_HEADER
            + "AAPL,Apple Inc.,2026-08-01,2026-06-30,1.23,USD\n"
        )
        revised_payload = (
            CSV_HEADER
            + "AAPL,Apple Inc.,2026-08-02,2026-06-30,1.25,USD\n"
        )

        with (
            patch.object(settings, "alphavantage_api_key", "test-key"),
            patch(
                "app.us_market.corporate_events."
                "fetch_alphavantage_earnings_calendar_csv",
                side_effect=[
                    (first_payload, "https://example.test/query?apikey=REDACTED"),
                    (revised_payload, "https://example.test/query?apikey=REDACTED"),
                ],
            ) as fetch_mock,
        ):
            first = refresh_us_corporate_events(
                db=self.db,
                now=datetime(2026, 7, 29, 12, tzinfo=timezone.utc),
            )
            second = refresh_us_corporate_events(
                db=self.db,
                now=datetime(2026, 7, 29, 15, tzinfo=timezone.utc),
            )

        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual(first["request_count"], 1)
        self.assertEqual(first["request_limit"], 1)
        self.assertEqual(first["inserted_count"], 1)
        self.assertEqual(second["updated_count"], 1)
        self.assertEqual(self.db.query(USCorporateEvent).count(), 1)
        event = self.db.query(USCorporateEvent).one()
        self.assertEqual(event.event_uid, "us:AAPL:earnings:2026-06-30")
        self.assertEqual(event.event_date, date(2026, 8, 2))
        self.assertEqual(event.estimated_eps, 1.25)
        self.assertEqual(
            self.db.query(ProviderEvent)
            .filter(ProviderEvent.resource == "corporate_events")
            .count(),
            2,
        )

    def test_failed_refresh_preserves_cache_and_records_provider_failure(self) -> None:
        cached = USCorporateEvent(
            event_uid="us:AAPL:earnings:2026-06-30",
            provider="alphavantage",
            symbol="AAPL",
            company_name="Apple Inc.",
            event_type="earnings",
            event_subtype="quarterly_earnings",
            title="Apple Inc. Earnings",
            event_status="scheduled",
            verification_status="third_party",
            event_date=date(2026, 8, 1),
            timezone_name="America/New_York",
            market_session="unknown",
            is_all_day=True,
            fiscal_period_end=date(2026, 6, 30),
            fetched_at=datetime(2026, 7, 29, 9, tzinfo=timezone.utc),
            first_seen_at=datetime(2026, 7, 29, 9, tzinfo=timezone.utc),
            last_seen_at=datetime(2026, 7, 29, 9, tzinfo=timezone.utc),
            is_active=True,
            created_at=datetime(2026, 7, 29, 9, tzinfo=timezone.utc),
            updated_at=datetime(2026, 7, 29, 9, tzinfo=timezone.utc),
        )
        self.db.add(cached)
        self.db.commit()

        with (
            patch.object(settings, "alphavantage_api_key", "test-key"),
            patch(
                "app.us_market.corporate_events."
                "fetch_alphavantage_earnings_calendar_csv",
                side_effect=USMarketDataFetchError("provider timeout"),
            ),
        ):
            with self.assertRaises(USMarketDataFetchError):
                refresh_us_corporate_events(
                    db=self.db,
                    now=datetime(2026, 7, 29, 12, tzinfo=timezone.utc),
                )

        self.assertEqual(self.db.query(USCorporateEvent).count(), 1)
        provider_event = (
            self.db.query(ProviderEvent)
            .filter(ProviderEvent.resource == "corporate_events")
            .one()
        )
        self.assertEqual(provider_event.status, "error")
        self.assertEqual(provider_event.error_message, "provider timeout")

    def test_list_combines_earnings_and_cached_actions_with_explicit_coverage(
        self,
    ) -> None:
        fetched_at = datetime(2026, 7, 29, 12, tzinfo=timezone.utc)
        self.db.add(
            USStockMaster(
                symbol="AAPL",
                security_name="Apple Inc.",
                exchange="NASDAQ",
                asset_type="stock",
                listing_source="test",
                is_test_issue=False,
                is_active=True,
            )
        )
        self.db.add(
            USCorporateEvent(
                event_uid="us:AAPL:earnings:2026-06-30",
                provider="alphavantage",
                symbol="AAPL",
                company_name="Apple Inc.",
                event_type="earnings",
                event_subtype="quarterly_earnings",
                title="Apple Inc. Earnings",
                event_status="scheduled",
                verification_status="third_party",
                event_date=date(2026, 8, 1),
                timezone_name="America/New_York",
                market_session="unknown",
                is_all_day=True,
                fiscal_period_end=date(2026, 6, 30),
                fetched_at=fetched_at,
                first_seen_at=fetched_at,
                last_seen_at=fetched_at,
                is_active=True,
                created_at=fetched_at,
                updated_at=fetched_at,
            )
        )
        self.db.add(
            USCorporateAction(
                provider="alphavantage",
                symbol="AAPL",
                action_type="dividend",
                event_date=date(2026, 8, 3),
                amount=0.25,
                fetched_at=fetched_at,
                created_at=fetched_at,
                updated_at=fetched_at,
            )
        )
        self.db.commit()

        listing = list_us_corporate_events(
            db=self.db,
            date_from=date(2026, 7, 29),
            date_to=date(2026, 8, 5),
            now=fetched_at,
        )

        self.assertEqual(listing["result_count"], 2)
        self.assertEqual(
            [item["event_type"] for item in listing["results"]],
            ["earnings", "dividend"],
        )
        self.assertEqual(
            listing["sources"]["alphavantage_actions"]["status"],
            "watchlist_only",
        )
        self.assertEqual(
            listing["sources"]["alphavantage_actions"]["coverage"],
            "cached_symbols_only",
        )
        self.assertIn("watchlist cache", listing["warning"])

    def test_summary_uses_new_york_market_date_for_seven_day_window(self) -> None:
        fetched_at = datetime(2026, 7, 29, 1, tzinfo=timezone.utc)
        self.db.add(
            USCorporateEvent(
                event_uid="us:MSFT:earnings:2026-06-30",
                provider="alphavantage",
                symbol="MSFT",
                company_name="Microsoft",
                event_type="earnings",
                event_subtype="quarterly_earnings",
                title="Microsoft Earnings",
                event_status="scheduled",
                verification_status="third_party",
                event_date=date(2026, 8, 4),
                timezone_name="America/New_York",
                market_session="unknown",
                is_all_day=True,
                fiscal_period_end=date(2026, 6, 30),
                fetched_at=fetched_at,
                first_seen_at=fetched_at,
                last_seen_at=fetched_at,
                is_active=True,
                created_at=fetched_at,
                updated_at=fetched_at,
            )
        )
        self.db.commit()

        summary = get_us_stock_event_summary(
            db=self.db,
            symbol="MSFT",
            reminder_days=7,
            now=fetched_at,
        )

        self.assertEqual(summary["as_of"], date(2026, 7, 28))
        self.assertEqual(summary["result_count"], 1)
        self.assertEqual(summary["results"][0]["days_until"], 7)

        from app.us_market.corporate_events import read_upcoming_event_evidence
        evidence = read_upcoming_event_evidence(self.db, symbol="MSFT", now=fetched_at, days=7, limit=1)
        self.assertEqual(evidence["events"], summary["results"])
        self.assertEqual(evidence["total_count"], 1)
        self.assertEqual(evidence["status"], "partial")
        self.assertFalse(evidence["empty_result_is_valid"])
        self.assertIn("alphavantage_actions", evidence["missing"])


if __name__ == "__main__":
    unittest.main()
