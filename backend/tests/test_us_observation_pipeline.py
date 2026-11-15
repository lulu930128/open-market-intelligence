"""US bulk repair, event lineage, scoring and lifecycle regression, isolated IO."""
from datetime import date, datetime, timezone, timedelta
import json
import math

import pytest
from sqlalchemy.orm import Session

from app.db.models import Base, USStockMaster, USDailyPrice, JobRun
from app.us_market import history_platform as history, observation_research as research
from app.us_market.corporate_action_history import read_coverage, analysis_prices
from app.us_market.history_acquisition import history_pages
from app.us_market.market_data.descriptors import ALPACA_BATCH_DAILY_DESCRIPTOR
from app.us_market.daily_market_state import resolve_us_instrument_identity
from app.us_market.price_map import entry_exit_strategy
from app.research import trade_journal, proposal_retention
from app.research.observation_screening import USObservationSettings
from app.research.trade_proposal import PaperStrategy
from test_research_trade_journal import engine

BASIS = date(2026, 11, 4)


@pytest.fixture
def db(engine, monkeypatch):
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([USStockMaster(symbol=s, exchange="NASDAQ", is_etf=False) for s in ("NVDA", "AAPL")])
        session.commit()
        monkeypatch.setattr(history, "list_us_watchlist_symbols", lambda *a, **k: ["NVDA", "AAPL"])
        yield session


def batch_fetch(calls, *, page_size=10000, fail_page=None):
    def fetch(**kwargs):
        calls.append(kwargs)
        if kwargs["resource"] == "corporate_actions":
            return {"corporate_actions": {}, "next_page_token": None}, "https://fixture.invalid/actions"
        dates = history.required_dates(BASIS, research.history_requirement())
        rows = [(s, d, i) for s in kwargs["symbols"] for i, d in enumerate(dates)
                if kwargs["start"] <= d <= kwargs["end"]]
        offset = int(kwargs["page_token"] or 0)
        if offset == fail_page:
            raise TimeoutError("fixture page failure")
        payload = {}
        for symbol, day, i in rows[offset:offset+page_size]:
            close = 100 + i * .1 + 2 * math.sin(i / 7)
            payload.setdefault(symbol, []).append({"t": str(day)+"T05:00:00Z", "o": close-.3,
                "h": close+1, "l": close-1, "c": close, "v": 1_000_000})
        return {"bars": payload, "next_page_token": str(offset+page_size) if len(rows) > offset+page_size else None}, "https://fixture.invalid/bars"
    return fetch


def test_paginated_bulk_persists_missing_only_and_rereads_full_history(db):
    calls = []
    first = history.ensure_watchlist_history(db, symbols=("NVDA", "AAPL"), basis=BASIS, bars=30,
        fetcher=batch_fetch(calls, page_size=35))
    assert first["external_calls"] == 3  # Two total-symbol bar pages and one event page.
    assert {v["status"] for v in first["symbols"].values()} == {"ready"}
    before = {r.id: (r.raw_payload_hash, r.close_price) for r in db.query(USDailyPrice).all()}
    again = history.ensure_watchlist_history(db, symbols=("NVDA", "AAPL"), basis=BASIS, bars=30,
        fetcher=batch_fetch(calls))
    assert again["external_calls"] == 0 and len(calls) == 3
    assert before == {r.id: (r.raw_payload_hash, r.close_price) for r in db.query(USDailyPrice).all()}
    victim = db.query(USDailyPrice).filter(USDailyPrice.symbol == "NVDA").order_by(USDailyPrice.trade_date).offset(10).first()
    db.delete(victim); db.commit()
    repaired = history.ensure_watchlist_history(db, symbols=("NVDA",), basis=BASIS, bars=30, fetcher=batch_fetch(calls))
    assert repaired["external_calls"] == 1 and repaired["symbols"]["NVDA"]["status"] == "ready"


def test_partial_page_failure_preserves_bars_but_never_certifies_actions(db):
    calls = []
    with pytest.raises(TimeoutError):
        history.ensure_watchlist_history(db, symbols=("NVDA", "AAPL"), basis=BASIS, bars=30,
            fetcher=batch_fetch(calls, page_size=35, fail_page=35))
    assert db.query(USDailyPrice).count() == 35
    proof = read_coverage(db, symbol="NVDA", start=BASIS, end=BASIS, cutoff=datetime.now(timezone.utc))
    assert proof["status"] == "unknown"
    result = history.ensure_watchlist_history(db, symbols=("NVDA", "AAPL"), basis=BASIS, bars=30, fetcher=batch_fetch(calls))
    assert all(v["status"] == "ready" for v in result["symbols"].values())


def test_latest_bar_alone_does_not_satisfy_weekly_history(db, monkeypatch):
    calls = []
    history.ensure_watchlist_history(db, symbols=("NVDA",), basis=BASIS, bars=1, fetcher=batch_fetch(calls), include_actions=False)
    result = history.ensure_watchlist_history(db, symbols=("NVDA",), basis=BASIS,
        bars=research.history_requirement(), fetcher=batch_fetch(calls))
    assert result["symbols"]["NVDA"]["available_bars"] == research.history_requirement()
    policy = USObservationSettings(minimum_score=1)
    monkeypatch.setattr(research, "read_settings", lambda *a, **k: policy)
    cutoff = datetime.now(timezone.utc)
    assessment = research.evaluate_observation(db, symbol="NVDA", basis=BASIS, cutoff=cutoff)
    assert assessment["decision_usable"], assessment["missing"]
    assert assessment["qualified_directions"]
    saved = research.save_observation(db, symbol="NVDA", basis=BASIS, cutoff=cutoff, assessment=assessment)
    version = saved["candidates"][0]["proposal"]["proposal"]
    assert version["market"] == "US" and version["contract_version"] == "research.observation.v1"
    assert "entry_price" not in version["strategy"]
    again = research.save_observation(db, symbol="NVDA", basis=BASIS, cutoff=cutoff, assessment=assessment)
    assert again["created"] == 0 and again["deduplicated"] == 1


def test_split_and_cash_adjustment_does_not_mutate_raw_or_hide_unknown_event():
    points = [{"time": "2026-11-02", "open": 100, "high": 102, "low": 98, "close": 100, "volume": 100},
              {"time": "2026-11-03", "open": 50, "high": 51, "low": 49, "close": 50, "volume": 200},
              {"time": "2026-11-04", "open": 49, "high": 50, "low": 48, "close": 49, "volume": 200}]
    proof = {"status": "complete", "events": [
        {"kind": "forward_splits", "ex_date": "2026-11-03", "old_rate": 1, "new_rate": 2},
        {"kind": "cash_dividends", "ex_date": "2026-11-04", "rate": 1}]}
    adjusted, reasons = analysis_prices(points, proof, basis=BASIS)
    assert reasons == [] and adjusted[0]["close"] == 49 and adjusted[0]["volume"] == 200
    assert points[0]["close"] == 100
    proof["events"].append({"kind": "spin_offs", "ex_date": "2026-11-03"})
    assert analysis_prices(points, proof, basis=BASIS)[1] == ["CORPORATE_ACTION_ADJUSTMENT_UNSUPPORTED:spin_offs"]


def test_merger_acquirer_is_not_adjusted_but_acquiree_remains_blocked():
    points = [{"time": "2026-11-02", "close": 100}]
    event = {"kind": "stock_and_cash_mergers", "acquirer_symbol": "SNPS", "acquiree_symbol": "ANSS",
             "requested_symbol": "SNPS", "ex_date": "2026-11-03"}
    assert analysis_prices(points, {"status": "complete", "events": [event]}, basis=BASIS) == (points, [])
    event["requested_symbol"] = "ANSS"
    assert analysis_prices(points, {"status": "complete", "events": [event]}, basis=BASIS)[1] == ["CORPORATE_ACTION_ADJUSTMENT_UNSUPPORTED:stock_and_cash_mergers"]


def test_unfinished_week_is_excluded_and_missing_day_cannot_make_week():
    days = [date(2026, 11, 2)+timedelta(days=i) for i in range(5)]
    points = [{"time": str(d), "open": 1, "high": 2, "low": 1, "close": 2, "volume": 10} for d in days]
    assert research.completed_weeks(points[:3], basis=BASIS) == []
    assert len(research.completed_weeks(points, basis=days[-1])) == 1
    assert research.completed_weeks(points[:2]+points[3:], basis=days[-1]) == []


@pytest.mark.parametrize("direction", ["long", "short"])
def test_price_map_requires_confirmed_entry_and_two_real_targets(direction):
    sign = 1 if direction == "long" else -1
    side = "support" if sign == 1 else "resistance"
    other = "resistance" if sign == 1 else "support"
    zone = lambda p, s: {"lower": p, "upper": p, "side": s, "evidence": [{"method": "confirmed_five_bar_pivot"}]}
    price_map = {"status": "ready", "reference_price": 100, "atr": 2,
        "zones": [zone(100-sign*2, side), zone(100+sign*3, other), zone(100+sign*6, other)]}
    strategy, selected = entry_exit_strategy(price_map, direction=direction)
    assert strategy.direction == sign and len(strategy.targets) == 2
    price_map["zones"].pop()
    with pytest.raises(ValueError, match="TWO_TARGET"):
        entry_exit_strategy(price_map, direction=direction)


def test_us_retention_uses_new_york_open_and_full_two_sessions(monkeypatch):
    monkeypatch.setattr("app.market.calendar_status.build_us_calendar_status", lambda at: {"calendar_verified_years": [2026]})
    friday = datetime(2026, 11, 13, 23, tzinfo=timezone.utc)
    assert proposal_retention.opening_after(friday, 1, market="US") == datetime(2026, 11, 16, 14, 30, tzinfo=timezone.utc)
    assert proposal_retention.opening_after(friday, 3, market="US") == datetime(2026, 11, 18, 14, 30, tzinfo=timezone.utc)


def test_program_nomination_from_observation_preserves_us_contract_and_manual_move(db, monkeypatch):
    from app.jobs import us_program_nomination as program
    from app.research.trade_journal_http_service import move
    from app.research.trade_journal_http_schemas import ProposalMove
    calls = []
    history.ensure_watchlist_history(db, symbols=("NVDA",), basis=BASIS,
        bars=research.history_requirement(), fetcher=batch_fetch(calls))
    monkeypatch.setattr(research, "read_settings", lambda *a, **k: USObservationSettings(minimum_score=1))
    cutoff = datetime.now(timezone.utc)
    assessment = research.evaluate_observation(db, symbol="NVDA", basis=BASIS, cutoff=cutoff)
    saved = research.save_observation(db, symbol="NVDA", basis=BASIS, cutoff=cutoff, assessment=assessment)
    source = saved["candidates"][0]["proposal"]["proposal"]
    sign = source["strategy"]["direction"]
    side = "support" if sign == 1 else "resistance"
    other = "resistance" if sign == 1 else "support"
    zone = lambda p, s: {"lower": p, "upper": p, "side": s, "evidence": [{"method": "confirmed_five_bar_pivot"}]}
    monkeypatch.setattr(program, "build_price_map", lambda a: {"status": "ready", "reference_price": 100,
        "atr": 2, "zones": [zone(100-sign*2, side), zone(100+sign*3, other), zone(100+sign*6, other)]})
    receipt = program.analyze_inline(db, source["creation_id"], source["revision_id"])
    assert receipt["status"] == "success" and receipt["result"]["status"] == "nominated", receipt
    ref = receipt["result"]["proposal_refs"][0]["creation_id"]
    version = trade_journal.list_versions(db, creation_id=ref, as_of=datetime.now(timezone.utc))[-1]
    assert version.market == "US" and version.workflow_origin == "PROGRAM_NOMINATION"
    assert version.evidence.price_basis == "completed_reference_adjusted"
    db.rollback()
    changed = move(db, version.creation_id, ProposalMove(expected_revision_id=version.revision_id,
        origin="AI_NOMINATION"))
    assert changed.workflow_origin == "AI_NOMINATION"
    assert proposal_retention.assess_retention(db, changed.proposal,
        as_of=datetime.now(timezone.utc)+timedelta(days=10))["status"] == "retained"


def test_scan_resumes_same_frozen_owner_without_repeating_completed_batch(db, monkeypatch):
    from app.jobs import us_watchlist_research as scan
    from app.utils.owner_checkpoint import validate_owner_state
    from copy import deepcopy
    calls, saved = [], []
    monkeypatch.setattr(scan, "ensure_watchlist_history", lambda db, **k: calls.append(k["symbols"]) or {"external_calls": 1})
    monkeypatch.setattr(scan.observation_research, "liquidity_screen", lambda *a, **k: {"status": "rejected"})
    payload = {"symbols": [f"S{i}" for i in range(23)], "basis_trade_date": str(BASIS),
        "history_bars": 400, "membership_hash": "fixed"}
    class Pause(Exception): pass
    def continuation(phase, state):
        if phase == "checkpoint":
            validate_owner_state(state, safe=True)
            saved.append(deepcopy(state))
            raise Pause()
    with pytest.raises(Pause):
        scan.scan_slice(db, payload, lambda **k: None, continuation={"continuation": continuation})
    result = scan.scan_slice(db, payload, lambda **k: None, continuation={"resume_state": saved[0]})
    assert result["processed_symbols"] == 23 and result["provider_calls"] == 3
    assert len(calls) == 3 and calls[-1] == ["S20", "S21", "S22"]


def test_owner_checkpoint_retries_sqlite_busy_without_replaying_provider(db, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.jobs.owner_continuation import owner_continuation_arguments
    from app.jobs.cooperative import JobStopToken, current_job_stop
    from app.utils.owner_checkpoint import OwnerWork
    job = JobRun(job_type="us.watchlist_observation", status="running", request_json="{}")
    db.add(job); db.commit()
    token = current_job_stop.set(JobStopToken(task_identity=("app.jobs.us_watchlist_research", "run_scan"), job_id=job.id))
    try:
        args = owner_continuation_arguments(db, "us_observation_batches")
        work = OwnerWork("us_observation_batches", {"contract": "fixture", "date": str(BASIS), "release": str(BASIS),
            "universe": [], "options": [], "budget": {"symbols": 0, "calls": 60, "runtime": 120, "attempts": 60}},
            [], context={"membership_hash": "empty"}, **args)
        commit = db.commit
        attempts = []
        def busy_once():
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("UPDATE job_run", {}, Exception("database is locked"))
            commit()
        monkeypatch.setattr(db, "commit", busy_once)
        work.notify("save")
        assert len(attempts) == 2
        assert json.loads(db.get(JobRun, job.id).result_json)["owner_continuation_v1"] == work.state
    finally:
        current_job_stop.reset(token)
