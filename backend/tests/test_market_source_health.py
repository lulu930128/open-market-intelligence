from __future__ import annotations

from datetime import date, datetime, timezone
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    FinancialMetricQuarterly,
    InstitutionalTradeDaily,
    JobRun,
    MarketChipDaily,
    MarketDailyPrice,
    MarketIntradayBar,
    RawFetchResult,
    ShareholdingDistributionWeekly,
    SourceHealthSnapshot,
    SourceRegistry,
    StockMaster,
    TaiwanMarketMinuteState,
    TaiwanQuoteContractSnapshot,
    TaiwanStockQuoteSnapshot,
)
from app.market.source_health import (
    build_taiwan_source_health, TaiwanSourceHealthEntry, _stock_intraday_universe_entry,
)
from app.observability import provider_health
from app.observability.provider_health import record_provider_event
from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME


class TaiwanSourceHealthTests(unittest.TestCase):
    def test_minute_health_samples_current_session_snapshot_at_the_probe_clock(self):
        from app.market import source_health
        from app.market.tw_bar_service import TaiwanBarService
        audit = datetime(2026, 12, 2, 13, 12, tzinfo=ZoneInfo("Asia/Taipei"))
        probe = audit.replace(minute=20)
        self.db.add(StockMaster(stock_id="2330", stock_name="TSMC", market="TWSE", instrument_type="stock"))
        self.db.commit()
        for clock, expected in ((lambda: probe, probe), (None, audit)):
            with patch.object(TaiwanBarService, "read_current_session_bars", autospec=True,
                              side_effect=TaiwanBarService.read_current_session_bars) as reader:
                health = source_health._stock_intraday_entry(
                    self.db, stock_id="2330", calendar_status=source_health.build_taiwan_calendar_status(now=audit),
                    current_time=audit, required=True, observation_clock=clock,
                )
            self.assertEqual(reader.call_args.kwargs["requested_at"], expected)
            self.assertEqual(health.health_dimensions["sampled_at"], expected.isoformat())
            coverage = health.health_dimensions["series_coverage"]
            self.assertEqual(coverage["coverage_semantics"], "tw.bar.current_session_coverage.v2")
            self.assertEqual(coverage["gap_count"], coverage["expected_point_count_approx"])
            self.assertEqual(health.health_dimensions["missing_symbols"], ["2330"])

    def test_universe_reuses_single_symbol_health_without_requery_or_empty_promotion(self):
        now = datetime(2026, 9, 10, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        single = TaiwanSourceHealthEntry(
            resource="market_intraday_bar_1m", label="1m", frequency="realtime",
            target="3042", status="partial", ok=False, row_count=15,
            provider="nstock", source="nstock_minute_stock_data",
            latest_observed_at=now, latest_updated_at=now,
            health_dimensions={"series_coverage": {"status": "partial_prefix"}},
        )
        db = Mock()
        with patch("app.market.source_health.resolve_taiwan_intraday_target_universe", return_value={"symbols": ["3042"]}), patch(
            "app.market.source_health._stock_intraday_entry", return_value=single,
        ) as reader:
            result = _stock_intraday_universe_entry(
                db, calendar_status={"phase": "regular", "date": "2026-09-10"},
                current_time=now, required=True,
            )
        reader.assert_called_once()
        db.query.assert_not_called()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.row_count, 15)
        self.assertEqual(result.latest_updated_at, now)
        self.assertEqual(result.provider, "nstock")

    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine)

    def test_health_job_rolls_back_unpublished_snapshot_on_owned_scheduler_pause(self):
        from app.jobs import scheduler

        pause = Event()
        native_sync = provider_health.sync_source_health_snapshots

        def build(db, **kwargs):
            return build_taiwan_source_health(db, dataset="stock_master", **kwargs)

        def sync_then_pause(*args, **kwargs):
            result = native_sync(*args, **kwargs)
            pause.set()
            return result

        with patch.object(scheduler, "SessionLocal", return_value=self.db), \
                patch.object(scheduler, "build_taiwan_source_health", side_effect=build):
            with patch.object(scheduler, "sync_source_health_snapshots", side_effect=sync_then_pause):
                scheduler.sync_taiwan_source_health(should_pause=pause.is_set)
            self.assertEqual(self.db.query(SourceHealthSnapshot).count(), 0)
            self.db.rollback()
            pause.clear()
            scheduler.sync_taiwan_source_health(should_pause=pause.is_set)
        self.assertEqual(self.db.query(SourceHealthSnapshot).one().resource, "stock_master")

    def test_pause_interrupts_a_running_sqlite_read_and_releases_the_progress_handler(self):
        self._assert_paused_sqlite_read_does_not_publish(swallow_and_rearm=False)

    def test_health_job_does_not_publish_after_breadth_swallows_interrupt_and_owner_rearms(self):
        self._assert_paused_sqlite_read_does_not_publish(swallow_and_rearm=True)

    def _assert_paused_sqlite_read_does_not_publish(self, *, swallow_and_rearm):
        from app.jobs import scheduler
        from app.market import source_health

        pause = Event()
        processed = 0
        total = 200_000
        recursive = (
            "WITH RECURSIVE rows(i) AS (VALUES(1) UNION ALL "
            "SELECT i+1 FROM rows WHERE i < :total) "
        )

        def mark_progress(value):
            nonlocal processed
            processed += 1
            if value == 1000:
                pause.set()
            return value

        def read(db, **kwargs):
            try:
                db.execute(text(recursive + "SELECT sum(mark_progress(i)) FROM rows"), {"total": total}).scalar_one()
            except OperationalError as exc:
                self.assertEqual(exc.orig.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                if swallow_and_rearm:
                    pause.clear()
                raise
            self.fail("the paused SQLite statement should have been interrupted")

        def build(db, *, checkpoint):
            if not swallow_and_rearm:
                return read(db)
            with patch.object(source_health, "get_market_index_summary", side_effect=read):
                entries = source_health._market_breadth_entries(
                    db, index_id=None, calendar_status={},
                    current_time=datetime.now(timezone.utc), required=True,
                )
            self.assertEqual(entries[0].status, "error")
            self.assertIn("interrupted", entries[0].reason)
            self.assertFalse(pause.is_set())
            return {"entries": entries, "generated_at": datetime.now(timezone.utc).isoformat()}

        raw = self.db.connection().connection.driver_connection
        raw.create_function("mark_progress", 1, mark_progress)
        with patch.object(scheduler, "SessionLocal", return_value=self.db), \
                patch.object(scheduler, "build_taiwan_source_health", side_effect=build), \
                patch.object(scheduler, "sync_source_health_snapshots") as publish, \
                self.assertLogs(scheduler.logger, level="INFO") as logs:
            scheduler.sync_taiwan_source_health(should_pause=pause.is_set)
        self.assertTrue(any("yielded to the owned restart" in message for message in logs.output))
        self.assertTrue(1000 <= processed < total)
        publish.assert_not_called()
        self.assertIs(self.db.connection().connection.driver_connection, raw)
        # The same pooled connection remains usable while the pause is still set.
        self.assertEqual(self.db.execute(text(recursive + "SELECT sum(i) FROM rows"), {"total": total}).scalar_one(),
                         total * (total + 1) // 2)

    def test_health_job_cooperates_between_intraday_symbols_without_resizing_the_universe(self):
        from app.jobs import scheduler
        from app.market import source_health

        pause = Event()
        symbols_read = []
        single_symbol_builder = source_health._stock_intraday_entry

        def intraday(db, *, stock_id, **kwargs):
            if stock_id is None:
                return single_symbol_builder(db, stock_id=stock_id, **kwargs)
            symbols_read.append(stock_id)
            pause.set()
            return TaiwanSourceHealthEntry(
                resource="market_intraday_bar_1m", label="1m", frequency="realtime",
                target=stock_id, status="partial", ok=False, row_count=15,
            )

        def build(db, **kwargs):
            return build_taiwan_source_health(db, dataset="market_intraday_bar_1m", **kwargs)

        owner = Mock()
        owner.restart_pause_requested = pause.is_set
        with patch.object(scheduler.settings, "enable_taiwan_source_health_scheduler", True):
            self.assertTrue(scheduler._add_taiwan_source_health_sync_job(owner))
        registered = owner.add_job.call_args
        self.assertEqual(registered.kwargs["id"], "taiwan_source_health_snapshot_sync")
        with patch.object(scheduler, "SessionLocal", return_value=self.db), \
                patch.object(scheduler, "build_taiwan_source_health", side_effect=build), \
                patch.object(source_health, "resolve_taiwan_intraday_target_universe",
                             return_value={"symbols": ["2303", "2330"]}), \
                patch.object(source_health, "_stock_intraday_entry", side_effect=intraday):
            registered.args[0](**registered.kwargs["kwargs"])
        self.assertEqual(symbols_read, ["2303"])
        self.assertEqual(self.db.query(SourceHealthSnapshot).count(), 0)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_source_health_marks_released_daily_data_as_stale_or_empty(self) -> None:
        updated_at = datetime(2026, 6, 12, 8, 0, tzinfo=timezone.utc)
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="台積電",
                market="TWSE",
                instrument_type="stock",
                updated_at=updated_at,
            )
        )
        self.db.add(
            SourceRegistry(
                id=1,
                source_name=TWSE_DAILY_TRADING_SOURCE_NAME,
                source_type="test",
                category="market_daily_price",
            )
        )
        self.db.add(
            RawFetchResult(
                id=1,
                source_id=1,
                method="GET",
                fetched_at=updated_at,
                status_code=200,
                parser_version="twse_stock_day_v1",
                content_hash="released-20260612",
            )
        )
        self.db.add(
            MarketDailyPrice(
                source_id=1,
                raw_result_id=1,
                canonical_market="TW",
                venue="TWSE",
                instrument_type="stock",
                trade_volume=100_000,
                official=True,
                authority="exchange",
                finalization="final",
                release_status="released",
                open_price=2300,
                high_price=2320,
                low_price=2290,
                trade_date=date(2026, 6, 12),
                stock_id="2330",
                stock_name="台積電",
                close_price=2310,
                updated_at=updated_at,
            )
        )
        self.db.add(
            InstitutionalTradeDaily(
                source_id=1,
                raw_result_id=2,
                trade_date=date(2026, 6, 11),
                stock_id="2330",
                stock_name="台積電",
                total_institutional_net=1000,
                updated_at=updated_at,
            )
        )
        self.db.add(
            FinancialMetricQuarterly(
                source_id=1,
                raw_result_id=3,
                stock_id="2330",
                stock_name="台積電",
                fiscal_year=2026,
                quarter=1,
                period="2026Q1",
                report_date=date(2026, 5, 15),
                eps=10.0,
                updated_at=updated_at,
            )
        )
        self.db.add(
            MarketChipDaily(
                index_id="TAIEX",
                market="TWSE",
                trade_date=date(2026, 6, 12),
                source_grade="complete",
                updated_at=updated_at,
            )
        )
        now = datetime(2026, 6, 15, 16, 0, tzinfo=timezone.utc)
        with patch.object(provider_health, "_now", return_value=now):
            event = record_provider_event(
                self.db,
                market="tw",
                provider="twse",
                resource="market_daily_price",
                target="2330",
                status="error",
                event_time=now,
                error_message="TWSE daily source unavailable",
            )
            self.db.commit()

            health = build_taiwan_source_health(
                self.db,
                stock_id="2330",
                now=datetime(2026, 6, 15, 18, 31, tzinfo=ZoneInfo("Asia/Taipei")),
                sync_snapshots=True,
            )
        entries = {entry["resource"]: entry for entry in health["entries"]}

        self.assertEqual(health["filters"]["stock_id"], "2330")
        self.assertEqual(entries["market_daily_price"]["status"], "stale")
        self.assertEqual(entries["market_daily_price"]["latest_event_id"], event.id)
        self.assertEqual(entries["market_daily_price"]["latest_event_status"], "error")
        self.assertEqual(
            entries["market_daily_price"]["latest_event_scope"],
            "historical_provider_event",
        )
        self.assertEqual(
            entries["market_daily_price"]["historical_latest_event_status"],
            "error",
        )
        self.assertEqual(entries["market_daily_price"]["recent_error_count"], 1)
        self.assertEqual(entries["market_daily_price"]["expected_data_date"], "2026-06-15")
        self.assertEqual(entries["institutional_trade_daily"]["status"], "stale")
        self.assertEqual(entries["institutional_trade_daily"]["expected_data_date"], "2026-06-12")
        self.assertEqual(entries["margin_trading_daily"]["status"], "empty")
        self.assertEqual(entries["margin_trading_daily"]["expected_data_date"], "2026-06-12")
        self.assertEqual(entries["financial_metric_quarterly"]["status"], "current")
        self.assertEqual(entries["financial_metric_quarterly"]["latest_data_key"], "2026Q1")
        self.assertEqual(entries["financial_metric_quarterly"]["expected_data_key"], "2026Q1")
        self.assertEqual(entries["market_chip_daily"]["status"], "stale")
        self.assertEqual(entries["market_chip_daily"]["expected_data_date"], "2026-06-15")
        self.assertGreaterEqual(health["summary"]["stale_count"], 3)
        self.assertGreaterEqual(health["summary"]["empty_count"], 1)

        snapshot = (
            self.db.query(SourceHealthSnapshot)
            .filter(SourceHealthSnapshot.market == "tw")
            .filter(SourceHealthSnapshot.resource == "market_daily_price")
            .filter(SourceHealthSnapshot.target == "2330")
            .one()
        )
        self.assertEqual(snapshot.latest_event_id, event.id)
        self.assertEqual(snapshot.status, "stale")

    def test_daily_metric_source_health_exposes_persisted_repair_state(self) -> None:
        self.db.add(
            InstitutionalTradeDaily(
                source_id=1,
                raw_result_id=1,
                trade_date=date(2026, 6, 12),
                stock_id="2330",
            )
        )
        self.db.add(
            JobRun(
                job_type="scheduler.market_daily_refresh",
                status="error",
                target="2026-06-15",
                request_json=json.dumps(
                    {
                        "repair": {
                            "repair_key": "institutional_trade_daily:2026-06-15",
                            "detected_at": "2026-06-15T12:00:00+00:00",
                            "attempt": 1,
                            "max_attempts": 4,
                            "next_retry_at": "2026-06-15T12:15:00+00:00",
                        }
                    }
                ),
                error_message="expected date missing",
            )
        )
        self.db.commit()
        calendar_status = {
            "phase": "post_close",
            "release_windows": {
                "institutional_trade_daily": {
                    "expected_trade_date": "2026-06-15",
                    "is_released": True,
                    "status": "released",
                }
            },
        }

        with patch(
            "app.market.source_health.build_taiwan_calendar_status",
            return_value=calendar_status,
        ):
            health = build_taiwan_source_health(
                self.db,
                dataset="institutional_trade_daily",
                now=datetime(2026, 6, 15, 21, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            )

        repair_state = health["entries"][0]["health_dimensions"]["repair"]
        self.assertEqual(repair_state["status"], "retry_wait")
        self.assertEqual(repair_state["attempt"], 1)
        self.assertEqual(repair_state["job_status"], "error")
        self.assertEqual(repair_state["last_error"], "expected date missing")
        status_dimensions = health["entries"][0]["status_dimensions"]
        self.assertEqual(status_dimensions["service_status"], "available")
        self.assertEqual(status_dimensions["data_quality"], "stale")
        self.assertEqual(status_dimensions["decision_readiness"], "limited")
        self.assertEqual(
            health["summary"]["status_dimensions"]["data_quality"],
            "stale",
        )

    def test_weekly_shareholding_uses_latest_conservative_friday(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="TSMC",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.add(
            ShareholdingDistributionWeekly(
                source_id=1,
                raw_result_id=1,
                data_date=date(2026, 7, 10),
                stock_id="2330",
                stock_name="TSMC",
                holding_level="1",
                holding_level_order=1,
            )
        )
        self.db.commit()

        health = build_taiwan_source_health(
            self.db,
            stock_id="2330",
            dataset="shareholding_distribution_weekly",
            now=datetime(2026, 7, 18, 12, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )

        entry = health["entries"][0]
        self.assertEqual(entry["expected_data_date"], "2026-07-17")
        self.assertEqual(entry["latest_data_date"], "2026-07-10")
        self.assertEqual(entry["status"], "stale")

    def test_weekly_shareholding_stays_current_before_assumed_release(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="TSMC",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.add(
            ShareholdingDistributionWeekly(
                source_id=1,
                raw_result_id=1,
                data_date=date(2026, 7, 17),
                stock_id="2330",
                stock_name="TSMC",
                holding_level="1",
                holding_level_order=1,
            )
        )
        self.db.commit()

        health = build_taiwan_source_health(
            self.db,
            stock_id="2330",
            dataset="shareholding_distribution_weekly",
            now=datetime(2026, 7, 25, 11, 59, tzinfo=ZoneInfo("Asia/Taipei")),
        )

        entry = health["entries"][0]
        self.assertEqual(entry["expected_data_date"], "2026-07-17")
        self.assertEqual(entry["status"], "pending")
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["release_status"], "pending")
        self.assertFalse(entry["release_is_released"])
        self.assertEqual(entry["next_release_at"], "2026-07-25T12:00:00+08:00")

    def test_source_health_marks_equity_only_resources_not_applicable_for_etf(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="0050",
                stock_name="元大台灣50",
                market="上市",
                instrument_type="etf",
            )
        )
        self.db.commit()

        health = build_taiwan_source_health(
            self.db,
            stock_id="0050",
            now=datetime(2026, 6, 15, 18, 31, tzinfo=ZoneInfo("Asia/Taipei")),
        )
        entries = {entry["resource"]: entry for entry in health["entries"]}

        for resource in (
            "shareholding_distribution_weekly",
            "monthly_revenue",
            "financial_metric_quarterly",
        ):
            self.assertEqual(entries[resource]["status"], "not_applicable")
            self.assertEqual(entries[resource]["data_quality"], "not_applicable")
            self.assertFalse(entries[resource]["required"])
            self.assertTrue(entries[resource]["ok"])

        self.assertEqual(health["summary"]["not_applicable_count"], 3)

    def test_default_source_health_read_does_not_persist_snapshots(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="TSMC",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.commit()

        build_taiwan_source_health(
            self.db,
            stock_id="2330",
            dataset="market_daily_price",
            now=datetime(2026, 7, 22, 14, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )

        self.assertEqual(self.db.query(SourceHealthSnapshot).count(), 0)

    def test_realtime_source_health_restores_exchange_timezone_after_sqlite_round_trip(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="TSMC",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.add(
            TaiwanStockQuoteSnapshot(
                provider="kgi_superpy",
                market="TWSE",
                stock_id="2330",
                stock_name="TSMC",
                session_phase="regular_live",
                trade_date=date(2026, 7, 22),
                quote_time=datetime(2026, 7, 22, 9, 9, 50, tzinfo=ZoneInfo("Asia/Taipei")),
                source="kgi_quote_stream",
                fetched_at=datetime(2026, 7, 22, 1, 9, 55, tzinfo=timezone.utc),
            )
        )
        self.db.add(
            MarketIntradayBar(
                provider="yahoo_finance_chart",
                stock_id="2330",
                market="TWSE",
                interval="1m",
                bar_time=datetime(2026, 7, 22, 9, 9, tzinfo=ZoneInfo("Asia/Taipei")),
                close_price=1200.0,
                source="yahoo_finance_chart",
            )
        )
        self.db.commit()

        record_provider_event(
            self.db,
            market="tw",
            provider="twse_mis",
            resource="quote_depth",
            target="2330",
            status="timeout",
            event_time=datetime(
                2026,
                7,
                22,
                9,
                9,
                50,
                tzinfo=ZoneInfo("Asia/Taipei"),
            ),
            error_message="fixture timeout",
        )

        with patch(
            "app.market.source_health.get_market_index_summary",
            return_value={"as_of": "2026-07-22T09:10:00+08:00", "indices": []},
        ):
            health = build_taiwan_source_health(
                self.db,
                stock_id="2330",
                now=datetime(2026, 7, 22, 9, 10, tzinfo=ZoneInfo("Asia/Taipei")),
            )
        entries = {entry["resource"]: entry for entry in health["entries"]}

        self.assertEqual(entries["taiwan_stock_quote_snapshot"]["status"], "current")
        self.assertEqual(entries["taiwan_stock_quote_snapshot"]["age_seconds"], 10)
        self.assertEqual(
            entries["taiwan_stock_quote_snapshot"]["latest_observed_at"],
            "2026-07-22T09:09:50+08:00",
        )
        # A raw close-only row is not a canonical OHLC bar.
        self.assertEqual(entries["market_intraday_bar_1m"]["status"], "empty")
        self.assertIsNone(entries["market_intraday_bar_1m"]["age_seconds"])
        quote_dimensions = entries["taiwan_stock_quote_snapshot"][
            "health_dimensions"
        ]
        self.assertEqual(quote_dimensions["request_live"]["status"], "current")
        # A legacy inventory row with no canonical actual trade keeps the
        # existing session-aware baseline; it is not an empty quote contract.
        self.assertNotIn("lineage", quote_dimensions["request_live"])
        self.assertEqual(quote_dimensions["observation_inventory"]["age_seconds"], 10)
        self.assertEqual(
            entries["taiwan_stock_quote_snapshot"]["provider"],
            "kgi_superpy",
        )
        self.assertEqual(
            quote_dimensions["request_live"]["provider"],
            "kgi_superpy",
        )
        self.assertEqual(
            quote_dimensions["public_quote_provider_availability"]["status"],
            "unavailable",
        )
        self.assertFalse(
            quote_dimensions["public_quote_provider_availability"][
                "inferred_from_quote_row"
            ]
        )

    def test_global_quote_health_uses_bounded_scheduler_contract_not_random_row(
        self,
    ) -> None:
        observed_at = datetime(
            2026,
            7,
            22,
            8,
            30,
            10,
            tzinfo=ZoneInfo("Asia/Taipei"),
        )
        self.db.add_all(
            [
                StockMaster(
                    stock_id="2330",
                    stock_name="TSMC",
                    market="TWSE",
                    instrument_type="stock",
                ),
                StockMaster(
                    stock_id="2317",
                    stock_name="Hon Hai",
                    market="TWSE",
                    instrument_type="stock",
                ),
                TaiwanStockQuoteSnapshot(
                    provider="twse_mis",
                    market="TWSE",
                    stock_id="2330",
                    stock_name="TSMC",
                    session_phase="preopen_auction",
                    trade_date=date(2026, 7, 22),
                    quote_time=observed_at,
                    source="twse_mis_quote_depth",
                    fetched_at=observed_at,
                ),
                TaiwanQuoteContractSnapshot(
                    provider="twse_mis",
                    market="TWSE",
                    stock_id="2330",
                    trade_date=date(2026, 7, 22),
                    capture_slot="08:30",
                    scheduled_at=observed_at.replace(second=0),
                    captured_at=observed_at,
                    quote_time=observed_at,
                    session_phase="preopen_auction",
                    capture_status="captured",
                    refresh_outcome="updated",
                    freshness_status="live",
                    source="twse_mis_quote_depth",
                    payload_json=json.dumps({
                        "quote_time": observed_at.isoformat(),
                        "data_core_components": {
                            capability: {"freshness": {"is_current": True},
                                         "resolved_health": {"facts_usable": True}}
                            for capability in ("quote.snapshot", "quote.order_book", "quote.auction")
                        },
                    }),
                ),
            ]
        )
        self.db.commit()

        with (
            patch.object(
                provider_health,
                "_now",
                return_value=observed_at,
            ),
            patch(
                "app.market.source_health.get_market_index_summary",
                return_value={"as_of": observed_at.isoformat(), "indices": []},
            ),
            patch(
                "app.market.quote_contract_health.settings."
                "scheduler_taiwan_quote_contract_symbols",
                "2330,2317",
            ),
            patch(
                "app.market.quote_contract_health.settings."
                "scheduler_taiwan_quote_contract_max_symbols",
                2,
            ),
        ):
            health = build_taiwan_source_health(
                self.db,
                now=observed_at,
            )

        quote = next(
            entry
            for entry in health["entries"]
            if entry["resource"] == "taiwan_stock_quote_snapshot"
        )
        dimensions = quote["health_dimensions"]
        scheduler = dimensions["scheduler_contract"]
        self.assertEqual(dimensions["operation_profile"], "acceptance_canary")
        self.assertEqual(dimensions["scope"], "configured_canary")
        self.assertEqual(dimensions["target_count"], 2)
        self.assertFalse(dimensions["full_market"])

        self.assertNotEqual(quote["target"], "all")
        self.assertIsNone(quote["provider"])
        self.assertEqual(dimensions["request_live"]["status"], "not_requested")
        self.assertEqual(scheduler["target_scope"], "bounded_universe")
        self.assertEqual(scheduler["requested_symbol_count"], 2)
        self.assertEqual(scheduler["requested_count"], 2)
        self.assertEqual(scheduler["captured_count"], 1)
        self.assertEqual(scheduler["coverage_ratio"], 0.5)
        self.assertEqual(scheduler["status"], "partial")
        self.assertEqual(scheduler["missing_symbols"], ["2317"])
        self.assertEqual(
            dimensions["public_quote_provider_availability"]["status"],
            "unknown",
        )

    def test_global_intraday_health_uses_selected_target_coverage(self) -> None:
        observed_at = datetime(
            2026,
            7,
            22,
            9,
            9,
            tzinfo=ZoneInfo("Asia/Taipei"),
        )
        self.db.add(
            MarketIntradayBar(
                provider="yahoo_finance_chart",
                stock_id="2330",
                market="TWSE",
                interval="1m",
                bar_time=observed_at,
                close_price=1200.0,
                source="yahoo_finance_chart",
            )
        )
        self.db.commit()

        with (
            patch(
                "app.market.source_health.get_market_index_summary",
                return_value={"as_of": observed_at.isoformat(), "indices": []},
            ),
            patch(
                "app.market.source_health."
                "resolve_taiwan_intraday_target_universe",
                return_value={
                    "version": "tw.intraday.universe.v1",
                    "operation_profile": "production_intraday",
                    "symbols": ["2330", "3711"],
                    "eligible_count": 2,
                    "selected_count": 2,
                    "skipped_count": 0,
                    "scope_semantics": "bounded_tier_a_universe_not_all_market",
                },
            ),
        ):
            health = build_taiwan_source_health(
                self.db,
                now=datetime(
                    2026,
                    7,
                    22,
                    9,
                    10,
                    tzinfo=ZoneInfo("Asia/Taipei"),
                ),
            )

        intraday = next(
            entry
            for entry in health["entries"]
            if entry["resource"] == "market_intraday_bar_1m"
        )
        dimensions = intraday["health_dimensions"]
        self.assertEqual(dimensions["operation_profile"], "production_intraday")
        self.assertEqual(dimensions["scope"], "bounded_tier_a")
        self.assertEqual(dimensions["selected_count"], 2)
        self.assertFalse(dimensions["full_market"])
        self.assertEqual(intraday["target"], "bounded_tier_a_universe")
        self.assertEqual(intraday["status"], "partial")
        self.assertFalse(intraday["ok"])
        self.assertEqual(dimensions["requested_symbol_count"], 2)
        self.assertEqual(dimensions["current_count"], 0)
        self.assertEqual(dimensions["coverage_ratio"], 0.0)

    def test_realtime_source_health_uses_presentation_session_before_open(self) -> None:
        self.db.add(
            StockMaster(
                stock_id="2330",
                stock_name="TSMC",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.add(
            TaiwanStockQuoteSnapshot(
                provider="twse_mis",
                market="TWSE",
                stock_id="2330",
                stock_name="TSMC",
                session_phase="post_close",
                trade_date=date(2026, 8, 6),
                quote_time=datetime(
                    2026,
                    8,
                    6,
                    13,
                    30,
                    tzinfo=ZoneInfo("Asia/Taipei"),
                ),
                source="twse_mis_stock_info",
                fetched_at=datetime(2026, 8, 6, 5, 31, tzinfo=timezone.utc),
            )
        )
        self.db.add(
            MarketIntradayBar(
                provider="yahoo_finance_chart",
                stock_id="2330",
                market="TWSE",
                interval="1m",
                bar_time=datetime(
                    2026,
                    8,
                    6,
                    13,
                    30,
                    tzinfo=ZoneInfo("Asia/Taipei"),
                ),
                close_price=1200.0,
                source="yahoo_finance_chart",
            )
        )
        self.db.commit()

        with patch(
            "app.market.source_health.get_market_index_summary",
            return_value={"as_of": "2026-08-06T13:30:00+08:00", "indices": []},
        ):
            before_rollover = build_taiwan_source_health(
                self.db,
                stock_id="2330",
                now=datetime(2026, 8, 7, 7, 59, tzinfo=ZoneInfo("Asia/Taipei")),
            )
            after_rollover = build_taiwan_source_health(
                self.db,
                stock_id="2330",
                now=datetime(2026, 8, 7, 8, 5, tzinfo=ZoneInfo("Asia/Taipei")),
            )

        before_entries = {
            entry["resource"]: entry for entry in before_rollover["entries"]
        }
        after_entries = {
            entry["resource"]: entry for entry in after_rollover["entries"]
        }
        self.assertEqual(
            before_entries["taiwan_stock_quote_snapshot"]["expected_data_date"],
            "2026-08-06",
        )
        self.assertEqual(
            before_entries["taiwan_stock_quote_snapshot"]["status"],
            "available",
        )
        self.assertEqual(
            after_entries["taiwan_stock_quote_snapshot"]["expected_data_date"],
            "2026-08-07",
        )
        self.assertEqual(
            after_entries["taiwan_stock_quote_snapshot"]["status"],
            "pending",
        )
        self.assertEqual(
            after_entries["market_intraday_bar_1m"]["status"],
            "pending",
        )
        for entries in (before_entries, after_entries):
            dimensions = entries["taiwan_stock_quote_snapshot"]["health_dimensions"]
            self.assertNotIn("lineage", dimensions["request_live"])
            self.assertEqual(dimensions["observation_inventory"]["status"], dimensions["request_live"]["status"])

    def test_post_close_quote_row_is_not_healthy_without_session_close_confirmation(
        self,
    ) -> None:
        self.db.add(
            StockMaster(
                stock_id="3711",
                stock_name="ASE Technology Holding",
                market="TWSE",
                instrument_type="stock",
            )
        )
        self.db.add(
            TaiwanStockQuoteSnapshot(
                provider="twse_mis",
                market="TWSE",
                stock_id="3711",
                session_phase="regular_live",
                trade_date=date(2026, 8, 27),
                quote_time=datetime(
                    2026,
                    8,
                    27,
                    11,
                    49,
                    55,
                    tzinfo=ZoneInfo("Asia/Taipei"),
                ),
                last_price=601.0,
                source="twse_mis_stock_info",
                fetched_at=datetime(2026, 8, 27, 3, 50, tzinfo=timezone.utc),
            )
        )
        self.db.commit()

        with patch(
            "app.market.source_health.get_market_index_summary",
            return_value={"as_of": "2026-08-27T13:30:00+08:00", "indices": []},
        ):
            health = build_taiwan_source_health(
                self.db,
                stock_id="3711",
                dataset="taiwan_stock_quote_snapshot",
                now=datetime(2026, 8, 27, 14, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            )

        entry = health["entries"][0]
        self.assertEqual(entry["status"], "partial")
        self.assertFalse(entry["ok"])
        self.assertEqual(
            entry["health_dimensions"]["session_close"]["status"],
            "unavailable",
        )
        self.assertFalse(
            entry["health_dimensions"]["session_close"]["available"]
        )
        self.assertNotIn("lineage", entry["health_dimensions"]["request_live"])
        self.assertGreater(entry["health_dimensions"]["observation_inventory"]["row_count"], 0)

    def test_minute_state_health_is_partial_when_latest_minute_misses_tpex(self) -> None:
        minute_at = datetime(2026, 7, 22, 13, 30, tzinfo=ZoneInfo("Asia/Taipei"))
        self.db.add(
            TaiwanMarketMinuteState(
                market="TWSE",
                index_id="TAIEX",
                trade_date=date(2026, 7, 22),
                minute_at=minute_at,
                session_status="final",
                breadth_status="ready",
                breadth_scope="full_market",
                source="twse_rwd_mi_index",
                source_category="official",
                official_flag=True,
                derived_flag=False,
                quality_status="ready",
                advance_count=530,
                decline_count=464,
                unchanged_count=68,
                total_count=1062,
                cumulative_trade_value=1_025_958_396_323,
            )
        )
        self.db.commit()

        health = build_taiwan_source_health(
            self.db,
            dataset="taiwan_market_minute_state",
            now=datetime(2026, 7, 22, 20, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )

        entry = health["entries"][0]
        self.assertEqual(entry["status"], "partial")
        self.assertFalse(entry["ok"])
        self.assertIn("TPEX", entry["reason"])


if __name__ == "__main__":
    unittest.main()
