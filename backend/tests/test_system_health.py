from __future__ import annotations

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.config import PROJECT_ROOT, settings
from app.routers.system import health_check, liveness_check, readiness_check


class SystemHealthTests(unittest.TestCase):
    def test_completed_us_session_keeps_health_within_launcher_read_limit(self):
        from fastapi.encoders import jsonable_encoder
        from fastapi.responses import JSONResponse
        from app.us_market import intraday_materializer as owner

        symbols = {f"S{i}": {"status": "complete", "coverage": {"detail": "x" * 2800}}
                   for i in range(375)}
        run = dict(lane_id="equity_eod", status="partial", succeeded_count=374, failed_count=1,
                   postconditions_by_symbol=symbols)
        symbols["S374"] = {"status": "unknown"}
        with unittest.mock.patch.object(owner, "_LAST_RUNS", {("equity_eod", "intraday.bars"): run}):
            health = health_check()
            self.assertLess(len(JSONResponse(jsonable_encoder(health)).body), 1024 * 1024)
            runtime = health["runtime"]
            self.assertIn("database_binding", runtime)
            materializer = runtime["us_intraday_materializer"]
            for summary in (materializer["last_intraday_run"],
                            materializer["runs_by_lane"]["equity_eod"]["intraday.bars"]):
                self.assertEqual(summary["postconditions_count"], 375)
                self.assertTrue(summary["postconditions_truncated"])
                self.assertEqual(len(summary["postconditions_by_symbol"]), 20)
                self.assertEqual(summary["failed_count"], 1)
                self.assertEqual(summary["status"], "partial")
            full = owner.us_intraday_materializer_runtime_summary()["last_intraday_run"]
            self.assertEqual(full["postconditions_by_symbol"], symbols)
            self.assertEqual(len(symbols), 375)

            symbols["S0"] = {"status": "partial", "detail": "長" * 40000}
            bounded = health_check()["runtime"]["us_intraday_materializer"]["last_intraday_run"]
            self.assertTrue(bounded["postconditions_truncated"])
            self.assertNotIn("S0", bounded["postconditions_by_symbol"])

    def test_probe_timings_split_checkout_from_query_without_leaking_failures(self):
        from fastapi import Response
        from time import perf_counter

        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(started=True))),
            state=SimpleNamespace(request_started_at=perf_counter()),
        )
        db = MagicMock()
        response = Response()
        liveness_check(request, response)
        self.assertTrue(response.headers["Server-Timing"].startswith("dispatch;dur="))
        self.assertEqual(readiness_check(request, db, response)["status"], "ready")
        self.assertIn("checkout;dur=", response.headers["Server-Timing"])
        self.assertIn("select1;dur=", response.headers["Server-Timing"])
        db.connection.side_effect = RuntimeError("private checkout detail")
        failed = readiness_check(request, db)
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("private", str(failed.headers))
        self.assertNotIn("select1", failed.headers["Server-Timing"])
        db.execute.assert_called_once()

    def test_health_check_includes_runtime_metadata(self) -> None:
        payload = health_check()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["app_name"], settings.app_name)

        runtime = payload["runtime"]
        self.assertEqual(runtime["project_root"], str(PROJECT_ROOT))
        self.assertEqual(runtime["backend_dir"], str(PROJECT_ROOT / "backend"))
        self.assertEqual(runtime["python_executable"], sys.executable)
        self.assertTrue(runtime["python_version"])
        self.assertEqual(
            runtime["canonical_market_data_mode"],
            settings.canonical_market_data_mode,
        )
        expected_us_canary_count = len(
            {
                item.strip().upper()
                for item in settings.us_canonical_shadow_symbols.split(",")
                if item.strip()
            }
        )
        expected_us_mode = (
            settings.us_canonical_market_data_mode
            or settings.canonical_market_data_mode
        )
        self.assertEqual(runtime["us_canonical_market_data_mode"], expected_us_mode)
        self.assertEqual(runtime["canonical_market_data_rollout_stage"], expected_us_mode)
        self.assertEqual(
            runtime["us_canonical_shadow_enabled"],
            expected_us_mode != "off"
            and expected_us_canary_count > 0,
        )
        self.assertEqual(
            runtime["us_canonical_shadow_symbol_count"],
            expected_us_canary_count,
        )
        self.assertEqual(
            runtime["us_canonical_market_data_enabled"],
            expected_us_mode != "off"
            and (expected_us_mode == "on" or expected_us_canary_count > 0),
        )
        self.assertEqual(runtime["us_daily_read_binding_mode"], "canonical")
        self.assertEqual(runtime["us_daily_full_market_acquisition_enabled"], expected_us_mode == "on")
        self.assertEqual(
            runtime["us_daily_acquisition_rollout_mode"],
            expected_us_mode,
        )
        self.assertIn(
            runtime["us_daily_acquisition_scope"],
            {"none", "canary_targets", "all"},
        )
        self.assertIn(
            runtime["us_daily_acquisition_configuration_status"],
            {"valid", "invalid"},
        )
        self.assertEqual(
            runtime["fugle_realtime"]["provider"],
            "fugle_marketdata",
        )
        self.assertIn(
            runtime["fugle_realtime"]["connection"],
            {"disabled", "not_started", "connecting", "connected", "error"},
        )

    def test_health_check_keeps_invalid_canary_configuration_visible(self) -> None:
        with (
            unittest.mock.patch.object(
                settings,
                "us_canonical_market_data_mode",
                "canary",
            ),
            unittest.mock.patch.object(
                settings,
                "us_canonical_shadow_symbols",
                "AAPL,TSM,^SOX",
            ),
            unittest.mock.patch.object(
                settings,
                "us_canonical_canary_max_symbols",
                2,
            ),
        ):
            runtime = health_check()["runtime"]

        self.assertEqual(
            runtime["us_daily_acquisition_configuration_status"],
            "invalid",
        )
        self.assertFalse(runtime["us_daily_acquisition_enabled"])
        self.assertFalse(runtime["us_daily_full_market_acquisition_enabled"])
        self.assertEqual(runtime["us_daily_full_market_acquisition_reason"], "US_DAILY_ACQUISITION_CONFIGURATION_INVALID")
        self.assertEqual(runtime["us_daily_acquisition_scope"], "none")
        self.assertIn("exceeds max_symbols=2", runtime["us_daily_acquisition_limitations"][0])

    def test_us_intraday_health_reports_owned_flags_without_core_scheduler(self) -> None:
        with (
            unittest.mock.patch.object(settings, "enable_scheduler", False),
            unittest.mock.patch.object(settings, "enable_us_intraday_materializer", True),
            unittest.mock.patch.object(settings, "enable_us_index_quote_materializer", True),
            unittest.mock.patch.object(settings, "enable_us_index_intraday_materializer", True),
            unittest.mock.patch.object(settings, "enable_us_quote_retention_scheduler", True),
        ):
            materializer = health_check()["runtime"]["us_intraday_materializer"]

        self.assertTrue(materializer["enabled"])
        self.assertTrue(materializer["equity_lane"]["enabled"])
        self.assertTrue(materializer["index_lane"]["enabled"])
        self.assertTrue(materializer["index_lane"]["quote_enabled"])
        self.assertTrue(materializer["index_lane"]["intraday_enabled"])
        self.assertEqual(materializer["freshness_contract"]["quote_basis"], "fetched_time")
        self.assertTrue(materializer["retention_enabled"])

    def test_liveness_check_does_not_depend_on_runtime_or_database(self) -> None:
        payload = liveness_check()

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["checks"], {"process": "ok"})

    def test_readiness_check_requires_started_runtime_and_database(self) -> None:
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(started=True)))
        )
        db = MagicMock()
        db.execute.return_value.scalar_one.return_value = 1

        payload = readiness_check(request, db)

        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["checks"], {"runtime": "ok", "database": "ok"})
        db.execute.assert_called_once()

    def test_readiness_check_returns_503_when_runtime_is_not_started(self) -> None:
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(started=False)))
        )
        db = MagicMock()
        db.execute.return_value.scalar_one.return_value = 1

        response = readiness_check(request, db)
        payload = json.loads(response.body)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checks"], {"runtime": "not_ready", "database": "ok"})

    def test_readiness_check_returns_503_without_leaking_database_error(self) -> None:
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(started=True)))
        )
        db = MagicMock()
        db.execute.side_effect = RuntimeError("private database detail")

        response = readiness_check(request, db)
        payload = json.loads(response.body)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checks"], {"runtime": "ok", "database": "not_ready"})
        self.assertNotIn("private database detail", response.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
