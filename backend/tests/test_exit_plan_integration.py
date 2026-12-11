"""Offline Backend -> CLI -> original Runtime/Journal/KGI owner integration."""

import asyncio
# Windows creates a loopback socketpair for ASGI event-loop wakeups. Create
# it before the network guard; all application code executes under the guard.
ASGI_LOOP = asyncio.new_event_loop()
import g3_offline_guard
g3_offline_guard.install()

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from fastapi import FastAPI
import asyncio
import json

from app.market.trading_calendar import taiwan_order_acceptance_window
from app.market_data.contracts import AuthorityClass, InstrumentKey, InstrumentType, Market, QuoteObservation, SessionPriceLimits, SourceLineage
from app.research.exit_plan_service import ExitPlanService, market_evidence
from app.routers import exit_plans
from app.jobs import exit_plan_scheduler
from execution_runtime.headless import dispatch
from execution_runtime.tests.test_exit_plan import ExitHarness, PLAN


def official_quote(now, *, upper="300", authority=AuthorityClass.EXCHANGE, day=None, content_hash="a" * 64):
    lineage = SourceLineage(provider="twse_mis", source="TWSE MIS", authority=authority,
        event_at=now, received_at=now, fetched_at=now, cache_hit=True, content_hash=content_hash)
    return QuoteObservation(instrument=InstrumentKey(market=Market.TW, symbol="8227", venue="TPEX",
        instrument_type=InstrumentType.STOCK), lineage=lineage, trade_date=day or (now + timedelta(hours=8)).date(),
        previous_close="200", price_limits=SessionPriceLimits(trade_date=day or (now + timedelta(hours=8)).date(),
            lower="180", upper=upper, lineage=lineage))


class OfflineClient:
    def __init__(self, app):
        self.app = app

    def request(self, method, path, body=None):
        messages = []
        async def run():
            async def receive():
                return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b"", "more_body": False}
            async def send(message):
                messages.append(message)
            await self.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
                "query_string": b"", "headers": [(b"content-type", b"application/json")],
                "client": ("offline", 1), "server": ("offline", 80)}, receive, send)
        ASGI_LOOP.run_until_complete(run())
        return SimpleNamespace(status_code=messages[0]["status"],
            json=lambda: json.loads(b"".join(m.get("body", b"") for m in messages[1:])))

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, *, json):
        return self.request("POST", path, json)


class ExitPlanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = ExitHarness(Path(self.temp.name) / "journal.sqlite")
        self.addCleanup(self.h.close)
        self.upper = "220"
        self.calls = []
        self.service = ExitPlanService(control=self.control, clock=lambda: self.h.now,
            evidence=lambda db, plan, pin, now: market_evidence(plan, pin, now, official_quote(now, upper=self.upper)))
        self.h.create()

    def control(self, value):
        self.calls.append(value)
        self.assertEqual(value["operation"], "command")
        return dispatch(self.h.app, value["request"], selected_account=self.h.runtime.account_id)

    def cycle(self):
        return exit_plan_scheduler.run_exit_plan_cycle(session_factory=lambda: nullcontext(None),
            service_factory=lambda db: self.service, clock=lambda: self.h.now)

    def test_real_exchange_enum_220_bound_no_synthetic_official(self):
        current = self.service.preview("held-8227")
        evidence = current["market_evidence"]
        self.assertEqual(evidence["source"]["lineage"]["authority"], "exchange")
        self.assertEqual(evidence["source"]["upper"], "220")
        self.assertTrue(all(not leg["legal"] and "OUTSIDE_DAILY_PRICE_LIMITS" in leg["reasons"] for leg in evidence["legs"]))
        self.upper = "300"
        self.h.now += timedelta(seconds=1)
        self.assertTrue(all(leg["legal"] for leg in self.service.preview("held-8227")["market_evidence"]["legs"]))

    def test_vendor_cache_authority_missing_lineage_stale_day_future_rejected(self):
        p = self.h.app.exit_plan_status("held-8227")
        for authority in (AuthorityClass.VENDOR, AuthorityClass.CACHE, AuthorityClass.BROKER, AuthorityClass.DERIVED):
            evidence = market_evidence(p["plan"], p["digest"], self.h.now, official_quote(self.h.now, authority=authority))
            self.assertTrue(all(not leg["legal"] for leg in evidence["legs"]))
        for quote in (None, official_quote(self.h.now, content_hash=None),
                      official_quote(self.h.now, day=(self.h.now - timedelta(days=1)).date()),
                      official_quote(self.h.now + timedelta(seconds=1))):
            evidence = market_evidence(p["plan"], p["digest"], self.h.now, quote)
            self.assertTrue(all(not leg["legal"] for leg in evidence["legs"]))

    def test_invalid_tick_not_rounded_into_legal_price(self):
        p = self.h.app.exit_plan_status("held-8227")
        value = deepcopy(p["plan"])
        value["legs"][0]["limit_price"] = "229.1"
        evidence = market_evidence(value, p["digest"], self.h.now, official_quote(self.h.now))
        self.assertIn("INVALID_PRICE_TICK", evidence["legs"][0]["reasons"])
        self.assertEqual(evidence["legs"][0]["limit_price"], "229.1")

    def test_official_odd_date_transition_and_common_acceptance(self):
        for day, lot, expected, match in (("2026-11-10", "Odd", "09:00", "09:10"),
                ("2026-12-04", "Odd", "09:00", "09:10"), ("2026-12-07", "Odd", "08:30", "09:00"),
                ("2026-11-10", "Common", "08:30", "09:00")):
            start, end, first = taiwan_order_acceptance_window(datetime.fromisoformat(day).date(), lot)
            self.assertEqual(start.strftime("%H:%M"), expected)
            self.assertEqual(first.strftime("%H:%M"), match)
            self.assertEqual(end.strftime("%H:%M"), "13:30")

    def test_registered_scheduler_without_http_posts_daily_once_and_partial_renewal(self):
        # Register the actual callback, then invoke it as APScheduler would.
        captured = []
        scheduler = SimpleNamespace(add_job=lambda func, **kw: captured.append((func, kw)))
        with patch("app.config.settings.enable_exit_plan_scheduler", True):
            self.assertTrue(exit_plan_scheduler.add_exit_plan_job(scheduler))
        callback, settings = captured[0]
        self.assertIs(callback, exit_plan_scheduler.run_exit_plan_cycle)
        self.assertEqual(settings["max_instances"], 1)
        self.assertTrue(settings["coalesce"])
        self.h.arm()  # Only consent in this scenario.
        def scheduled():
            return callback(session_factory=lambda: nullcontext(None), service_factory=lambda db: self.service,
                            clock=lambda: self.h.now)
        scheduled()  # 11/10 published upper 220, not 229.
        self.assertEqual(self.h.broker.attempts, [])
        self.h.now += timedelta(days=1)
        self.h.open(); self.upper = "300"
        scheduled(); scheduled()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [100, 100, 100])
        self.h.fill("O0001", 40, "fixture-fill40")
        for oid in list(self.h.broker.orders):
            self.h.terminal(oid)
        self.h.now += timedelta(days=1)
        self.h.open()
        scheduled()
        self.assertEqual([a["qty"] for a in self.h.broker.attempts], [100, 100, 100, 60, 100, 100])
        self.assertFalse(self.h.runtime.strategy_effects)
        self.assertTrue(self.h.runtime.verify())
        self.assertEqual(sum(c["request"]["argv"][0] == "exit-plan-arm" for c in self.calls), 0)

    def test_calendar_and_acceptance_without_manual_post(self):
        self.h.arm(); self.upper = "300"
        for now in (datetime(2026, 11, 14, 1, 0, tzinfo=timezone.utc),
                    datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc),
                    datetime(2026, 11, 10, 0, 24, tzinfo=timezone.utc)):
            self.h.now = now
            before = len(self.calls)
            self.assertEqual(self.cycle()["status"], "WAITING_SESSION")
            self.assertEqual(len(self.calls), before)
        self.h.now = datetime(2026, 11, 10, 0, 30, tzinfo=timezone.utc)
        self.cycle()
        self.assertEqual(self.h.broker.attempts, [])
        self.h.now = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)
        self.h.open(); self.cycle()
        self.assertEqual(len(self.h.broker.attempts), 3)

    def test_native_rejects_evidence_identity_date_expiry(self):
        original = self.h.evidence()
        for field, value in (("trade_date", "2026-11-09"), ("plan_digest", "0" * 64),
                             ("valid_until", self.h.now.isoformat()), ("symbol", "2330")):
            with self.assertRaises(ValueError):
                self.h.app.exit_plan_market("held-8227", {**original, field: value})

    def test_api_success_validation_and_disabled_arm_error(self):
        app = FastAPI()
        app.include_router(exit_plans.router, prefix="/plans")
        app.dependency_overrides[exit_plans.get_db] = lambda: None
        client = OfflineClient(app)
        with patch.object(exit_plans, "ExitPlanService", lambda db: self.service):
            response = client.get("/plans/held-8227")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.post("/plans", json={**PLAN, "quantity": 300.5}).status_code, 422)
            before = len(self.calls)
            client.get("/plans")
            self.assertEqual(self.calls[-1]["request"]["argv"], ["exit-plan-list"])
            self.assertEqual(len(self.calls), before + 1)
            p = response.json()
            self.h.runtime.exit_plan_effects = False
            # Simulate native's normal sanitized error envelope, as pipe does.
            def safe_control(value):
                try:
                    return self.control(value)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
            self.service.control = safe_control
            response = client.post("/plans/held-8227/arm", json={"request_id": "arm-api",
                "expected_revision": p["revision"], "expected_digest": p["digest"]})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"], "EXIT_PLAN_EFFECTS_DISABLED")

    def test_mcp_thin_routes_preserve_request_and_errors(self):
        import importlib.util
        path = Path(__file__).resolve().parents[2] / "agents/omi_mcp_server/server.py"
        spec = importlib.util.spec_from_file_location("exit_mcp_fixture", path)
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        calls = []
        with patch.object(server, "_api_post", side_effect=lambda path, payload: calls.append((path, payload)) or payload):
            arguments = {"operation": "arm", "plan_id": "held-8227", "request_id": "same-id",
                         "expected_revision": 1, "expected_digest": "a" * 64}
            result = server._call_tool("omi.exit_plan", arguments)
            self.assertEqual(result["request_id"], "same-id")
            self.assertEqual(calls[0][0], "/api/research/conditional-candidates/exit-plans/held-8227/arm")
            with self.assertRaises(ValueError):
                server._call_tool("omi.exit_plan", {**arguments, "evidence": {"legal": True}})
        with patch.object(server, "_api_post", side_effect=RuntimeError("EXECUTOR_RESPONSE_UNKNOWN")):
            with self.assertRaisesRegex(RuntimeError, "EXECUTOR_RESPONSE_UNKNOWN"):
                server._call_tool("omi.exit_plan", arguments)
        self.assertTrue(any(t["name"] == "omi.exit_plan" for t in server.TOOLS))

    def test_disabled_scheduler_and_feature_defaults(self):
        from app.config import settings
        self.assertFalse(settings.enable_exit_plan_scheduler)
        registered = []
        scheduler = SimpleNamespace(add_job=lambda *args, **kwargs: registered.append(kwargs))
        self.assertTrue(exit_plan_scheduler.add_exit_plan_job(scheduler))
        self.assertEqual(registered[0]["id"], "held_stock_exit_plans")
        self.h.runtime.exit_plan_effects = False
        self.assertEqual(self.cycle()["status"], "DISABLED")

    def test_native_flag_does_not_enable_strategy_or_allow_probe(self):
        from execution_runtime import __main__ as entry, launch
        for runner, argv in ((entry.main, ["native", "--connect", "--probe", "--enable-exit-plan-effects"]),
                             (launch.main, ["--connect", "--probe", "--enable-exit-plan-effects"])):
            with self.assertRaises(SystemExit):
                runner(argv)


def tearDownModule():
    ASGI_LOOP.close()


if __name__ == "__main__":
    unittest.main()

class TradeHttpTests(unittest.TestCase):
    def test_router_cli_consent_pump_and_exact_readback(self):
        from unittest.mock import patch
        from app.routers import conditional_candidates
        from app.research.exit_plan_service import deliver_protection_market
        from types import SimpleNamespace
        with TemporaryDirectory() as root:
            h = ExitHarness(Path(root) / "journal.sqlite")
            try:
                service = ExitPlanService(control=lambda v: dispatch(h.app, v["request"], selected_account=h.runtime.account_id))
                app = FastAPI()
                root_path = "/api/research/conditional-candidates"
                app.include_router(conditional_candidates.router, prefix=root_path)
                client = OfflineClient(app)
                path = root_path + "/trade-plans"
                with patch.object(exit_plans, "ExitPlanService", return_value=service):
                    account = client.get(path).json()["account_ref"]
                    spec = dict(plan_id="entry", account_ref=account, symbol="8227", venue="TPEX", lot="Common",
                                quantity=2000, valid_from=h.day, entry_limit="199", position_type="cash")
                    draft = client.post(path, json=spec)
                    self.assertEqual(draft.status_code, 201, draft.json())
                    self.assertEqual(client.get(path + "/entry").json()["state"], "DRAFT")
                    self.assertFalse(h.broker.attempts)
                    consent = dict(request_id="exact", expected_revision=1, expected_digest=draft.json()["digest"])
                    for _ in range(2):
                        self.assertEqual(client.post(path + "/entry/arm", json=consent).status_code, 200)
                    snapshot = SimpleNamespace(resolved=SimpleNamespace(quote=official_quote(h.now),
                        health=SimpleNamespace(selection_reason="fixture")), limitations=[])
                    with patch("app.market.public_quote_platform.read_taiwan_quote_snapshot", return_value=snapshot):
                        delivered = deliver_protection_market(None, control=service.control, now=h.now)
                    self.assertEqual(delivered[0]["status"], "DELIVERED")
                    from execution_runtime.tests.test_strategy import idle
                    idle(h.runtime)
                    value = client.get(path + "/entry").json()
                    self.assertEqual(value["requests"], [dict(consent, action="arm", revision=2, outcome="APPLIED")])
                    self.assertEqual(len(value["orders"]), 1)
                    self.assertEqual(value["orders"][0]["quantity"], 2000)
                    self.assertEqual(len(h.broker.attempts), 1)
            finally:
                h.close()

    def test_fixed_draft_routes_and_older_native_fail_closed(self):
        from contextlib import ExitStack
        from app.routers import conditional_candidates as routes
        from app.research.manual_desk_service import ManualDeskService
        from app.research.candidate_control import ControlUnavailable

        app = FastAPI()
        app.include_router(routes.router, prefix="/fixture")
        client = OfflineClient(app)
        with TemporaryDirectory() as root, ExitStack() as cleanup:
            h = ExitHarness(Path(root) / "journal.sqlite")
            cleanup.callback(h.close)
            status = {}
            sent = []

            def control(value):
                if value["operation"] == "status":
                    return status
                argv = value["request"]["argv"]
                sent.append(argv)
                if argv[0].startswith("desk-protection"):
                    raise ControlUnavailable("EXECUTOR_RESPONSE_UNKNOWN")
                return dispatch(h.app, value["request"], selected_account=h.runtime.account_id)

            with patch.object(exit_plans, "ExitPlanService", return_value=ExitPlanService(control=control)), \
                    patch.object(routes, "ManualDeskService", return_value=ManualDeskService(control=control)):
                spec = dict(plan_id="entry", account_ref=client.get("/fixture/trade-plans").json()["account_ref"],
                            symbol="8227", venue="TPEX", lot="Common", quantity=2000, valid_from=h.day,
                            entry_limit="199", position_type="cash")
                row = client.post("/fixture/trade-plans", json=spec).json()
                plan = dict(plan=dict(spec, entry_limit="198"), reason="edit", request_id="rev",
                            expected_digest=row["digest"], expected_revision=1)
                rules = dict(enabled=False, exit_limit_price="190", stop_loss="190")
                order = dict(market="TW", request_id="edit", expected_revision=1, rules=rules)
                path = "/fixture/trade-plans/entry/revise-draft"
                protection = "/fixture/desk/executions/entry/protection-draft"
                sent.clear()
                for route, body in ((path, plan), (protection, order)):
                    self.assertEqual(client.post(route, json=dict(body, caller="app", approved=True)).status_code, 422)
                    blocked = client.post(route, json=body)
                    self.assertEqual(blocked.status_code, 503)
                    self.assertEqual(blocked.json()["detail"]["code"], "NATIVE_DRAFT_REVISIONS_UNAVAILABLE")
                self.assertFalse(sent)
                status["draft_revision_contract"] = "omi.draft-revisions.v1"
                for enabled in (True, 0, "false", None):
                    bad = dict(order, rules=dict(rules, enabled=enabled))
                    self.assertEqual(client.post(protection, json=bad).status_code, 422)
                self.assertFalse(sent)
                unknown = client.post(protection, json=order)
                self.assertEqual(unknown.status_code, 503)
                self.assertEqual(unknown.json()["detail"]["code"], "EXECUTOR_RESPONSE_UNKNOWN")
                self.assertEqual([v[0] for v in sent], ["desk-protection-draft"])
                revised = client.post(path, json=plan)
                self.assertEqual(revised.status_code, 200, revised.json())
                self.assertEqual(sent[-1][:3], ["trade-change", "entry", "revise-draft"])
                self.assertEqual(revised.json()["state"], "DRAFT")
                self.assertEqual(revised.json()["revision"], 2)
                self.assertFalse(h.broker.attempts)

    def test_odd_acceptance_change_uses_calendar(self):
        from datetime import date
        for day, expected in ((date(2026,12,4), (9,0)), (date(2026,12,7), (8,30))):
            start, _, _ = taiwan_order_acceptance_window(day, "Odd")
            self.assertEqual((start.hour, start.minute), expected)
