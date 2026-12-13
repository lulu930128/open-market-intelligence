from __future__ import annotations

import unittest
from unittest.mock import patch

from app.routers import us_market as routes
from app.us_market import (
    catalog_sync,
    catalog_store,
    errors,
    fundamentals_store,
    watchlist_operations,
    watchlist_workflows,
    watchlist_store,
)


class USMarketServiceBoundaryTests(unittest.TestCase):
    def test_consumers_bind_the_owning_stores(self) -> None:
        self.assertIs(catalog_sync.upsert_us_symbol_records, catalog_store.upsert_us_symbol_records)
        self.assertIs(routes.get_us_stock, catalog_store.get_us_stock)
        self.assertFalse(hasattr(routes, "upsert_us_daily_price_records"))
        self.assertFalse(hasattr(routes, "list_us_daily_prices"))
        self.assertIs(routes.get_us_company_profile, fundamentals_store.get_us_company_profile)
        self.assertIs(routes.list_us_corporate_actions, fundamentals_store.list_us_corporate_actions)
        self.assertIs(routes.get_us_watchlist_group, watchlist_store.get_us_watchlist_group)
        self.assertIs(watchlist_workflows.list_us_watchlist_symbols, watchlist_store.list_us_watchlist_symbols)

    def test_router_keeps_public_error_identities(self) -> None:
        self.assertIs(routes.USStockNotFoundError, errors.USStockNotFoundError)
        self.assertIs(
            routes.USMarketConfigurationError,
            errors.USMarketConfigurationError,
        )
        self.assertIs(
            routes.USWatchlistDuplicateItemError,
            errors.USWatchlistDuplicateItemError,
        )

    def test_workflow_dependencies_resolve_operations_at_call_time(self) -> None:
        with (
            patch.object(watchlist_operations, "expected_us_daily_price_date") as expected_date,
            patch.object(watchlist_operations, "_get_us_current_quote_overlays") as quote_overlay,
            patch.object(
                watchlist_operations,
                "_refresh_us_watchlist_daily_through_platform",
            ) as refresh_daily,
            patch.object(watchlist_operations, "refresh_us_sec_companyfacts") as refresh_sec,
        ):
            dependencies = watchlist_operations._us_watchlist_workflow_dependencies()

        self.assertIs(dependencies.expected_daily_price_date, expected_date)
        self.assertIs(dependencies.current_quote_overlay_loader, quote_overlay)
        self.assertIs(dependencies.refresh_daily_prices, refresh_daily)
        self.assertIs(dependencies.refresh_sec_facts, refresh_sec)


if __name__ == "__main__":
    unittest.main()
