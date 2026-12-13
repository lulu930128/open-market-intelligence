"""US fixed roster acceptance, isolated SQLite, synthetic SIP pages and controlled scheduler ticks."""
from datetime import date, datetime, timedelta, timezone
import json

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, USCorporateAction, USCompanyProfile, JobRun, USFixedResearchResult, USStockMaster
from app.jobs import us_watchlist_research as scan
from app.research import fixed_roster, us_fixed_postclose as fixed
from app.settings.store import stage_setting_payload
from app.us_market import history_platform, history_acquisition
from test_fixed_postclose import client_for
from test_research_trade_journal import engine, migration, MIGRATION_PATH
from test_us_observation_pipeline import BASIS, batch_fetch


def test_roster_migration_and_market_effective_dates(engine, monkeypatch):
    Base.metadata.create_all(engine)
    migrate = migration(MIGRATION_PATH.with_name("20261211_0111_us_fixed_postclose.py"))
    class AdoptionTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 26, 12, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(migrate, "datetime", AdoptionTime)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migrate.upgrade()
    factory = sessionmaker(engine)
    api = client_for(factory)
    url = "/settings/observation-screening/fixed-stocks"
    tw = api.get(url).body
    seed = api.get(url, market="US").body
    assert api.get(url, market="US", basis="2026-11-25").body["stocks"] == []
    assert [s["stock_id"] for s in seed["stocks"]] == list(fixed_roster.US_DEFAULT_IDS)
    invalid = {"expected_revision": seed["revision"], "stocks": [{"stock_id": "FAKE"}]}
    assert api.request("PUT", url, params={"market": "US"}, body=invalid).status_code == 422
    assert api.request("PUT", url, body=invalid).status_code == 422
    with factory.begin() as db:
        db.add(USStockMaster(symbol="BRK.B", exchange="NYSE", asset_type="stock"))
    with factory() as db:
        request = fixed_roster.USRosterUpdate(expected_revision=seed["revision"], stocks=[
            {"stock_id": "BRK.B"}, {"stock_id": "MCD", "enabled": False}])
        # After Black Friday's 13:00 New York close, changes apply on Monday.
        saved = fixed_roster.save_roster(db, request, now=datetime(2026,11,27,18,1,tzinfo=timezone.utc))
    assert api.get(url, market="US", basis="2026-11-27").body == seed
    assert api.get(url, market="US", basis="2026-11-30").body == saved
    assert api.request("PUT", url, params={"market": "US"}, body=invalid).status_code == 409
    empty_body = {"market": "US", "expected_revision": saved["revision"], "stocks": []}
    # A US write body cannot be used on the TW endpoint, even with an empty roster.
    assert api.request("PUT", url, body=dict(empty_body, expected_revision=tw["revision"])).status_code == 422
    empty = api.request("PUT", url, params={"market": "US"}, body=empty_body)
    assert empty.status_code == 200 and empty.body["stocks"] == []
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migrate.upgrade()
    assert api.get(url, market="US").body == empty.body
    assert api.get(url).body == tw
    with factory() as db:
        fixed.freeze(db, date(2026, 11, 30))
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        with pytest.raises(RuntimeError, match="US_FIXED_RESEARCH_HISTORY_PRESENT"):
            migrate.downgrade()


def test_scheduler_freezes_all_members_and_repairs_only_unfinished(engine, monkeypatch):
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    clock = [datetime(2026,11,4,22,45,tzinfo=timezone.utc)]
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)
    monkeypatch.setattr(scan, "utc_now", lambda: clock[0])
    monkeypatch.setattr(history_acquisition, "datetime", Frozen)
    monkeypatch.setattr(history_platform, "datetime", Frozen)
    monkeypatch.setattr(scan.settings, "enable_us_watchlist_research_scheduler", True)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr("app.settings.store.SessionLocal", factory)
    monkeypatch.setattr(scan.jobs, "SessionLocal", factory)
    # Drive the exact registered worker deterministically after enqueue commits.
    queued = []
    monkeypatch.setattr(scan.jobs, "_submit_requested_task", lambda task, job, args, request: queued.append((task, job, args)))
    monkeypatch.setattr(scan, "list_us_watchlist_symbols", lambda *a, **k: ["NVDA"])
    with factory.begin() as db:
        db.add_all([USStockMaster(symbol=s, exchange="NYSE", asset_type="ETF" if s=="SPY" else "stock",
                                  is_etf=s=="SPY") for s in ("AAPL","NVDA","MCD","SPY")])
        for offset, days in ((-1, 3), (1, 4)):
            db.add(USCorporateAction(symbol="NVDA", provider="fixture", action_type="dividend",
                event_date=BASIS+timedelta(days=days), amount=0.5, fetched_at=clock[0]+timedelta(days=offset),
                created_at=clock[0]+timedelta(days=offset), updated_at=clock[0]+timedelta(days=offset)))
        db.add_all([USCompanyProfile(symbol=s, provider="fixture", sector="technology", industry="hardware",
                                     fetched_at=clock[0]-timedelta(days=1)) for s in ("AAPL","NVDA")])
        stage_setting_payload(db, fixed_roster.US_ADOPTION_KEY, {"day": str(BASIS)})
        stocks = [{"stock_id": "NVDA"}, {"stock_id": "AAPL"}, {"stock_id": "MCD", "enabled": False}]
        stage_setting_payload(db, fixed_roster.US_KEY, {"changes": [{"day": str(BASIS), "roster": {"stocks": stocks}}]})
        stage_setting_payload(db, "us_observation_screening", {"minimum_score": 100, "minimum_average_volume": 1e8})
    calls, omit = [], ["AAPL"]
    fixture = batch_fetch([])
    def fetch(**kwargs):
        calls.append((kwargs["resource"], kwargs["symbols"]))
        page, url = fixture(**kwargs)
        if kwargs["resource"] == "bars" and omit:
            page["bars"].pop(omit[0], None)
        return page, url
    monkeypatch.setattr(history_acquisition, "fetch_alpaca_batch_page", fetch)
    api = client_for(factory)
    path = "/journal/fixed-postclose"
    assert api.get(path, market="US").body["items"] == []
    first = scan.run_scheduled_scan()
    assert first["request"]["fixed_symbols"] == ["NVDA", "AAPL"]
    assert first["request"]["scan_symbols"] == ["NVDA"]
    assert scan.run_scheduled_scan() is None and len(queued) == 1
    task, job, args = queued.pop()
    task(job, *args)
    with factory() as db:
        j = db.get(JobRun, job)
        assert j.status == "success", j.error_message
        assert json.loads(j.result_json)["status"] == "partial"
    rows = api.get(path, market="US", basis=str(BASIS)).body
    assert rows["market"] == "US"
    assert rows["session"]["status_counts"] == {"NO_SETUP":1, "DATA_BLOCKED":1}, rows
    assert rows["session"]["enabled_stock_ids"] == ["NVDA", "AAPL"]
    def detail(s):
        return api.get(path, market="US", basis=str(BASIS), stock_id=s).body["items"][0]
    saved = detail("NVDA")
    report = saved["report"]
    assert report["technical"]["market_relative"]["status"] == "available"
    assert report["context"]["action_checkpoint_id"] and report["context"]["complete_week_count"] > 40
    assert len(report["events"]["items"]) == 1
    assert report["events"]["items"][0]["dividend_amount"] == .5 and report["events"]["has_more"] is False
    assert report["price_map"]["atr"] > 0 and report["technical"]["windows"]["40"]["to"] == str(BASIS)
    assert report["directions"]["long"]["status"] == "NO_SETUP" and report["fundamentals"]["status"] == "missing"
    assert detail("AAPL")["report"]["preparation"]["evidence"]["reason_codes"]
    assert api.get(path, market="US", stock_id="NVDA").body["items"][0]["stock_id"] == "NVDA"
    assert api.get(path, basis=str(BASIS)).body["items"] == []
    assert scan.run_scheduled_scan() is None and not queued
    calls.clear()
    omit.clear()
    clock[0] += timedelta(minutes=15)
    retry = scan.run_scheduled_scan()
    assert retry["request"]["selection"] == "fixed_repair" and retry["request"]["symbols"] == ["AAPL"]
    task, job, args = queued.pop()
    task(job, *args)
    assert all("NVDA" not in symbols for _, symbols in calls)
    recovered = detail("AAPL")
    assert recovered["status"] == "NO_SETUP" and recovered["attempts"] == 2, recovered
    assert recovered["report"]["technical"]["sector_peer_relative"]["status"] == "available"
    assert recovered["report"]["context"]["daily_lineage"]["raw_receipt_ids"]
    assert detail("NVDA") == saved
    # Replay the original frozen worker after both members have durable results.
    # Preserve the market scan, but do not reacquire or rewrite fixed research.
    calls.clear()
    with factory() as db:
        monkeypatch.setattr(scan, "ensure_watchlist_history", lambda *a, **k: {"external_calls": 0})
        replay = scan.scan_slice(db, first["request"], lambda **k: None)
        assert replay["status"] == "completed" and not replay["fixed_pending"] and not calls
    assert detail("AAPL") == recovered
    assert scan.run_scheduled_scan() is None and not queued
    with factory() as db:
        assert db.query(USFixedResearchResult).count() == 2
        assert fixed.next_missing(db, BASIS, date(2026,11,5)) == date(2026,11,5)
        assert db.query(JobRun).count() == 2

def test_unavailable_requires_two_independent_complete_omission_proofs(engine):
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as db:
        fixed.freeze(db, BASIS)
        symbol = fixed_roster.US_DEFAULT_IDS[0]
        first = datetime(2026, 11, 4, 23, tzinfo=timezone.utc)
        def attempt(i, fresh, stamp):
            report = {"cutoff": stamp.isoformat(), "status": "DATA_BLOCKED", "reason_codes": ["MISSING_HISTORY"],
                "preparation": {"omission_proof": {"missing_dates": [str(BASIS)], "raw_result_ids": [i],
                    "observed_at": stamp.isoformat(), "fresh_pages": fresh}}}
            return fixed.persist_report(db, BASIS, symbol, report, now=stamp)
        assert attempt(1, True, first) == "DATA_BLOCKED"
        assert attempt(1, False, first + timedelta(hours=2)) == "DATA_BLOCKED"
        assert attempt(2, True, first + timedelta(days=1)) == "DATA_UNAVAILABLE"
        row = db.get(USFixedResearchResult, (BASIS, symbol))
        assert row.attempts == 3 and row.next_check is None
        assert json.loads(row.result_json)["preparation"]["first_omission_proof"]["raw_result_ids"] == [1]

        assert fixed.reopen_new_evidence(db) is None
        db.add(USStockMaster(symbol=symbol, exchange="NYSE", asset_type="stock"))
        db.commit()
        history_platform.ensure_symbol_history(db, symbols=[symbol], basis=BASIS, bars=1,
            include_actions=False, fetcher=batch_fetch([]))
        assert fixed.reopen_new_evidence(db) == BASIS
        assert db.get(USFixedResearchResult, (BASIS, symbol)).status == "PENDING"


def test_conditional_setup_roundtrips_with_invalidation_and_targets(engine, monkeypatch):
    from app.us_market import fixed_research
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    at = datetime(2026, 11, 4, 23, tzinfo=timezone.utc)
    # Deterministic confirmed levels; the strategy and its rejection gates are real.
    def zone(price, side):
        return {"upper": price, "lower": price, "side": side, "evidence": [{"method": "confirmed_five_bar_pivot"}]}
    monkeypatch.setattr(fixed_research, "build_price_map", lambda a: {"status": "ready", "reason_codes": [],
        "reference_price": 100, "atr": 2, "zones": [zone(98,"support"), zone(103,"resistance"), zone(108,"resistance")]})
    daily = [{"time": str(BASIS-timedelta(days=i)), "high": 101, "low": 96, "close": 100,
              "source": "fixture"} for i in reversed(range(150))]
    evidence = {"daily": daily, "weekly": daily[::5], "raw_daily": daily, "corporate_action_coverage": {},
                "latest_indicators": {"daily": {}, "weekly": {}}, "daily_lineage": {"adjustment_reasons": []}}
    with factory() as db:
        fixed.freeze(db, BASIS)
        rev, policy, params = fixed.frozen_inputs(db, BASIS)
        assessment = {"evidence": evidence, "decision_usable": True, "missing": [], "qualified_directions": ["long"],
            "signed_score": 78, "minimum_score": 50, "components": [], "settings_revision": policy.revision,
            "input_revision": "fixture", "price_basis": "completed_reference_adjusted",
            "technical_parameter_revision": params.revision, "limitations": []}
        report = fixed_research.report(db, "MCD", BASIS, at, assessment, rev)
        assert fixed.persist_report(db, BASIS, "MCD", report, now=at) == "SETUP"
    stored = client_for(factory).get("/journal/fixed-postclose", market="US", basis=str(BASIS), stock_id="MCD").body
    direction = stored["items"][0]["report"]["directions"]["long"]
    assert direction["strategy"]["stop_price"] < direction["strategy"]["entry_price"] and direction["counter_evidence"]
    assert [t["price"] for t in direction["strategy"]["targets"]] == [103, 108]


def test_pause_resumes_frozen_fixed_members_after_roster_edit(engine, monkeypatch):
    from copy import deepcopy
    from app.utils.owner_checkpoint import validate_owner_state

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    at = datetime(2026, 11, 4, 23, tzinfo=timezone.utc)
    acquired = []
    def acquire(db, *, symbols, **kwargs):
        acquired.extend(symbols)
        return {"external_calls": 0}
    def materialize(db, *, basis, symbol, cutoff, **kwargs):
        report = {"status": "NO_SETUP", "reason_codes": [], "cutoff": cutoff.isoformat()}
        return fixed.persist_report(db, basis, symbol, report, now=cutoff), None
    monkeypatch.setattr(scan, "ensure_symbol_history", acquire)
    monkeypatch.setattr(fixed, "research_symbol", materialize)
    monkeypatch.setattr(scan, "utc_now", lambda: at)
    symbols = ["MCD", "YUM"]
    with factory.begin() as db:
        stage_setting_payload(db, fixed_roster.US_KEY, {"changes": [
            {"day": str(BASIS), "roster": {"stocks": [{"stock_id": s} for s in symbols]}}]})
    saved = []
    class CheckpointReached(Exception):
        pass
    def stop(phase, state):
        if phase == "checkpoint":
            validate_owner_state(state, safe=True)
            saved.append(deepcopy(state))
            raise CheckpointReached()
    with factory() as db:
        fixed.freeze(db, BASIS)
        revision, _, _ = fixed.frozen_inputs(db, BASIS)
        payload = {"symbols": symbols, "fixed_symbols": symbols, "scan_symbols": [], "roster_revision": revision,
            "batch_size": 1, "basis_trade_date": str(BASIS), "history_bars": 400, "membership_hash": "fixture"}
        with pytest.raises(CheckpointReached):
            scan.scan_slice(db, payload, lambda **k: None, continuation={"continuation": stop})
        assert fixed.unfinished(db, BASIS) == ["YUM"]
        new = fixed_roster.USRosterUpdate(stocks=(), expected_revision=revision)
        fixed_roster.save_roster(db, new, now=at)
    with factory() as db:
        result = scan.scan_slice(db, payload, lambda **k: None, continuation={"resume_state": saved[0]})
        assert result["status"] == "completed" and result["processed_symbols"] == 2
        assert acquired == ["MCD", "SPY", "YUM"]
        assert [(r.stock_id, r.attempts) for r in db.query(USFixedResearchResult).order_by(
            USFixedResearchResult.position)] == [("MCD", 1), ("YUM", 1)]
