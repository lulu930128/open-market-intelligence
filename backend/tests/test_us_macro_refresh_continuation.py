from app.us_market import resource_refresh as us_resource_refresh
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.ai import agentic_execution, agentic_tools
from app.ai.ask import AiAskServerPolicy, ask
from app.ai.market_context import atlas_intelligence
from app.ai.schemas import AiAskRequest
from app.db.models import Base, FetchLog, MacroSeriesObservation
from app.us_market import fundamentals_store


SERIES = ["CPIAUCSL", "UNRATE", "FEDFUNDS"]


@pytest.fixture
def cold_fred(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "cold.db"))
    Base.metadata.create_all(engine)
    calls = []
    clock = datetime(2026, 12, 2, 14, 40, tzinfo=timezone.utc)
    monkeypatch.setattr(fundamentals_store, "utc_now", lambda: clock)
    monkeypatch.setattr(agentic_tools, "_now", lambda: clock)
    def observations(*, series_id, **kwargs):
        calls.append((series_id, "observations"))
        return {"observations": [{"date": "2026-10-01", "value": "5"}]}, "https://api.stlouisfed.org/fred/series/observations"
    def metadata(*, series_id, **kwargs):
        calls.append((series_id, "series"))
        return {"id": series_id, "title": series_id, "units": "Percent", "frequency": "Monthly",
                "observation_end": "2026-10-01", "last_updated": "2026-11-10 12:00:00-06"}
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_observations_payload", observations)
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_metadata", metadata)
    monkeypatch.setattr(us_resource_refresh, "_require_fred_api_key", lambda: "fixture")
    with Session(engine) as db:
        yield db, calls
    engine.dispose()


def test_registered_executor_budget_and_series_identity(cold_fred):
    db, calls = cold_fred
    plan = {"tool_plan": [{"tool": "us.refresh_macro_series", "args": {
        "series_id": sid, "provider": "fred", "observations": 3}} for sid in SERIES]}
    for budget, expected in ((1, []), (3, [(SERIES[0], "observations"), (SERIES[0], "series")])):
        runs, _ = agentic_execution.execute_tool_plan(db=db, plan=plan, budget={
            "max_calls": 3, "max_external_fetches": budget, "max_total_seconds": 30}, can_external_fetch=True)
        assert calls == expected, [(r.get("status"), r.get("error")) for r in runs]
    assert db.query(MacroSeriesObservation.series_id).all() == [(SERIES[0],)]
    for malformed in ({}, {"observations": 1, "series_id": ["CPI"]}, {"series_id": "bad/path", "observations": 1},
                      {"series_id": "UNRATE"}, {"series_id": "UNRATE", "observations": 241},
                      {"series_id": "UNRATE", "observations": False}, {"series_id": "UNRATE", "observations": "2"},
                      {"series_id": "UNRATE", "observations": 1, "provider": "another"}):
        with pytest.raises(ValueError, match="FRED"):
            agentic_execution._execute_tool(db, "us.refresh_macro_series", malformed)
    assert calls == [(SERIES[0], "observations"), (SERIES[0], "series")]


def test_historical_range_does_not_attest_a_newer_period(cold_fred, monkeypatch):
    db, _ = cold_fred
    latest = "2026-11-01"
    def metadata(**kwargs):
        return {"id": "CPIAUCSL", "observation_end": latest, "last_updated": "2026-11-12 12:00:00-06",
                "title": "CPI", "units": "Index 1982-1984=100", "frequency": "Monthly"}
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_metadata", metadata)
    us_resource_refresh.refresh_fred_macro_series(db, series_id="CPIAUCSL", latest_limit=1)
    data = agentic_tools.read_us_macro_context(db=db, series_id="CPIAUCSL", market_data_params={})["data"]
    assert not data["freshness"]["is_current"]
    assert data["freshness"]["basis"] == "provider_reports_newer_period"
    assert data["freshness"]["provider_latest_period"] == latest
    assert data["freshness_by_capability"]["macro.observations"]["status"] == "stale"
    assert not data["freshness_by_capability"]["macro.series"]["is_current"]
    def missing_metadata(**kwargs):
        raise ValueError("fixture: missing metadata")
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_metadata", missing_metadata)
    us_resource_refresh.refresh_fred_macro_series(db, series_id="CPIAUCSL", latest_limit=1)
    row = db.query(MacroSeriesObservation).one()
    assert (row.series_name, row.unit, row.frequency) == ("CPI", "Index 1982-1984=100", "Monthly")


def test_three_series_original_request_continues_from_cold_cache(cold_fred):
    db, calls = cold_fred
    required = ["macro.observations", "macro.series"]
    query = {"question": "美國目前 CPI、失業率與利率資料可用嗎？請列資料期間、最新數值。",
             "target": {"type": "us_macro", "market": "US"}, "selection": {"include": required, "required": required},
             "contract_version": "omi.decision.v4", "realtime_policy": "prefer_live", "refresh_if_missing": True}
    restricted = ask(db, AiAskRequest.model_validate({**query, "tool_budget": {"max_external_fetches": 1}}),
                     server_policy=AiAskServerPolicy(can_external_fetch=True))
    assert not calls
    assert not restricted["evidence"]["data"]["data.freshness"]["is_current"]
    assert restricted["continuation"]["fill_plan"]["actions"][0]["invoke"]["arguments"]["tool_budget"]["max_external_fetches"] == 1
    for count in (1, 2, 3):
        result = ask(db, AiAskRequest.model_validate(query), server_policy=AiAskServerPolicy(can_external_fetch=True))
        assert len(calls) == 2 * count, [(r.get("status"), r.get("error")) for r in result["execution"]["tool_runs"]]
        data = result["evidence"]["data"]["macro.series"]["by_series"]
        assert list(data) == SERIES
        assert sum(row["freshness"]["is_current"] for row in data.values()) == count
        selected_freshness = result["evidence"]["data"]["data.freshness"]
        assert selected_freshness["is_current"] is (count == len(SERIES))
        if count == len(SERIES):
            quality = result["evidence"]["quality"]
            assert "data.freshness" not in quality["blocked_required_capabilities"]
            assert quality["capabilities"]["data.freshness"]["facts_usable"]
        actions = result["continuation"]["fill_plan"]["actions"]
        if count < 3:
            query = actions[0]["invoke"]["arguments"]
            assert set(required) <= set(query["selection"]["include"])
            if count == 1:
                tampered = {**query, "market_data_params": {**query["market_data_params"], "macro_pending_series": ["CPIAUCSL"]}}
                with pytest.raises(ValueError, match="unknown or non-executable"):
                    ask(db, AiAskRequest.model_validate(tampered), server_policy=AiAskServerPolicy(can_external_fetch=True))
                assert len(calls) == 2
        else:
            assert not actions


def test_macro_continuation_preserves_explicit_official_calendar_query(cold_fred, monkeypatch):
    db, calls = cold_fred
    calendar = "macro.official_releases"
    filters = {"country": "US", "group": "gdp", "from": "2026-11-01", "to": "2026-11-30"}
    requests = []
    def calendar_page(path, query):
        assert path == "/api/v1/macro/calendar"
        requests.append(dict(query))
        return 200, {"contract_version": "1.2", "profile": "macro_v1", "data": [
                        {"id": "US_GDP_FIXTURE", "release_group": "gdp", "scheduled_at": "2026-11-20T13:30:00Z"}],
                     "coverage": {"status": "partial"}, "generated_at": "2026-12-02T14:00:00Z"}
    monkeypatch.setattr(atlas_intelligence, "shadow_enabled", lambda: True)
    monkeypatch.setattr(atlas_intelligence.atlas_endpoint, "request_json", calendar_page)
    payload = {"question": "美國 CPI、失業率與利率資料與官方發布日曆", "target": {"type": "us_macro", "market": "US"},
               "contract_version": "omi.decision.v4", "selection": {
                    "required": ["macro.observations", "macro.series"], "optional": [calendar],
                    "parameters": {calendar: filters}, "limits": {calendar: 2}},
               "output": "decision_with_evidence", "payload_level": "standard",
               "realtime_policy": "prefer_live", "refresh_if_missing": True}
    for expected_calls in (2, 4):
        result = ask(db, AiAskRequest.model_validate(payload), server_policy=AiAskServerPolicy(can_external_fetch=True))
        assert len(calls) == expected_calls
        assert requests[-1] == {**filters, "limit": 2}
        payload = result["continuation"]["fill_plan"]["actions"][0]["invoke"]["arguments"]
        assert payload["selection"]["parameters"][calendar] == filters
        assert payload["selection"]["limits"][calendar] == 2


def test_recent_cached_period_remains_readable_but_authorized_live_checks_latest(cold_fred, monkeypatch):
    db, calls = cold_fred
    sid = "UNRATE"
    clock = datetime(2026, 12, 2, 14, 40, tzinfo=timezone.utc)
    db.add(MacroSeriesObservation(series_id=sid, provider="fred", series_name="Unemployment Rate", unit="Percent",
                                  frequency="Monthly", observation_date=date(2026, 11, 1), value=5, fetched_at=clock))
    db.commit()
    def observations(**kwargs):
        calls.append((sid, "observations"))
        return {"observations": [{"date": "2026-11-01", "value": "4.1"}]}, "https://api.stlouisfed.org/fred/series/observations"
    def metadata(**kwargs):
        calls.append((sid, "series"))
        return {"id":sid, "title":"UNRATE", "units":"Percent", "frequency":"Monthly",
                "observation_end":"2026-11-01", "last_updated":"2026-11-12 12:00:00-06"}
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_observations_payload", observations)
    monkeypatch.setattr(us_resource_refresh, "fetch_fred_series_metadata", metadata)
    base = {"question": "UNRATE 最近一期", "contract_version": "omi.decision.v4", "output": "decision_with_evidence",
            "target": {"type": "us_macro", "id": sid, "market":"US"}, "selection": {"include":["macro.observations"]}}
    def run(policy, refresh):
        return ask(db, AiAskRequest.model_validate({**base, "realtime_policy": policy, "refresh_if_missing": refresh}),
                   server_policy=AiAskServerPolicy(can_external_fetch=True))
    cached = run("cache_only", False)
    assert cached["evidence"]["quality"]["capabilities"]["macro.observations"]["facts_usable"]
    assert cached["evidence"]["data"]["macro.observations"][-1]["value"] == 5
    run("prefer_live", False)
    assert calls == []
    live = run("prefer_live", True)
    assert calls == [(sid, "observations"), (sid, "series")]
    assert live["evidence"]["data"]["macro.observations"][-1]["value"] == 4.1
    run("prefer_live", True)
    assert len(calls) == 2
    receipt = db.query(FetchLog).filter_by(job_name="fred.series:UNRATE").one()
    receipt.ended_at = clock - timedelta(days=1)
    db.commit()
    run("prefer_live", True)
    assert len(calls) == 4
