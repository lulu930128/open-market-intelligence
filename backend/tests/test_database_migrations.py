from __future__ import annotations

from contextlib import contextmanager
import logging
from pathlib import Path
import shutil
import unittest
import uuid

from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app.db.migrations import (
    create_alembic_config,
    get_database_revision,
    get_head_revision,
    run_database_migrations,
)
from app.db.models import Base, StockMaster
from scripts.validation.workspace import run_output


def sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


@contextmanager
def migration_test_directory():
    root = run_output("test_database_migrations")
    root.mkdir(parents=True, exist_ok=True)
    directory = root / uuid.uuid4().hex
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


class DatabaseMigrationTests(unittest.TestCase):
    def test_upgrade_empty_sqlite_database_to_head(self) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "empty.db")

            job_logger = logging.getLogger("app.jobs.scheduler")
            prior = (job_logger.disabled, tuple(logging.getLogger().handlers))
            run_database_migrations(database_url)
            self.assertEqual((job_logger.disabled, tuple(logging.getLogger().handlers)), prior)

            engine = create_engine(database_url)
            try:
                table_names = set(inspect(engine).get_table_names())
                current_index_indexes = {
                    item["name"]
                    for item in inspect(engine).get_indexes(
                        "taiwan_current_index_snapshot"
                    )
                }
                current_breadth_indexes = {
                    item["name"]
                    for item in inspect(engine).get_indexes(
                        "taiwan_current_breadth_snapshot"
                    )
                }
                with engine.connect() as connection:
                    resource_instrument_count = connection.execute(
                        text("SELECT COUNT(*) FROM resource_market_instrument")
                    ).scalar_one()
                    currency_instrument_count = connection.execute(
                        text(
                            "SELECT COUNT(*) FROM resource_market_instrument "
                            "WHERE root_folder = 'currency'"
                        )
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertIn("alembic_version", table_names)
            # The research journal, its projections, retention and candidate store own
            # separate metadata. Require their tables as well as the main ORM.
            from app.research import candidate_store, journal_projection, retention_schema, trade_journal

            owners = (Base, candidate_store, journal_projection, retention_schema, trade_journal)
            self.assertEqual(
                table_names - {"alembic_version"},
                {name for owner in owners for name in owner.metadata.tables},
            )
            self.assertIn(
                "ix_tw_current_index_scope_provider_latest",
                current_index_indexes,
            )
            self.assertIn(
                "ix_tw_current_breadth_scope_provider_latest",
                current_breadth_indexes,
            )
            self.assertIn("stock_master", table_names)
            self.assertIn("us_stock_master", table_names)
            self.assertIn("us_daily_price", table_names)
            self.assertIn("us_sec_company_fact", table_names)
            self.assertIn("us_company_profile", table_names)
            self.assertIn("us_corporate_action", table_names)
            self.assertIn("us_corporate_event", table_names)
            self.assertIn("us_short_volume_daily", table_names)
            self.assertIn("macro_series_observation", table_names)
            self.assertIn("us_watchlist_group", table_names)
            self.assertIn("us_watchlist_item", table_names)
            self.assertIn("job_run", table_names)
            self.assertIn("broker_branch_trade_daily", table_names)
            self.assertIn("broker_branch_snapshot_quality", table_names)
            broker_branch_quality_columns = {
                column["name"]
                for column in inspect(engine).get_columns(
                    "broker_branch_snapshot_quality"
                )
            }
            self.assertTrue(
                {
                    "source_id",
                    "raw_result_id",
                    "stock_id",
                    "expected_trade_date",
                    "provider_trade_date",
                    "coverage_mode",
                    "observed_branch_count",
                    "absence_semantics",
                    "coverage_status",
                    "fetch_status",
                    "source_contract_version",
                    "warnings_json",
                }.issubset(broker_branch_quality_columns)
            )
            self.assertIn(
                "broker_branch_behavior_feature_snapshot",
                table_names,
            )
            behavior_feature_columns = {
                column["name"]
                for column in inspect(engine).get_columns(
                    "broker_branch_behavior_feature_snapshot"
                )
            }
            self.assertTrue(
                {
                    "branch_identity_key",
                    "as_of_trade_date",
                    "lookback_sessions",
                    "methodology_version",
                    "eligible_initial_count",
                    "reobserved_count",
                    "opposite_observed_count",
                    "same_direction_observed_count",
                    "censored_count",
                    "reverse_given_reappearance_rate",
                    "history_status",
                    "calibration_status",
                    "decision_usable",
                    "input_fingerprint",
                }.issubset(behavior_feature_columns)
            )
            self.assertIn("market_index_daily_stat", table_names)
            market_index_columns = {
                column["name"]
                for column in inspect(engine).get_columns("market_index_daily_stat")
            }
            self.assertTrue(
                {"source_id", "raw_result_id"}.issubset(market_index_columns)
            )
            self.assertIn("taiwan_market_minute_state", table_names)
            self.assertIn("market_chip_daily", table_names)
            market_chip_columns = {
                column["name"]
                for column in inspect(engine).get_columns("market_chip_daily")
            }
            self.assertTrue(
                {
                    "put_volume",
                    "call_volume",
                    "put_call_volume_ratio_pct",
                    "put_open_interest",
                    "call_open_interest",
                    "put_call_open_interest_ratio_pct",
                }.issubset(market_chip_columns)
            )
            financial_columns = {
                column["name"]
                for column in inspect(engine).get_columns("financial_metric_quarterly")
            }
            self.assertTrue({"report_date", "released_at", "filed_at"}.issubset(financial_columns))
            self.assertIn("market_intraday_bar", table_names)
            self.assertIn("taiwan_stock_quote_snapshot", table_names)
            quote_snapshot_columns = {
                column["name"]
                for column in inspect(engine).get_columns(
                    "taiwan_stock_quote_snapshot"
                )
            }
            self.assertTrue(
                {
                    "last_trade_volume_lots",
                    "source_id",
                    "raw_result_id",
                    "received_at",
                    "observation_state",
                    "market_session",
                    "trade_state",
                    "raw_contract_version",
                }.issubset(quote_snapshot_columns)
            )
            self.assertIn("taiwan_quote_contract_snapshot", table_names)
            self.assertIn("chart_drawing_snapshot", table_names)
            self.assertIn("taiwan_futures_quote_snapshot", table_names)
            self.assertIn("taiwan_futures_intraday_bar", table_names)
            self.assertIn("taiwan_futures_daily_bar", table_names)
            self.assertIn("provider_event", table_names)
            self.assertIn("source_health_snapshot", table_names)
            self.assertIn("market_dataset_coverage_checkpoint", table_names)
            self.assertIn("app_setting", table_names)
            self.assertIn("crypto_ticker_snapshot", table_names)
            self.assertIn("crypto_order_book_snapshot", table_names)
            self.assertIn("crypto_ohlcv_bar", table_names)
            self.assertIn("crypto_derivatives_metric", table_names)
            self.assertIn("crypto_market_cap_snapshot", table_names)
            self.assertIn("crypto_spread_snapshot", table_names)
            self.assertIn("crypto_liquidation_event", table_names)
            self.assertIn("crypto_liquidation_heatmap_cell", table_names)
            self.assertIn("crypto_cvd_history", table_names)
            self.assertIn("crypto_long_short_ratio_history", table_names)
            self.assertIn("dispatch_schedule", table_names)
            self.assertIn("resource_market_instrument", table_names)
            self.assertIn("resource_quote_snapshot", table_names)
            self.assertIn("resource_ohlcv_bar", table_names)
            self.assertIn("jp_stock_master", table_names)
            self.assertIn("jp_daily_price", table_names)
            self.assertIn("jp_company_fundamental", table_names)
            self.assertIn("jp_watchlist_group", table_names)
            self.assertIn("jp_watchlist_item", table_names)
            self.assertIn("kr_stock_master", table_names)
            self.assertIn("kr_daily_price", table_names)
            self.assertIn("kr_market_index", table_names)
            self.assertIn("kr_index_daily_price", table_names)
            self.assertIn("kr_company_fundamental", table_names)
            self.assertIn("kr_investor_trade_daily", table_names)
            self.assertIn("kr_watchlist_group", table_names)
            self.assertIn("kr_watchlist_item", table_names)
            self.assertIn("watchlist_radar_snapshot_run", table_names)
            self.assertIn("watchlist_radar_snapshot_item", table_names)
            self.assertIn("watchlist_radar_outcome", table_names)
            self.assertIn("radar_rule_config", table_names)
            self.assertIn("radar_feature_snapshot", table_names)
            self.assertIn("radar_rule_evaluation", table_names)
            self.assertIn("radar_signal_event", table_names)
            self.assertIn("radar_universe_observation", table_names)
            self.assertIn("radar_evaluation_event_link", table_names)
            self.assertIn("radar_watchlist_projection", table_names)
            self.assertIn("radar_outcome_path", table_names)
            self.assertIn("radar_outcome_event_link", table_names)
            self.assertIn("radar_backtest_run", table_names)
            self.assertIn("portfolio_holding", table_names)
            portfolio_columns = {
                column["name"]: column
                for column in inspect(engine).get_columns("portfolio_holding")
            }
            self.assertIn("source", portfolio_columns)
            self.assertIn("source_updated_at", portfolio_columns)
            self.assertTrue(portfolio_columns["cost_amount"]["nullable"])
            self.assertIn("taiwan_etf_profile", table_names)
            self.assertIn("taiwan_etf_nav_daily", table_names)
            self.assertIn("taiwan_etf_pcf_snapshot", table_names)
            self.assertIn("taiwan_etf_pcf_component", table_names)
            self.assertIn("taiwan_etf_inav_snapshot", table_names)
            jp_master_columns = {
                column["name"]
                for column in inspect(engine).get_columns("jp_stock_master")
            }
            self.assertIn("market_segment", jp_master_columns)
            self.assertIn("sector_33_name", jp_master_columns)
            self.assertIn("sector_17_name", jp_master_columns)
            self.assertIn("size_name", jp_master_columns)
            self.assertGreaterEqual(resource_instrument_count, 6)
            self.assertEqual(currency_instrument_count, 9)
            self.assertEqual(get_database_revision(database_url), get_head_revision())

    def test_upgrade_legacy_create_all_database_preserves_rows(self) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "legacy.db")
            engine = create_engine(database_url)

            try:
                # Match the unversioned baseline. 0033/0063, 0096 and 0110 own the
                # later portfolio and revision tables, which never existed in this fixture.
                later = {"portfolio_holding", "portfolio_receipt", "market_daily_price_revision"}
                Base.metadata.create_all(
                    bind=engine,
                    tables=[table for table in Base.metadata.tables.values() if table.name not in later],
                )
                with Session(engine) as db:
                    db.add(
                        StockMaster(
                            stock_id="2330",
                            stock_name="台積電",
                            market="TWSE",
                            instrument_type="stock",
                        )
                    )
                    db.commit()

                run_database_migrations(database_url)

                with engine.connect() as connection:
                    stock_name = connection.execute(
                        text("SELECT stock_name FROM stock_master WHERE stock_id = :stock_id"),
                        {"stock_id": "2330"},
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertEqual(stock_name, "台積電")
            self.assertEqual(get_database_revision(database_url), get_head_revision())

    def test_market_index_lineage_upgrade_and_rollback_preserve_legacy_rows(
        self,
    ) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "market_index_lineage.db")
            config = create_alembic_config(database_url)
            command.upgrade(config, "20260825_0067")
            command.downgrade(config, "20260822_0066")
            engine = create_engine(database_url)
            try:
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO market_index_daily_stat "
                            "(id,index_id,market,trade_date,close_value,price_change,"
                            "source,created_at,updated_at) "
                            "VALUES (1,'TAIEX','TWSE','2026-08-24',44762.32,"
                            "-461.97,'legacy','2026-08-25 00:00:00',"
                            "'2026-08-25 00:00:00')"
                        )
                    )
                command.upgrade(config, "20260825_0067")
                columns = {
                    column["name"]
                    for column in inspect(engine).get_columns(
                        "market_index_daily_stat"
                    )
                }
                with engine.connect() as connection:
                    upgraded = connection.execute(
                        text(
                            "SELECT index_id, source_id, raw_result_id "
                            "FROM market_index_daily_stat WHERE id = 1"
                        )
                    ).one()
                self.assertTrue({"source_id", "raw_result_id"}.issubset(columns))
                self.assertEqual(upgraded.index_id, "TAIEX")
                self.assertIsNone(upgraded.source_id)
                self.assertIsNone(upgraded.raw_result_id)

                command.downgrade(config, "20260822_0066")
                rolled_back_columns = {
                    column["name"]
                    for column in inspect(engine).get_columns(
                        "market_index_daily_stat"
                    )
                }
                with engine.connect() as connection:
                    preserved_index_id = connection.execute(
                        text(
                            "SELECT index_id FROM market_index_daily_stat WHERE id = 1"
                        )
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertNotIn("source_id", rolled_back_columns)
            self.assertNotIn("raw_result_id", rolled_back_columns)
            self.assertEqual(preserved_index_id, "TAIEX")

    def test_public_quote_lineage_upgrade_and_rollback_preserve_legacy_rows(
        self,
    ) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "public_quote_lineage.db")
            config = create_alembic_config(database_url)
            command.upgrade(config, "20260825_0068")
            command.downgrade(config, "20260825_0067")
            engine = create_engine(database_url)
            try:
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO taiwan_stock_quote_snapshot "
                            "(id,provider,market,stock_id,session_phase,trade_date,"
                            "quote_time,last_price,source,fetched_at,created_at,updated_at) "
                            "VALUES (1,'twse_mis','TWSE','2330','regular_live',"
                            "'2026-08-25','2026-08-25 13:30:00',2400.0,"
                            "'twse_mis_quote_depth','2026-08-25 05:30:01',"
                            "'2026-08-25 05:30:01','2026-08-25 05:30:01')"
                        )
                    )
                command.upgrade(config, "20260825_0068")
                columns = {
                    column["name"]
                    for column in inspect(engine).get_columns(
                        "taiwan_stock_quote_snapshot"
                    )
                }
                with engine.connect() as connection:
                    upgraded = connection.execute(
                        text(
                            "SELECT stock_id, source_id, raw_result_id, "
                            "observation_state FROM taiwan_stock_quote_snapshot "
                            "WHERE id = 1"
                        )
                    ).one()
                self.assertTrue(
                    {
                        "source_id",
                        "raw_result_id",
                        "received_at",
                        "observation_state",
                        "market_session",
                        "trade_state",
                        "raw_contract_version",
                    }.issubset(columns)
                )
                self.assertEqual(upgraded.stock_id, "2330")
                self.assertIsNone(upgraded.source_id)
                self.assertIsNone(upgraded.raw_result_id)
                self.assertIsNone(upgraded.observation_state)

                command.downgrade(config, "20260825_0067")
                rolled_back_columns = {
                    column["name"]
                    for column in inspect(engine).get_columns(
                        "taiwan_stock_quote_snapshot"
                    )
                }
                with engine.connect() as connection:
                    preserved_stock_id = connection.execute(
                        text(
                            "SELECT stock_id FROM taiwan_stock_quote_snapshot "
                            "WHERE id = 1"
                        )
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertNotIn("source_id", rolled_back_columns)
            self.assertNotIn("raw_result_id", rolled_back_columns)
            self.assertEqual(preserved_stock_id, "2330")

    def test_financial_date_migration_clears_known_fetch_date_pollution(self) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "financial_dates.db")
            config = create_alembic_config(database_url)
            command.upgrade(config, "20260719_0037")
            command.downgrade(config, "20260718_0036")

            engine = create_engine(database_url)
            try:
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO source_registry "
                            "(id, source_name, source_type, category, enabled, priority, auth_type, reliability_level, created_at, updated_at) "
                            "VALUES (1, 'financial-test', 'official', 'financial', 1, 100, 'none', 'official', "
                            "'2026-07-19 00:00:00', '2026-07-19 00:00:00')"
                        )
                    )
                    connection.execute(
                        text(
                            "INSERT INTO raw_fetch_result "
                            "(id, source_id, fetched_at, method, parser_version) VALUES "
                            "(1, 1, '2026-07-19 00:00:00', 'GET', 'mops-financial-metrics-history-v1'), "
                            "(2, 1, '2026-05-15 00:00:00', 'GET', 'financial-metrics-v2')"
                        )
                    )
                    connection.execute(
                        text(
                            "INSERT INTO financial_metric_quarterly "
                            "(id, source_id, raw_result_id, report_date, fiscal_year, quarter, period, stock_id, created_at, updated_at) VALUES "
                            "(1, 1, 1, '2026-07-19', 2026, 1, '2026Q1', '2330', '2026-07-19 00:00:00', '2026-07-19 00:00:00'), "
                            "(2, 1, 2, '2026-05-15', 2026, 1, '2026Q1', '2303', '2026-05-15 00:00:00', '2026-05-15 00:00:00')"
                        )
                    )
            finally:
                engine.dispose()

            command.upgrade(config, "head")
            engine = create_engine(database_url)
            try:
                with engine.connect() as connection:
                    rows = connection.execute(
                        text(
                            "SELECT stock_id, report_date, released_at, filed_at "
                            "FROM financial_metric_quarterly ORDER BY stock_id"
                        )
                    ).mappings().all()
            finally:
                engine.dispose()

            self.assertEqual(rows[0]["stock_id"], "2303")
            self.assertEqual(str(rows[0]["report_date"]), "2026-05-15")
            self.assertEqual(str(rows[0]["released_at"]), "2026-05-15")
            self.assertIsNone(rows[0]["filed_at"])
            self.assertEqual(rows[1]["stock_id"], "2330")
            self.assertIsNone(rows[1]["report_date"])
            self.assertIsNone(rows[1]["released_at"])
            self.assertIsNone(rows[1]["filed_at"])


    def test_repair_partial_jp_master_table_at_0016(self) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "partial_jp.db")
            command.upgrade(create_alembic_config(database_url), "20260620_0016")
            engine = create_engine(database_url)

            try:
                with engine.begin() as connection:
                    # Preserve the core schema while reproducing an incomplete JP table.
                    connection.execute(text("DROP TABLE jp_stock_master"))
                    connection.execute(
                        text(
                            """
                            CREATE TABLE jp_stock_master (
                                id INTEGER NOT NULL,
                                symbol VARCHAR(32) NOT NULL,
                                local_code VARCHAR(20),
                                security_name VARCHAR(240),
                                exchange VARCHAR(80),
                                asset_type VARCHAR(40) NOT NULL,
                                listing_source VARCHAR(40) NOT NULL,
                                currency VARCHAR(10) NOT NULL,
                                exchange_timezone_name VARCHAR(80),
                                is_active BOOLEAN NOT NULL,
                                first_seen_at DATETIME NOT NULL,
                                last_seen_at DATETIME NOT NULL,
                                created_at DATETIME NOT NULL,
                                updated_at DATETIME NOT NULL,
                                PRIMARY KEY (id),
                                CONSTRAINT uq_jp_stock_master_symbol UNIQUE (symbol)
                            )
                            """
                        )
                    )

                run_database_migrations(database_url)

                jp_master_columns = {
                    column["name"]
                    for column in inspect(engine).get_columns("jp_stock_master")
                }
            finally:
                engine.dispose()

            self.assertIn("market_segment", jp_master_columns)
            self.assertIn("sector_33_code", jp_master_columns)
            self.assertIn("sector_33_name", jp_master_columns)
            self.assertIn("sector_17_code", jp_master_columns)
            self.assertIn("sector_17_name", jp_master_columns)
            self.assertIn("size_code", jp_master_columns)
            self.assertIn("size_name", jp_master_columns)
            self.assertEqual(get_database_revision(database_url), get_head_revision())

    def test_repair_partial_jp_company_fundamental_table_at_0019(self) -> None:
        with migration_test_directory() as directory:
            database_url = sqlite_url(directory / "partial_jp_fundamental.db")
            command.upgrade(create_alembic_config(database_url), "20260620_0019")
            engine = create_engine(database_url)

            try:
                with engine.begin() as connection:
                    # Preserve the core schema while reproducing an incomplete JP table.
                    connection.execute(text("DROP TABLE jp_company_fundamental"))
                    connection.execute(
                        text(
                            """
                            CREATE TABLE jp_company_fundamental (
                                id INTEGER NOT NULL,
                                provider VARCHAR(40) NOT NULL,
                                symbol VARCHAR(32) NOT NULL,
                                company_name VARCHAR(240),
                                exchange VARCHAR(80),
                                sector VARCHAR(120),
                                industry VARCHAR(160),
                                currency VARCHAR(10),
                                market_cap BIGINT,
                                enterprise_value BIGINT,
                                trailing_pe FLOAT,
                                forward_pe FLOAT,
                                price_to_book FLOAT,
                                dividend_yield FLOAT,
                                beta FLOAT,
                                eps_ttm FLOAT,
                                forward_eps FLOAT,
                                revenue_ttm BIGINT,
                                gross_margin FLOAT,
                                operating_margin FLOAT,
                                profit_margin FLOAT,
                                return_on_equity FLOAT,
                                return_on_assets FLOAT,
                                revenue_growth FLOAT,
                                earnings_growth FLOAT,
                                total_cash BIGINT,
                                total_debt BIGINT,
                                debt_to_equity FLOAT,
                                current_ratio FLOAT,
                                quick_ratio FLOAT,
                                shares_outstanding BIGINT,
                                book_value FLOAT,
                                earnings_date DATE,
                                ex_dividend_date DATE,
                                source_url TEXT,
                                raw_payload_hash VARCHAR(128),
                                fetched_at DATETIME NOT NULL,
                                created_at DATETIME NOT NULL,
                                updated_at DATETIME NOT NULL,
                                PRIMARY KEY (id),
                                CONSTRAINT uq_jp_company_fundamental_provider_symbol UNIQUE (provider, symbol)
                            )
                            """
                        )
                    )
                    connection.execute(
                        text(
                            """
                            INSERT INTO jp_company_fundamental (
                                id, provider, symbol, company_name, currency, market_cap,
                                fetched_at, created_at, updated_at
                            )
                            VALUES (
                                1, 'yahoo_quote_summary', '7203.T', 'Toyota Motor Corporation',
                                'JPY', 41000000000000, '2026-06-20 00:00:00',
                                '2026-06-20 00:00:00', '2026-06-20 00:00:00'
                            )
                            """
                        )
                    )

                run_database_migrations(database_url)

                jp_fundamental_columns = {
                    column["name"]
                    for column in inspect(engine).get_columns("jp_company_fundamental")
                }
                with engine.connect() as connection:
                    row_count = connection.execute(
                        text("SELECT COUNT(*) FROM jp_company_fundamental")
                    ).scalar_one()
                    market_cap = connection.execute(
                        text("SELECT market_cap FROM jp_company_fundamental WHERE symbol = '7203.T'")
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertIn("disclosed_date", jp_fundamental_columns)
            self.assertIn("fiscal_period", jp_fundamental_columns)
            self.assertIn("net_sales", jp_fundamental_columns)
            self.assertIn("operating_profit", jp_fundamental_columns)
            self.assertIn("total_assets", jp_fundamental_columns)
            self.assertIn("operating_cash_flow", jp_fundamental_columns)
            self.assertEqual(row_count, 1)
            self.assertEqual(market_cap, 41000000000000)
            self.assertEqual(get_database_revision(database_url), get_head_revision())


if __name__ == "__main__":
    unittest.main()
