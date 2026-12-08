"""Flow repair resumes the fixed job through the original Map claims on file-backed WAL."""

from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import select

from app.db.models import (
    FixedResearchResult as Result,
    InstitutionalTradeDaily,
    JobRun,
    RawFetchResult,
    SourceRegistry,
    StockMaster,
    TaiwanPriceMapSnapshot as Map,
    TaiwanTechnicalInputRevision as Revision,
)
from app.jobs import scheduler, taiwan_price_map_snapshot_scheduler as producer, tw_fixed_research as fixed
from app.market import price_map_snapshot_repository as repository
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.tw_swing_screening import SwingScreenRequest, _read_institutional
from app.research import fixed_postclose, fixed_roster, observation_screening
from app.research.trade_proposal import canonical_json
from app.settings.store import save_setting_payload
from test_tw_price_map_busy_recovery import wal
from test_tw_price_map_screening import BASIS, NOW, payload, sessions


@pytest.mark.parametrize("case", ["all_stale", "lease", "producer_prior_basis", "unchanged_quality"])
def test_flow_resume_publishes_only_due_frames_and_keeps_old_report_until_qualified(wal, monkeypatch, case):
    symbol, key = "3105", (BASIS, "3105")
    dates = tuple(BASIS - timedelta(days=i) for i in reversed(range(5)))
    old_cutoff = NOW - timedelta(hours=2)
    now = NOW
    original = canonical_json(
        {"institutional": {"status": "unknown"}, "cutoff": old_cutoff.isoformat(), "status": "OBSERVED"}
    )
    old_summary = {
        "cutoff": old_cutoff.isoformat(),
        "invocation": "scheduled",
        "legacy_plan_review": False,
        "institutional_context": {"dates": list(map(str, dates)), "status": "unknown"},
    }
    params = get_technical_analysis_parameters()
    with wal() as db:
        roster = fixed_roster.Roster(stocks=(fixed_roster.FixedStock(stock_id=symbol),))
        save_setting_payload(
            db, fixed_roster.KEY, {"changes": [{"day": str(BASIS), "roster": roster.model_dump(mode="json")}]}
        )
        fixed._ensure_day(db, BASIS, roster, observation_screening.read_settings(db), old_cutoff)
        db.flush()
        db.add(StockMaster(stock_id=symbol, market="TPEX", instrument_type="stock", is_active=True))
        db.add(SourceRegistry(id=9, source_name="official fixture", source_type="official", category="market"))
        db.flush()
        for i, day in enumerate(dates):
            db.add(RawFetchResult(id=900 + i, source_id=9, fetched_at=now.astimezone(timezone.utc)))
            db.flush()
            db.add(
                InstitutionalTradeDaily(
                    stock_id=symbol,
                    source_id=9,
                    raw_result_id=900 + i,
                    trade_date=day,
                    investment_trust_net=0,
                    foreign_investor_net=-423378 if i == 1 else 0,
                    created_at=now.astimezone(timezone.utc),
                    updated_at=now.astimezone(timezone.utc),
                )
            )
        db.flush()
        generation = db.get(Revision, symbol)
        if generation:
            generation.generation = 16369
        else:
            db.add(Revision(stock_id=symbol, generation=16369))
        for frame in ("daily", "weekly", "monthly"):
            if frame == "weekly" and case == "all_stale":
                continue  # Canonical publication missing entirely.
            current = case == "unchanged_quality" or (case == "lease" and frame == "monthly")
            building = case == "lease" and frame == "weekly"
            status = "building" if building else "empty" if frame == "monthly" else "ready"
            db.add(
                Map(
                    stock_id=symbol,
                    timeframe=frame,
                    claim_token=frame,
                    input_revision=16369 if current else 16364,
                    corporate_revision="corp",
                    parameter_revision=params.revision,
                    methodology_version=producer.METHODOLOGY_VERSION,
                    basis_date=BASIS,
                    claimed_at=now.astimezone(timezone.utc),
                    published_at=old_cutoff.astimezone(timezone.utc),
                    status=status,
                    payload_json="{}",
                )
            )
        row = db.get(Result, key)
        row.status, row.result_json = "OBSERVED", original
        token = fixed._qualified_flow_token(db, key, dates, now)
        assert token
        old_summary["institutional_context"]["blocked_refresh"] = {
            "evidence_token": token,
            "input_token": "same",
            "reason_codes": ["SNAPSHOT_REVISION_STALE"],
        }
        row.summary_json = canonical_json(old_summary)
        job = fixed.jobs.create_job(db, job_type=fixed.JOB_TYPE, target=f"{BASIS}:{symbol}", request={})
        jid = job.id
        fixed.jobs.complete_job(db, jid, result={"status": "OBSERVED"})

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(fixed, "datetime", Clock)
    monkeypatch.setattr(fixed.jobs, "SessionLocal", wal)
    monkeypatch.setattr("app.db.session.SessionLocal", wal)
    monkeypatch.setattr(repository, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(producer, "read_price_map_external_revision", lambda: "corp")
    monkeypatch.setattr(producer, "read_price_map_dependency_fingerprint", lambda db, **kw: "new")
    if case == "producer_prior_basis":
        monkeypatch.setattr(
            "app.market.taiwan_rules.expected_daily_research_date",
            lambda *, now: BASIS - timedelta(days=1) if now == NOW else BASIS,
        )
    monkeypatch.setattr(
        scheduler, "_taiwan_swing_source_versions", lambda day, syms, **kw: dict.fromkeys(syms, "same")
    )
    monkeypatch.setattr(fixed, "_prepare", lambda **kw: pytest.fail("Unexpected historical/provider repair"))
    submitted = []
    monkeypatch.setattr(
        fixed.jobs, "_submit_requested_task", lambda task, j, args, r: submitted.append((task, j))
    )
    builds = []
    run_maps = producer.produce_taiwan_price_map_snapshots

    def build(**kw):
        frame = kw["timeframe"]
        builds.append(frame)
        return {**payload(zones=frame != "monthly", stock_id=symbol), "structure_timeframe": frame}

    def publish(**kw):
        nonlocal now
        assert kw["allow_historical_repair"] is False and kw["stock_ids"] == (symbol,)
        now += timedelta(seconds=1)
        return run_maps(**kw, builder=build, clock=lambda: now)

    monkeypatch.setattr(producer, "produce_taiwan_price_map_snapshots", publish)

    def evaluate(db, *, stock_id, basis, cutoff, historical, policy):
        assert not historical and cutoff == now
        flow = _read_institutional(
            db,
            SwingScreenRequest(stock_ids=(symbol,), as_of_trade_date=basis, requested_at=cutoff),
            symbol,
            dates,
        )
        assert flow.status == "qualified"
        blocked = case == "unchanged_quality"
        return {
            "status": "DATA_BLOCKED" if blocked else "NO_SETUP",
            "cutoff": cutoff.isoformat(),
            "institutional": flow.model_dump(mode="json"),
            "observations": [],
            "reason_codes": ["DAILY_TECHNICAL_NOT_USABLE"] if blocked else [],
        }

    monkeypatch.setattr(fixed_postclose, "evaluate", evaluate)

    def wake():
        return fixed.wake_after_institutional(wal, stock_ids=[symbol], trade_dates=[dates[1]], now=now)

    def run():
        task, job_id = submitted.pop()
        assert job_id == jid
        task(job_id)
        with wal() as db:
            job = db.get(JobRun, jid)
            assert job.status == "success", job.error_message
            return json.loads(job.result_json)

    assert wake() == 1
    receipt = run()
    if case in ("lease", "producer_prior_basis", "unchanged_quality"):
        assert receipt["reason"] == "FIXED_CONTEXT_REFRESH_INCOMPLETE"
        with wal() as db:
            row = db.get(Result, key)
            assert row.result_json == original and row.status == "OBSERVED"
            wait = json.loads(row.summary_json)["institutional_context"]["blocked_refresh"]
            expected_pending = {
                "lease": ["weekly"],
                "producer_prior_basis": ["daily", "weekly", "monthly"],
                "unchanged_quality": [],
            }
            assert wait["pending_map_frames"] == expected_pending[case]
        if case == "producer_prior_basis":
            assert builds == []
        assert wake() == 0
        if case == "unchanged_quality":
            assert builds == []
            return
        now += timedelta(minutes=6)
        assert wake() == 1
        receipt = run()
    assert receipt["status"] == "NO_SETUP"
    assert set(builds) == ({"daily", "weekly"} if case == "lease" else {"daily", "weekly", "monthly"})
    assert len(set(builds)) == len(builds)
    with wal() as db:
        row = db.get(Result, key)
        report = json.loads(row.result_json)
        assert row.status == "NO_SETUP" and report["cutoff"] == now.isoformat()
        assert (report["institutional"]["trust_net_shares"], report["institutional"]["foreign_net_shares"]) == (
            0,
            -423378,
        )
        monthly = db.get(Map, (symbol, "monthly"))
        assert monthly.status == "empty" and monthly.input_revision == 16369
        assert db.scalar(select(JobRun.id).where(JobRun.job_type == fixed.JOB_TYPE)) == jid
    assert wake() == 0 and submitted == []
