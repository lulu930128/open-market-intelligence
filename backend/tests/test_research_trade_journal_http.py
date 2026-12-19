"""F05 HTTP source acceptance: in-process ASGI and isolated SQLite only."""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
import json
from types import SimpleNamespace
from urllib.parse import urlencode

from fastapi import FastAPI
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.models import MarketDailyPrice, MarketDailyPriceLineage, MarketDailyPriceRevision, RawFetchResult, SourceRegistry, StockMaster
from app.db.session import get_db
from app.research import trade_journal_http_service as service
from app.research.trade_journal import proposal_versions
from app.routers.research_trade_journal import router
from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
from test_research_trade_journal import (
    AS_OF, DATES, DECISION, UTC, bar, costs, engine, evidence, path, strategy,
)


PREFIX = "/api/research/trade-proposals"


class OfflineClient:
    def __init__(self, app):
        self.app = app

    def request(self, method, url, *, body=None, params=None):
        messages = []

        async def run():
            async def receive():
                return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b"",
                        "more_body": False}

            async def send(message):
                messages.append(message)

            await self.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                            "method": method, "scheme": "http", "path": url, "raw_path": url.encode(),
                            "query_string": urlencode(params or {}).encode(),
                            "headers": [(b"content-type", b"application/json")], "client": ("offline", 1),
                            "server": ("offline", 80)}, receive, send)

        asyncio.run(run())
        return SimpleNamespace(status_code=messages[0]["status"],
                               headers=dict(messages[0]["headers"]),
                               body=json.loads(b"".join(item.get("body", b"") for item in messages[1:])))

    def post(self, url, body):
        return self.request("POST", url, body=body)

    def get(self, url, **params):
        return self.request("GET", url, params=params)


@pytest.fixture
def api(engine, monkeypatch):
    StockMaster.__table__.create(engine, checkfirst=True)
    state = {"now": DECISION, "readonly": False}
    monkeypatch.setattr(service, "utc_now", lambda: state["now"])
    app = FastAPI()
    app.include_router(router, prefix=PREFIX)
    statements = []

    def get_fixture_db():
        with Session(engine) as db:
            if state["readonly"]:
                db.execute(text("PRAGMA query_only=ON"))
            yield db

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    app.dependency_overrides[get_db] = get_fixture_db
    event.listen(engine, "before_cursor_execute", capture)
    yield OfflineClient(app), state, statements
    event.remove(engine, "before_cursor_execute", capture)


def creation_body(price_basis="unadjusted:v1", **changes):
    ev = evidence().model_dump(mode="json")
    ev["price_basis"] = price_basis
    result = dict(symbol="2330", evidence=ev, strategy=strategy().model_dump(mode="json"),
                  costs=costs().model_dump(mode="json"), change_reason="Initial HTTP research")
    result.update(changes)
    return result


def create(api, **changes):
    response = api[0].post(PREFIX, creation_body(**changes))
    assert response.status_code == 201, response.body
    return response.body["proposal"]


def test_outcome_7_20_legacy_hash_ambiguity_unfilled_and_cutoff(api, engine):
    import inspect as python_inspect
    import pydantic
    from pydantic import Field
    from app.research import trade_journal
    from app.research.trade_proposal import content_hash
    from app.watchlists.radar_outcome_v2_service import trading_dates_after

    client, clock, statements = api
    assert "exclude_if" in python_inspect.signature(Field).parameters, pydantic.__version__
    legacy = create(api)
    with Session(engine) as db:
        legacy_row = db.execute(select(proposal_versions).where(
            proposal_versions.c.revision_id == legacy["revision_id"])).one()
        assert "outcome_horizon_sessions" not in json.loads(legacy_row.payload_json)
        decoded = trade_journal._decode(legacy_row)
        assert content_hash(decoded.model_dump(mode="json")) == legacy_row.payload_hash
        assert decoded.outcome_horizon_sessions is None
    saved20 = create(api, horizon_sessions=20, costs={"version": "unknown-cost"})
    saved7 = create(api, horizon_sessions=7,
        strategy=strategy(entry_rule="at_or_above", entry_price=105).model_dump(mode="json"))
    assert saved20["outcome_horizon_sessions"] == 20 and saved7["outcome_horizon_sessions"] == 7
    assert len(saved20["planned_trade_dates"]) == 20
    assert saved20["planned_trade_dates"] == [d.isoformat() for d in trading_dates_after(DECISION.date(), 20)]
    assert (datetime.fromisoformat(saved20["planned_trade_dates"][-1]).date() - DECISION.date()).days > 20
    dates20 = tuple(datetime.fromisoformat(day).date() for day in saved20["planned_trade_dates"])
    cutoff = datetime.combine(dates20[-1], time(10), UTC)
    clock.update(now=cutoff + timedelta(days=2), readonly=True)
    statements.clear()
    assert client.get(f"{PREFIX}/{legacy['creation_id']}").body["proposal"] == legacy
    assert len(client.get(f"{PREFIX}/{legacy['creation_id']}").body["proposal"]["planned_trade_dates"]) == 15
    bars = [bar(day) for day in dates20]

    def outcome(proposal, horizon=None, supplied=None, as_of=cutoff):
        body = {"decision_at": DECISION.isoformat(), "outcome_as_of": as_of.isoformat(),
                "bars": [item.model_dump(mode="json") for item in (bars if supplied is None else supplied)]}
        if horizon is not None:
            body["horizon_sessions"] = horizon
        response = client.post(f"{PREFIX}/{proposal['creation_id']}/paper-outcome", body)
        assert response.status_code == 200, response.body
        return response.body

    for saved in (legacy, saved20):
        assert [o["horizon_sessions"] for o in outcome(saved)["evaluation"]["outcomes"]] == [10, 15]
    unfilled = outcome(saved7, 7)
    assert unfilled["status"] == "unfilled"
    assert len(unfilled["evaluation"]["outcomes"][0]["expected_trade_dates"]) == 7
    ordinary = outcome(saved20, 20)
    assessed = ordinary["evaluation"]["outcomes"][0]
    assert ordinary["status"] == "insufficient_evidence" and "cost_unknown" in ordinary["insufficient_evidence"]
    assert assessed["coverage"] == "complete" and assessed["path_metrics"]["observed_sessions"] == 20
    assert assessed["paper"]["trade_r"] is not None and assessed["paper"]["net_trade_r"] is None
    assert ordinary["setup_evaluation"]["target_scenarios"][0]["gross_rr"] == "2"
    assert assessed["bar_receipts"][0]["source_available_at"] and assessed["bar_receipts"][0]["received_at"]
    ambiguous_bars = list(bars)
    ambiguous_bars[1] = bar(dates20[1], high_price=112, low_price=94)
    ambiguous = outcome(saved20, 20, ambiguous_bars)
    assert ambiguous["status"] == "ambiguous" and ambiguous["evaluation"]["outcomes"][0]["paper"]["trade_r"] is None
    limited = outcome(saved20, 20, bars, datetime.combine(dates20[6], time(10), UTC))
    assert limited["status"] == "insufficient_evidence"
    assert limited["evaluation"]["outcomes"][0]["path_metrics"]["observed_sessions"] == 7
    assert len(limited["evaluation"]["outcomes"][0]["missing_trade_dates"]) == 13
    late = list(bars)
    late[0] = bar(dates20[0], received_at=cutoff + timedelta(days=1))
    assert outcome(saved20, 20, late)["evaluation"]["outcomes"][0]["path_metrics"] == {}
    insufficient_calendar = outcome(legacy, 20)
    assert "frozen_calendar_insufficient:15/20" in insufficient_calendar["insufficient_evidence"]
    assert insufficient_calendar["evaluation"]["outcomes"][0]["horizon_end_trade_date"] is None
    assert insufficient_calendar["evaluation"]["outcomes"][0]["paper"]["state"] != "expired"
    replay = client.post(f"{PREFIX}/{saved20['creation_id']}/paper-outcome", ordinary["replay_request"])
    assert replay.body["evaluation"] == ordinary["evaluation"]
    with Session(engine) as db:
        assert db.execute(select(proposal_versions.c.payload_json, proposal_versions.c.payload_hash).where(
            proposal_versions.c.revision_id == legacy["revision_id"])).one() == (legacy_row.payload_json, legacy_row.payload_hash)
    assert_read_only(statements)


def test_research_candidate_list_latest_revision_pagination_and_read_only(api):
    client, clock, statements = api
    first = create(api)
    clock["now"] += timedelta(seconds=1)
    second = create(api, symbol="6147")
    clock["now"] += timedelta(seconds=1)
    revised = client.post(f"{PREFIX}/{first['creation_id']}/revisions", revision_body(first))
    assert revised.status_code == 201, revised.body
    clock["readonly"] = True
    statements.clear()
    page = client.get(PREFIX, limit=1, offset=0)
    assert page.status_code == 200, page.body
    assert page.body["has_more"] and len(page.body["items"]) == 1
    assert page.body["items"][0]["proposal"]["revision_id"] == revised.body["proposal"]["revision_id"]
    assert page.body["items"][0]["setup_evaluation"] == revised.body["setup_evaluation"]
    tail = client.get(PREFIX, limit=1, offset=1)
    assert not tail.body["has_more"] and tail.body["items"][0]["proposal"]["creation_id"] == second["creation_id"]
    assert client.get(PREFIX, limit=1, offset=2).body["items"] == []
    assert_read_only(statements)


def test_fixed_stock_groups_page_roster_before_heads_and_preserve_empty_status(api, engine):
    from app.db.models import AppSetting, FixedResearchResult, FixedResearchSession
    from app.market.trading_calendar import latest_completed_taiwan_session_date
    from app.research import fixed_roster, trade_journal
    from app.research.screening_contract import RightTrendEvidence, ScreeningSignal
    from app.research.trade_proposal import ObservationStrategy

    client, clock, statements = api
    basis = latest_completed_taiwan_session_date(clock["now"])
    members = ["2330", "2454", "3105", "2327", "8046"]
    for model in (AppSetting, StockMaster, FixedResearchSession, FixedResearchResult):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        roster = fixed_roster.Roster(stocks=[{"stock_id": code, "enabled": code != "2454"} for code in members])
        db.add(AppSetting(setting_key=fixed_roster.KEY, value_json=json.dumps({"changes": [
            {"day": str(basis), "roster": roster.model_dump(mode="json")}]})))
        db.add(StockMaster(stock_id="3105", stock_name="穩懋"))
        db.add(FixedResearchSession(basis=basis, enabled_json="[]", policy_json="{}", roster_revision="r", policy_revision="p"))
        db.flush()
        for symbol, status in (("3105", "DATA_BLOCKED"), ("8046", "NO_SETUP")):
            db.add(FixedResearchResult(basis=basis, stock_id=symbol, position=1, status=status,
                summary_json=json.dumps({"cutoff": clock["now"].isoformat(), "reason_codes": ["fixture"]}),
                result_json="{}"))
        # Two separate earlier right events; the later revision of event-x supersedes its first state.
        day = basis - timedelta(days=1)
        for key, eid in (("old-x", "x"), ("last-x", "x"), ("only-y", "y")):
            signal = ScreeningSignal(family="trend", research_category="RIGHT_LONG", direction=1,
                settings_revision="frozen", event_id=eid, state="near_trigger", label=eid,
                basis_date=day, anchor_start=day, anchor_end=day, rank_value=1, metrics={"entry_mode": "breakout"},
                reason_codes=(), counter_evidence=(), right_trend=RightTrendEvidence(phase="NEAR_TRIGGER",
                    proximity_status="valid", proximity_fraction=0.1, lower=90, upper=110, trigger=110,
                    range_start=day, range_end=day, range_method="prior_window", fibonacci={"status": "data_unknown"}))
            trade_journal.create_observation(db, symbol="2330", creation_id=key, now=clock["now"],
                evidence=evidence().model_copy(update={"as_of_trade_date": day}),
                strategy=ObservationStrategy(direction=1, screening=signal, thesis=key))
            clock["now"] += timedelta(seconds=1)
        # A newer basis wins even when an old near-trigger was recorded later.
        trade_journal.create_observation(db, symbol="2330", creation_id="current-study",
            now=clock["now"] - timedelta(seconds=2), evidence=evidence().model_copy(update={"as_of_trade_date": basis}),
            strategy=ObservationStrategy(direction=0, thesis="Current research", screening=ScreeningSignal(
                family="range", research_category="CONSOLIDATION_UNDECIDED", direction=0, settings_revision="frozen",
                event_id="current", state="watching", label="current", basis_date=basis, anchor_start=basis,
                anchor_end=basis, rank_value=0, metrics={}, reason_codes=(), counter_evidence=())))
        db.commit()
    create(api, symbol="2454")
    create(api, symbol="9999")
    clock["readonly"] = True
    statements.clear()
    params = {"view": "stock_grouped_summary", "watchlist": "fixed", "latest_events": "true"}
    first = client.get(PREFIX, **params, limit=2).body
    assert first["watchlist"] == "fixed" and first["has_more"]
    matching, blocked = first["items"]
    assert matching["symbol"] == "2330" and "empty_reason" not in matching
    assert [s["creation_id"] for s in matching["scenarios"]] == ["current-study", "only-y", "last-x"]
    assert (blocked["symbol"], blocked["stock_name"], blocked["empty_reason"]) == ("3105", "穩懋", "data_blocked")
    assert (blocked["fixed_basis"], blocked["fixed_status"], blocked["fixed_reason_codes"]) == (str(basis), "DATA_BLOCKED", ["fixture"])
    last = client.get(PREFIX, **params, offset=2, limit=2, as_of=first["as_of"]).body
    assert not last["has_more"]
    assert [(g["symbol"], g["empty_reason"]) for g in last["items"]] == [
        ("2327", "no_saved_research"), ("8046", "no_matching_scenarios")]
    filtered = client.get(PREFIX, **params, direction="short").body["items"]
    assert [g["symbol"] for g in filtered] == ["2330", "3105", "2327", "8046"]
    assert filtered[0]["empty_reason"] == "no_matching_scenarios"
    initial = client.get(PREFIX, **params, as_of=DECISION.isoformat()).body["items"]
    assert [item["creation_id"] for item in initial[0]["scenarios"]] == ["old-x"]
    earlier = client.get(PREFIX, **params, as_of=(DECISION - timedelta(seconds=1)).isoformat()).body["items"]
    assert earlier[1]["empty_reason"] == "no_saved_research" and "fixed_status" not in earlier[1]
    assert client.get(PREFIX, **params, market="US").body["items"] == []
    assert client.get(PREFIX, **params, offset=4).body["items"] == []
    ordinary = client.get(PREFIX, view="stock_grouped_summary", latest_events="true").body
    assert "watchlist" not in ordinary
    assert {g["symbol"] for g in ordinary["items"]} == {"2330", "2454", "9999"}
    assert [s["creation_id"] for g in ordinary["items"] if g["symbol"] == "2330" for s in g["scenarios"]] == ["current-study"]
    assert client.get(PREFIX, view="summary", watchlist="fixed").status_code == 422
    assert_read_only(statements)


def test_pinned_fixed_groups_keep_unknown_cutoff_private_on_later_pages(api, engine):
    from app.db.models import AppSetting, FixedResearchResult, FixedResearchSession
    from app.market.trading_calendar import latest_completed_taiwan_session_date

    client, clock, statements = api
    basis = latest_completed_taiwan_session_date(clock["now"])
    for model in (AppSetting, StockMaster, FixedResearchSession, FixedResearchResult):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        db.add(FixedResearchSession(basis=basis, enabled_json="[]", policy_json="{}", roster_revision="r", policy_revision="p"))
        db.flush()
        for symbol, cutoff in (("2327", None), ("2408", (clock["now"] + timedelta(days=1)).isoformat())):
            db.add(FixedResearchResult(basis=basis, stock_id=symbol, position=1, status="DATA_BLOCKED",
                summary_json=json.dumps({"cutoff": cutoff, "reason_codes": ["PRIVATE_LATER_OUTCOME"]}), result_json="{}"))
        db.commit()
    clock["readonly"] = True
    statements.clear()
    params = {"view": "stock_grouped_summary", "watchlist": "fixed"}
    first = client.get(PREFIX, **params, limit=1).body
    page = client.get(PREFIX, **params, offset=1, limit=2, as_of=first["as_of"]).body
    assert [(row["symbol"], row["empty_reason"]) for row in page["items"]] == [
        ("2327", "research_state_unknown"), ("2408", "no_saved_research")]
    assert all(not {"fixed_basis", "fixed_status", "fixed_reason_codes"}.intersection(row) for row in page["items"])
    assert_read_only(statements)


def test_stock_grouped_summary_pages_full_groups_and_keeps_existing_views(api, engine, monkeypatch):
    from app.research import trade_journal as journal
    from app.research.screening_contract import ScreeningSignal
    from app.research.trade_proposal import ObservationStrategy

    client, clock, statements = api
    basis = evidence().as_of_trade_date
    prefix = "research.proposal_list."

    def observation(db, key, *, symbol="TEST", market="TW", family="range", side=0,
                    category="CONSOLIDATION_UNDECIDED", event_id=None, old=False):
        now = clock["now"]
        day = basis - timedelta(days=int(old))
        signal = None if market == "US" else ScreeningSignal(
            family=family, research_category=category, direction=side, settings_revision="fixture",
            event_id=event_id or key, state="watching", label=key, basis_date=day,
            anchor_start=day, anchor_end=day, rank_value=0, metrics={}, reason_codes=(), counter_evidence=(),
            event_subtype="accumulation_launch" if family == "volume" else None,
        )
        return journal.create_observation(
            db, symbol=symbol, market=market, creation_id=key, now=now,
            evidence=evidence().model_copy(update={"market": market, "as_of_trade_date": day}),
            strategy=ObservationStrategy(version="us.research.observation.v1" if market == "US" else "tw.research.observation.v2",
                                         direction=side, screening=signal, thesis=key),
        )

    with Session(engine) as db:
        observation(db, "older-long", side=1, category="CONSOLIDATION_LONG", event_id="range", old=True)
        for idx in range(64):
            observation(db, f"neutral-{idx:02d}")
        observation(db, "right-short", family="trend", side=-1, category="RIGHT_SHORT")
        observation(db, "left-long", family="reversal", side=1, category="LEFT_LONG")
        observation(db, "accumulation", family="volume", category=None)
        observation(db, "us-test", market="US", side=1)
        observation(db, "other", symbol="OTHER")
        removed = observation(db, "removed")
        clock["now"] += timedelta(seconds=1)
        observation(db, "newer-neutral", event_id="range")
        journal.move_proposal(db, creation_id="left-long", expected_revision_id=journal.list_versions(
            db, creation_id="left-long", as_of=clock["now"],
        )[0].revision_id, origin="AI_NOMINATION", now=clock["now"])
        journal.delete_proposal(db, creation_id=removed.creation_id, expected_revision_id=removed.revision_id,
                                now=clock["now"])
        db.commit()

    clock["readonly"] = True
    statements.clear()
    decoded = []
    original_decode = journal._decode

    def decode(row):
        decoded.append(row.creation_id)
        return original_decode(row)

    monkeypatch.setattr(journal, "_decode", decode)

    def page(**params):
        response = client.get(PREFIX, view="stock_grouped_summary", **params)
        timing = response.headers[b"server-timing"].decode()
        assert all(f"{name};dur=" in timing for name in ("pre", "heads", "heads_cpu", "quotes", "maps", "frozen", "projection"))
        assert response.status_code == 200, response.body
        assert response.body["projection"] == prefix + "stock_grouped_summary.v1"
        assert response.body["evidence_included"] is response.body["execution_ready"] is False
        return response.body

    first = page(limit=1, offset=0, latest_events="true")
    (group,) = first["items"]
    assert (group["market"], group["symbol"], first["has_more"]) == ("TW", "TEST", True)
    scenarios = group["scenarios"]
    ids = [item["creation_id"] for item in scenarios]
    assert len(ids) == len(set(ids)) == 68
    assert set(ids) == {"newer-neutral", "right-short", "left-long", "accumulation"} | {f"neutral-{n:02d}" for n in range(64)}
    assert decoded == []
    assert all("payload_json" not in sql for sql in statements)
    queries = [sql for sql in statements if sql.lstrip().lower().startswith(("select", "with"))]
    assert len(queries) == 2 and "stock_master" in queries[1]  # one quote lookup for all 68 scenarios

    second = page(limit=1, offset=1, latest_events="true")
    third = page(limit=1, offset=2, latest_events="true")
    assert second["has_more"] and not third["has_more"]
    assert [(p["items"][0]["market"], p["items"][0]["symbol"]) for p in (second, third)] == [("TW", "OTHER"), ("US", "TEST")]
    empty = page(limit=1, offset=3, latest_events="true")
    assert empty["items"] == [] and not empty["has_more"]
    assert page(direction="long", market="TW", latest_events="true")["items"][0]["scenarios"][0]["creation_id"] == "left-long"
    assert page(research_category="CONSOLIDATION_LONG", market="TW", latest_events="true")["items"] == []
    assert page(research_category="CONSOLIDATION_LONG", market="TW", latest_events="false")["items"][0]["scenarios"][0]["creation_id"] == "older-long"
    assert page(origin="OMI_SCREEN", research_category="LEFT_LONG")["items"] == []
    assert page(origin="AI_NOMINATION", research_category="LEFT_LONG")["items"][0]["scenarios"][0]["revision"] == 2
    assert page(event_subtype="accumulation_launch")["items"][0]["scenarios"][0]["creation_id"] == "accumulation"
    assert page(event_subtype="volume_anomaly")["items"] == []
    summary = client.get(PREFIX, view="summary", market="TW", limit=100, latest_events="true").body
    assert summary["projection"] == prefix + "summary.v1"
    assert [item for item in summary["items"] if item["symbol"] == "TEST"] == [dict(row, research_summary=None) for row in scenarios]
    assert "proposal" in client.get(PREFIX, view="full").body["items"][0]
    assert client.get(f"{PREFIX}/ai", view="summary").body["projection"] == prefix + "summary.v1"
    assert client.get(f"{PREFIX}/ai", view="stock_grouped_summary").status_code == 422
    assert_read_only(statements)


@pytest.mark.parametrize("market", ["TW", "US"])
@pytest.mark.parametrize("latest", ["true", "false"])
def test_backfill_cannot_displace_current_research_before_pagination(api, engine, market, latest):
    from app.research import trade_journal as journal
    from app.research.screening_contract import ScreeningSignal
    from app.research.trade_proposal import ObservationStrategy

    client, clock, statements = api
    today = evidence().as_of_trade_date
    with Session(engine) as db:
        for symbol, days in (("1111", 0), ("2222", 0), ("3333", 1)):
            clock["now"] += timedelta(seconds=1)
            basis = today - timedelta(days=days)
            signal = None if market == "US" else ScreeningSignal(
                family="range", research_category="CONSOLIDATION_LONG", direction=1,
                settings_revision="fixture", event_id=symbol, state="watching", label=symbol,
                basis_date=basis, anchor_start=basis, anchor_end=basis, rank_value=0,
                metrics={}, reason_codes=(), counter_evidence=(),
            )
            journal.create_observation(
                db, symbol=symbol, market=market, creation_id=symbol, now=clock["now"],
                evidence=evidence().model_copy(update={"market": market, "as_of_trade_date": basis}),
                strategy=ObservationStrategy(
                    version="us.research.observation.v1" if market == "US" else "tw.research.observation.v2",
                    direction=1, screening=signal, thesis="frozen"),
            )
        db.commit()

    clock["readonly"] = True
    statements.clear()
    for offset, expected in enumerate(("2222", "1111", "3333")):
        params = dict(market=market, origin="OMI_SCREEN", latest_events=latest, limit=1, offset=offset)
        summary = client.get(PREFIX + "/ai", **params).body
        full = client.get(PREFIX + "/ai", view="full", **params).body
        grouped = client.get(PREFIX, view="stock_grouped_summary", **params).body
        assert summary["items"][0]["symbol"] == expected
        assert full["items"][0]["proposal"]["symbol"] == expected
        assert grouped["items"][0]["symbol"] == expected
        assert summary["has_more"] == grouped["has_more"] == (offset < 2)
        assert not summary["execution_ready"]
    assert_read_only(statements)


def test_grouped_pagination_keeps_snapshot_after_another_stock_arrives(api):
    client, clock, _ = api
    first_stock = create(api, symbol="2330")
    clock["now"] += timedelta(seconds=1)
    second_stock = create(api, symbol="2317")
    grouped = {"view": "stock_grouped_summary", "limit": 1}
    first = client.get(PREFIX, **grouped).body
    assert first["items"][0]["scenarios"][0]["creation_id"] == second_stock["creation_id"]
    clock["now"] += timedelta(seconds=1)
    create(api, symbol="2454")
    tail = client.get(PREFIX, **grouped, offset=1, as_of=first["as_of"]).body
    assert tail["as_of"] == first["as_of"] and not tail["has_more"]
    assert tail["items"][0]["scenarios"][0]["creation_id"] == first_stock["creation_id"]
    refreshed = client.get(PREFIX, **grouped).body
    assert refreshed["items"][0]["symbol"] == "2454"


def test_grouped_origin_filter_respects_frozen_fallback_and_workflow_override(api):
    client, clock, _ = api
    frozen = creation_body()["evidence"]
    frozen["items"].append({
        **frozen["items"][0],
        "source_ref": "research.stock_nomination.v1",
        "snapshot_json": json.dumps({"request": {"nomination_origin": "AI_NOMINATION"}}),
    })
    first = create(api, evidence=frozen)
    second = create(api, evidence=frozen, workflow_origin="OMI_SCREEN")
    clock["readonly"] = True
    for origin, expected in (("AI_NOMINATION", first), ("OMI_SCREEN", second)):
        params = dict(origin=origin, market="TW", latest_events="true")
        summary = client.get(PREFIX, view="summary", **params).body["items"]
        grouped = client.get(PREFIX, view="stock_grouped_summary", **params).body["items"]
        assert [dict(row, research_summary=None) for row in grouped[0]["scenarios"]] == summary
        assert [item["revision_id"] for item in summary] == [expected["revision_id"]]


def test_research_monitor_states_current_quote_rr_revision_and_read_only(api, engine, monkeypatch):
    from decimal import Decimal
    from app.research import proposal_monitor as monitor
    from app.market import public_quote_platform as quotes
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_trade_eligibility import (
        EligibilityEvidence, EligibilityEvent, EvidenceStamp, EventCoverage, EventRiskPolicy, RegulationEvidence,
    )
    from app.market_data.contracts import TradeObservationState

    client, clock, statements = api
    original = create(api, strategy=strategy(mode="confirmed", entry_rule="at_or_below").model_dump(mode="json"))
    day = datetime.fromisoformat(original["planned_trade_dates"][0]).date()
    clock["now"] = datetime.combine(day, time(10), TAIWAN_TZ)
    monkeypatch.setattr(monitor, "utc_now", lambda: clock["now"])
    active = {"price": "101", "trade": TradeObservationState.TRADE_OBSERVED, "day": day,
              "freshness": "current", "confirmation": False, "daily_calls": 0, "events": True,
              "coverage_until": original["planned_trade_dates"][-1], "regulation": False, "suspension": False}
    quote_at = clock["now"] - timedelta(seconds=1)

    def read_quote(db, *, stock_id, requested_at):
        quote = SimpleNamespace(instrument=SimpleNamespace(symbol=stock_id, venue="TWSE", model_dump=lambda **_: {"symbol": stock_id, "venue": "TWSE"}),
            trade_date=active["day"], trade_state=active["trade"], last_trade_price=Decimal(active["price"]),
            lineage=SimpleNamespace(source="fixture_actual_trade", event_at=quote_at,
                received_at=quote_at, fetched_at=quote_at, content_hash="quote-" + active["price"], observation_id="quote-v1"))
        return SimpleNamespace(resolved=SimpleNamespace(quote=quote, health=SimpleNamespace(facts_usable=True)),
                               requirement=SimpleNamespace(freshness=SimpleNamespace(max_age_seconds=30)))

    def project_quote(result):
        quote = result.resolved.quote
        return {"actual_trade_occurred": quote.trade_state is TradeObservationState.TRADE_OBSERVED,
            "last_trade_is_current_session": quote.trade_date == day, "trade_date": quote.trade_date,
            "quote_time": quote_at, "received_at": quote_at, "fetched_at": quote_at,
            "freshness": {"status": active["freshness"], "age_seconds": int((clock["now"] - quote_at).total_seconds())},
            "session_phase": "regular", "source": "fixture_actual_trade", "provider": "fixture"}

    def read_eligibility(request, db):
        stamp = EvidenceStamp(source="fixture_current", as_of=day, available_at=quote_at, status="current")
        return EligibilityEvidence(stock_id=request.stock_id, market=request.market,
            regulation=RegulationEvidence(evidence=stamp, disposition_active=active["regulation"]),
            events=(EligibilityEvent(event_type="suspension", start_date=day, end_date=day,
                evidence=stamp),) if active["suspension"] else (),
            event_coverage=EventCoverage(status="complete" if active["events"] else "partial", date_from=day,
                date_to=datetime.fromisoformat(active["coverage_until"]).date(),
                covered_event_types=tuple(k for k in EventRiskPolicy.model_fields if k not in {"version", "other"}),
                sources=(stamp,)))

    def read_daily(db, *, request):
        active["daily_calls"] += 1
        assert request.mode == "confirmed" and request.stock_ids == ("2330",)
        return SimpleNamespace(request=request, coverage=SimpleNamespace(complete=active["confirmation"] is not None),
            candidates=(SimpleNamespace(direction="long", mode="confirmed", stage="research_qualified"),)
                if active["confirmation"] else (), assessments=())

    monkeypatch.setattr(quotes, "read_taiwan_public_last_trade_quote", read_quote)
    monkeypatch.setattr(quotes, "project_taiwan_public_last_trade_quote", project_quote)
    monkeypatch.setattr(monitor, "read_tw_trade_eligibility_evidence", read_eligibility)
    monkeypatch.setattr(monitor, "build_tw_swing_screening_snapshot", read_daily)
    clock["readonly"] = True
    statements.clear()

    def observe():
        response = client.get(f"{PREFIX}/{original['creation_id']}/monitor")
        assert response.status_code == 200, response.body
        assert response.body["execution_ready"] is False
        return response.body

    assert observe()["status"] == "WAITING_PRICE"
    active["price"] = "99"
    assert observe()["status"] == "WAITING_CONFIRMATION"
    active["confirmation"] = None
    assert observe()["status"] == "DATA_UNKNOWN"
    active["confirmation"] = True
    ready = observe()
    assert ready["status"] == "REVIEWABLE" and ready["confirmation"] == "TRUE"
    assert Decimal(ready["setup_evaluation"]["gross_risk"]) == 4000  # Current 99 vs frozen entry 100.
    assert ready["eligibility"]["funding_sufficient"] == "unknown"  # Research, not broker readiness.
    clock["now"] += timedelta(seconds=1)
    assert observe()["observation_id"] == ready["observation_id"]
    active["trade"] = TradeObservationState.INDICATIVE_OBSERVED
    assert observe()["status"] == "DATA_UNKNOWN"
    active["trade"] = TradeObservationState.TRADE_OBSERVED
    active["day"] = day - timedelta(days=1)
    assert observe()["status"] == "DATA_UNKNOWN"
    active["day"], active["freshness"] = day, "stale"
    assert observe()["status"] == "DATA_UNKNOWN"
    active["freshness"], active["events"] = "current", False
    partial = observe()
    assert partial["status"] == "REVIEWABLE"
    assert partial["eligibility"]["event_coverage_complete"] is False
    assert partial["eligibility"]["broker_execution_eligible"] == "unknown"
    assert "EVENT_COVERAGE_INCOMPLETE" in partial["reason_codes"]
    active["regulation"] = None
    unknown_regulation = observe()
    assert unknown_regulation["status"] == "REVIEWABLE"
    assert unknown_regulation["eligibility"]["regulation_eligible"] == "unknown"
    assert "REGULATION_UNKNOWN" in unknown_regulation["reason_codes"]
    active["regulation"] = True
    assert observe()["status"] == "INVALIDATED"  # Known disposition remains a blocker.
    active["regulation"], active["suspension"] = False, True
    assert observe()["status"] == "INVALIDATED"  # Known suspension remains a blocker.
    active["suspension"] = False
    active["events"], active["price"] = True, "94"
    assert observe()["status"] == "INVALIDATED"
    assert_read_only(statements)
    clock["readonly"] = False
    engine.dispose()  # Drop the fixture connection carrying PRAGMA query_only=ON.
    revised = client.post(f"{PREFIX}/{original['creation_id']}/revisions", {
        "expected_revision_id": original["revision_id"], "strategy": {
            **original["strategy"], "mode": "aggressive", "stop_price": 96},
        "costs": original["costs"], "change_reason": "Price-only research scenario"})
    assert revised.status_code == 201, revised.body
    clock["readonly"], active["price"] = True, "99"
    statements.clear()
    calls = active["daily_calls"]
    assert observe()["status"] == "WAITING_PRICE"  # The new revision's outcome window begins prospectively.
    day = datetime.fromisoformat(revised.body["proposal"]["planned_trade_dates"][0]).date()
    clock["now"] = datetime.combine(day, time(10), TAIWAN_TZ)
    quote_at = clock["now"] - timedelta(seconds=1)
    active["day"], active["coverage_until"] = day, revised.body["proposal"]["planned_trade_dates"][-1]
    updated = observe()
    assert updated["revision_id"] == revised.body["proposal"]["revision_id"]
    assert updated["observation_id"] != ready["observation_id"]
    assert updated["status"] == "REVIEWABLE" and updated["confirmation_basis"] == "price_only_aggressive"
    assert active["daily_calls"] == calls  # No universal daily/5m dependency for price-only mode.
    clock["now"] = datetime.combine(datetime.fromisoformat(updated["valid_until_date"]).date() + timedelta(days=1), time(10), TAIWAN_TZ)
    assert observe()["status"] == "EXPIRED"
    assert_read_only(statements)


@pytest.mark.parametrize("interval,minutes", [(5, [45, 50, 55]), (10, [45, 55])])
def test_swing_cron_starts_1545_and_keeps_evening_weekday_window(monkeypatch, interval, minutes):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.jobs import scheduler
    from app.market.trading_calendar import TAIWAN_TZ

    monkeypatch.setattr(scheduler.settings, "taiwan_mid_swing_closed_day_continuation", False)
    monkeypatch.setattr(scheduler.settings, "enable_taiwan_mid_swing_research_scheduler", True)
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_interval_minutes", interval)
    jobs = BackgroundScheduler(timezone="UTC")
    assert scheduler._add_taiwan_mid_swing_research_job(jobs)
    assert len(jobs.get_jobs()) == 1 and not jobs.running
    job = jobs.get_job("taiwan_mid_swing_research")
    assert job.func is scheduler.run_taiwan_mid_swing_research
    assert job.coalesce and job.max_instances == 1
    trigger = job.trigger
    first = trigger.get_next_fire_time(None, datetime(2026, 11, 2, 7, 14, tzinfo=UTC))
    assert first == datetime(2026, 11, 2, 15, 45, tzinfo=TAIWAN_TZ)
    actual = [first]
    for _ in range(len(minutes)):
        actual.append(trigger.get_next_fire_time(actual[-1], actual[-1] + timedelta(seconds=1)))
    assert [(tick.hour, tick.minute) for tick in actual] == [(15, minute) for minute in minutes] + [
        (16, 45 % interval)]
    last = datetime(2026, 11, 6, 23, 60 - interval + 45 % interval, tzinfo=TAIWAN_TZ)
    assert trigger.get_next_fire_time(last, last + timedelta(seconds=1)) == datetime(
        2026, 11, 7, 0, 45 % interval, tzinfo=TAIWAN_TZ)
    assert trigger.get_next_fire_time(None, datetime(2026, 11, 7, 12, tzinfo=TAIWAN_TZ)) == datetime(
        2026, 11, 9, 15, 45, tzinfo=TAIWAN_TZ)


def test_schedule_defaults_are_five_minutes_fifty_symbols_and_tw_900s(monkeypatch):
    from app.config import Settings
    from pydantic import ValidationError

    for name in ("TAIWAN_SWING_RESEARCH_BATCH_SIZE", "TAIWAN_SWING_RESEARCH_INTERVAL_MINUTES",
                 "SCHEDULER_EOD_COVERAGE_TW_ERROR_BACKOFF_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    configured = Settings(_env_file=None)
    assert configured.taiwan_swing_research_batch_size == 50
    assert configured.taiwan_swing_research_interval_minutes == 5
    assert configured.scheduler_eod_coverage_tw_error_backoff_seconds == 900
    with pytest.raises(ValidationError, match="scheduler_eod_coverage_tw_error_backoff_seconds"):
        Settings(_env_file=None, scheduler_eod_coverage_tw_error_backoff_seconds=899)


def test_middle_gap_month_owner_bounds_recheck_and_failure(monkeypatch):
    from unittest.mock import MagicMock
    from time import monotonic
    from app.jobs import tw_technical_input_readiness as readiness
    from app.market import tw_bar_service
    from app.market.tw_daily_day_state import TaiwanDailyDayState, TaiwanDailyState
    from app.market_data.contracts import InstrumentKey, InstrumentType, InstrumentTradability, Market
    from app.market.trading_calendar import TAIWAN_TZ
    instrument = InstrumentKey(symbol="2337", market=Market.TW, venue="TWSE", instrument_type=InstrumentType.STOCK)
    basis = datetime(2026, 10, 30, 16, tzinfo=TAIWAN_TZ)
    gap = basis.date() - timedelta(days=2)
    def day(day, state, **kw):
        return TaiwanDailyDayState(instrument=instrument, trade_date=day, state=state,
            market_open=kw.pop("market_open", True), expected_session=kw.pop("expected_session", True),
            instrument_status=kw.pop("instrument_status", InstrumentTradability.TRADABLE), **kw)
    active = {"repaired": False, "fail": False}
    def read(**kwargs):
        missing = [] if active["repaired"] else [day(gap, TaiwanDailyState.MISSING_EVIDENCE,
            blockers=("OFFICIAL_DAILY_EVIDENCE_REQUIRED",))]
        states = [*missing,
            day(gap-timedelta(days=1), TaiwanDailyState.VERIFIED_NO_TRADE),
            day(gap-timedelta(days=2), TaiwanDailyState.MARKET_CLOSED, market_open=False, expected_session=False),
            day(gap-timedelta(days=3), TaiwanDailyState.INSTRUMENT_SUSPENDED, expected_session=False,
                instrument_status=InstrumentTradability.SUSPENDED),
            day(gap-timedelta(days=4), TaiwanDailyState.MISSING_EVIDENCE,
                instrument_status=InstrumentTradability.UNKNOWN,
                blockers=("OFFICIAL_DAILY_EVIDENCE_REQUIRED", "HISTORICAL_INSTRUMENT_STATUS_UNKNOWN")),
            day(basis.date(), TaiwanDailyState.MISSING_EVIDENCE, blockers=("OFFICIAL_DAILY_EVIDENCE_REQUIRED",))]
        dates = [basis-timedelta(days=10), basis]
        return SimpleNamespace(bars=[SimpleNamespace(start_at=d) for d in dates], day_states=states)
    monkeypatch.setattr(tw_bar_service, "TaiwanBarService", lambda db: SimpleNamespace(read_bars=read))
    attempts, calls, persisted = {}, [], []
    def monthly(**kwargs):
        calls.append(kwargs)
        assert attempts and persisted  # Durable attempt claimed before provider call.
        assert kwargs["start_date"] == kwargs["end_date"] == gap
        assert 0 < kwargs["timeout_seconds"] <= 8 and kwargs["sleep_seconds"] == 0
        if active["fail"]:
            raise TimeoutError("fixture_provider_timeout")
        active["repaired"] = True
        return {"status": "success"}
    monkeypatch.setattr(readiness, "backfill_twse_stock_day", monthly)
    monkeypatch.setattr(readiness, "backfill_tpex_trading_stock", monthly)
    budget = {"remaining_calls": 2, "deadline": monotonic()+30}
    db = MagicMock()
    args = dict(stock_id="2337", market="TWSE", basis=basis.date(), cutoff=basis,
        attempts=attempts, budget=budget, persist=lambda: persisted.append(True), clock=lambda: basis)
    result = readiness.repair_taiwan_middle_gaps(db, **args)
    assert result["status"] == "repaired" and result["before"]["missing_dates"] == [str(gap)]
    assert result["after"]["missing_dates"] == [] and result["after"]["blocked"]
    active.update(repaired=False, fail=True)
    repeated = readiness.repair_taiwan_middle_gaps(db, **args)
    assert repeated["reason"] == "GAP_ALREADY_ATTEMPTED_TODAY" and repeated["next_action"] == "WAIT_NEXT_TRADING_DAY"
    assert len(calls) == 1
    args.update(stock_id="6147", market="TPEX")
    failed = readiness.repair_taiwan_middle_gaps(db, **args)
    assert failed["status"] == "error" and "fixture_provider_timeout" in failed["reason"]
    assert failed["next_action"] == "REVIEW_PROVIDER_FAILURE_OR_NEXT_TRADING_DAY"
    assert budget["remaining_calls"] == 0 and len(calls) == 2
    args.update(stock_id="3481")
    assert readiness.repair_taiwan_middle_gaps(db, **args)["reason"] == "GAP_IO_OR_TIME_BUDGET"
    assert len(calls) == 2


def revision_body(proposal):
    return {"expected_revision_id": proposal["revision_id"],
            "strategy": strategy(version="v2", stop_price=98).model_dump(mode="json"),
            "costs": costs(version="cost-v2").model_dump(mode="json"), "change_reason": "Prospective revision"}


def evaluation_body(bars=None):
    return {"decision_at": DECISION.isoformat(), "outcome_as_of": AS_OF.isoformat(),
            "bars": [item.model_dump(mode="json") for item in path()] if bars is None else bars}


def assert_read_only(statements):
    assert statements
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP"))
                   for sql in statements)


def seed_canonical(engine, *, late_first=False):
    # Only tables required by the existing daily owner, on the same fixture DB.
    created = set()

    def create_table(table):
        if table in created:
            return
        created.add(table)
        for foreign_key in table.foreign_keys:
            create_table(foreign_key.column.table)
        table.create(engine, checkfirst=True)

    for model in (SourceRegistry, RawFetchResult, StockMaster, MarketDailyPrice, MarketDailyPriceLineage, MarketDailyPriceRevision):
        create_table(model.__table__)
    with Session(engine) as db, db.begin():
        source = SourceRegistry(source_name=TWSE_DAILY_TRADING_SOURCE_NAME, source_type="official",
                                category="market_daily_price", reliability_level="official")
        db.add(source)
        db.add(StockMaster(stock_id="2330", stock_name="Fixture", market="TWSE", instrument_type="stock", is_active=True))
        db.flush()
        for index, day in enumerate(DATES):
            raw = RawFetchResult(source_id=source.id,
                                 fetched_at=AS_OF + timedelta(days=1) if late_first and index == 0 else
                                 datetime.combine(day, time(8), UTC), method="GET",
                                 content_hash=f"fixture-revision:{day}", parser_version="twse_stock_day_all.v2", status_code=200)
            db.add(raw)
            db.flush()
            db.add(MarketDailyPrice(source_id=source.id, raw_result_id=raw.id, trade_date=day,
                                    official=True, authority="exchange", release_status="released", finalization="final",
                                    stock_id="2330", stock_name="Fixture", open_price=100, high_price=104,
                                    low_price=98, close_price=102, trade_volume=1000))


def test_create_revise_read_and_history_survive_separate_http_sessions(api, engine):
    client, clock, statements = api
    original = create(api)
    clock["now"] += timedelta(days=1)
    response = client.post(f"{PREFIX}/{original['creation_id']}/revisions", revision_body(original))
    assert response.status_code == 201, response.body
    revised = response.body["proposal"]
    assert revised["revision"] == 2
    assert revised["supersedes"] == original["revision_id"]
    assert revised["evidence_hash"] == original["evidence_hash"]
    assert revised["initial_risk_amount"] == original["initial_risk_amount"] == 5000
    clock["readonly"] = True
    statements.clear()
    original_read = client.get(f"{PREFIX}/{original['creation_id']}", decision_at=DECISION.isoformat())
    assert original_read.status_code == 200
    assert original_read.body["proposal"] == original
    current_read = client.get(f"{PREFIX}/{original['creation_id']}")
    assert current_read.body["proposal"] == revised
    history = client.get(f"{PREFIX}/{original['creation_id']}/revisions")
    assert [item["proposal"]["revision"] for item in history.body["revisions"]] == [1, 2]
    old_history = client.get(f"{PREFIX}/{original['creation_id']}/revisions", as_of=DECISION.isoformat())
    assert len(old_history.body["revisions"]) == 1
    assert_read_only(statements)
    with Session(engine) as db:
        assert len(db.execute(select(proposal_versions)).all()) == 2


def test_stale_revision_conflict_rolls_back_without_overwriting_history(api, engine):
    client, clock, _ = api
    original = create(api)
    clock["now"] += timedelta(days=1)
    assert client.post(f"{PREFIX}/{original['creation_id']}/revisions", revision_body(original)).status_code == 201
    clock["now"] += timedelta(minutes=1)
    stale = client.post(f"{PREFIX}/{original['creation_id']}/revisions", revision_body(original))
    assert stale.status_code == 409
    assert stale.body["detail"]["code"] == "REVISION_CONFLICT"
    with Session(engine) as db:
        assert len(db.execute(select(proposal_versions)).all()) == 2


def test_scheduled_revision_is_known_without_becoming_effective_early(api):
    client, clock, _ = api
    original = create(api)
    clock["now"] += timedelta(hours=1)
    request = revision_body(original)
    request["effective_at"] = (clock["now"] + timedelta(days=1)).isoformat()
    response = client.post(f"{PREFIX}/{original['creation_id']}/revisions", request)
    assert response.status_code == 201
    assert response.body["status"] == "scheduled"
    assert client.get(f"{PREFIX}/{original['creation_id']}").body["proposal"] == original
    assert client.get(f"{PREFIX}/{original['creation_id']}/revisions").body["revisions"][-1]["status"] == "scheduled"


@pytest.mark.parametrize("changes", [
    {"now": DECISION.isoformat()}, {"recorded_at": DECISION.isoformat()},
    {"effective_at": (DECISION - timedelta(seconds=1)).isoformat()},
    {"effective_at": "2026-10-27T08:00:00"},
])
def test_http_does_not_accept_backdated_or_naive_write_clocks(api, changes):
    response = api[0].post(PREFIX, creation_body(**changes))
    assert response.status_code == 422


def test_failed_revision_does_not_leak_an_open_write_transaction(api):
    client, clock, _ = api
    original = create(api)
    clock["now"] += timedelta(days=1)
    request = revision_body(original)
    request["effective_at"] = DECISION.isoformat()
    assert client.post(f"{PREFIX}/{original['creation_id']}/revisions", request).status_code == 422
    assert client.post(f"{PREFIX}/{original['creation_id']}/revisions", revision_body(original)).status_code == 201


def test_missing_proposals_have_predictable_404(api):
    client, _, _ = api
    assert client.get(PREFIX + "/missing").status_code == 404
    assert client.get(PREFIX + "/missing/revisions").status_code == 404
    response = client.post(PREFIX + "/missing/revisions", revision_body({"revision_id": "missing"}))
    assert response.status_code == 404


def test_supplied_paper_evaluation_and_replay_are_read_only_and_preserve_f05_contract(api, engine):
    client, clock, statements = api
    original = create(api)
    clock["now"] += timedelta(days=1)
    assert client.post(f"{PREFIX}/{original['creation_id']}/revisions", revision_body(original)).status_code == 201
    clock.update(now=AS_OF + timedelta(days=2), readonly=True)
    statements.clear()
    url = f"{PREFIX}/{original['creation_id']}/paper-outcome"
    response = client.post(url, evaluation_body())
    assert response.status_code == 200, response.body
    result = response.body
    assert result["status"] == "evaluated"
    assert result["proposal"] == original
    assert result["evaluation"]["contract_version"] == "research.paper_outcome.v1"
    assert [item["horizon_sessions"] for item in result["evaluation"]["outcomes"]] == [10, 15]
    assert result["evaluation"]["outcomes"][0]["path_metrics"]["mfe_trade_r"] == pytest.approx(0.8)
    assert result["evaluation"]["outcomes"][0]["paper"]["trade_r"] == 0.4
    assert result["evaluation"]["actual_fill"] is None
    assert result["evaluation"]["realized_trade_r"] is None
    replay = client.post(url, result["replay_request"])
    assert replay.body["evaluation"] == result["evaluation"]
    assert_read_only(statements)
    with Session(engine) as db:
        assert len(db.execute(select(proposal_versions)).all()) == 2


def test_stop_target_ambiguity_and_unknown_cost_survive_http_projection(api):
    client, clock, _ = api
    original = create(api, costs={"version": "unknown-cost"})
    clock["now"] = AS_OF
    bars = path()
    bars[1] = bar(DATES[1], high_price=112, low_price=94)
    response = client.post(f"{PREFIX}/{original['creation_id']}/paper-outcome",
                            evaluation_body([item.model_dump(mode="json") for item in bars]))
    assert response.body["status"] == "ambiguous"
    assert "cost_unknown" in response.body["insufficient_evidence"]
    assert response.body["evaluation"]["outcomes"][0]["paper"]["trade_r"] is None


@pytest.mark.parametrize("field", ["source_available_at", "received_at"])
def test_supplied_bars_require_both_evidence_timestamps(api, field):
    client, clock, _ = api
    original = create(api)
    clock["now"] = AS_OF
    request = evaluation_body()
    request["bars"][0].pop(field)
    assert client.post(f"{PREFIX}/{original['creation_id']}/paper-outcome", request).status_code == 422


def test_future_bar_receipts_and_explicit_empty_bars_are_insufficient_without_owner_fallback(api, monkeypatch):
    client, clock, _ = api
    original = create(api)
    clock["now"] = AS_OF + timedelta(days=2)
    monkeypatch.setattr(service, "read_taiwan_official_daily", lambda *args, **kwargs: pytest.fail("implicit fallback"))
    request = evaluation_body()
    request["bars"][0]["received_at"] = (AS_OF + timedelta(days=1)).isoformat()
    response = client.post(f"{PREFIX}/{original['creation_id']}/paper-outcome", request)
    assert response.body["status"] == "insufficient_evidence"
    assert response.body["evaluation"]["outcomes"][0]["path_metrics"] == {}
    empty = client.post(f"{PREFIX}/{original['creation_id']}/paper-outcome", evaluation_body([]))
    assert empty.body["status"] == "insufficient_evidence"


def test_canonical_get_post_and_snapshot_replay_use_same_owner_and_no_writes(api, engine, monkeypatch):
    seed_canonical(engine)
    client, clock, statements = api
    original = create(api, price_basis="raw")
    clock.update(now=AS_OF, readonly=True)
    statements.clear()
    owner = service.read_taiwan_official_daily
    calls = []

    def tracked(*args, **kwargs):
        calls.append(kwargs)
        return owner(*args, **kwargs)

    monkeypatch.setattr(service, "read_taiwan_official_daily", tracked)
    url = f"{PREFIX}/{original['creation_id']}/paper-outcome"
    params = dict(decision_at=DECISION.isoformat(), outcome_as_of=AS_OF.isoformat())
    get_response = client.get(url, **params)
    assert get_response.status_code == 200, get_response.body
    result = get_response.body
    assert result["bar_source"] == "canonical_cache"
    assert result["status"] == "insufficient_evidence"  # G1 corporate coverage is not invented.
    assert "corporate_action_coverage_unknown" in result["insufficient_evidence"]
    assert result["evaluation"]["outcomes"][0]["coverage"] == "complete"
    assert result["evaluation"]["outcomes"][0]["paper"]["trade_r"] == 0.4
    post_response = client.post(url, params)
    assert post_response.body == result
    replay = client.post(url, result["replay_request"])
    assert replay.body["evaluation"] == result["evaluation"]
    assert len(calls) == 2
    assert all(call["requested_at"] == AS_OF and call["limit"] == 15 for call in calls)
    assert_read_only(statements)


def test_canonical_receipt_after_cutoff_never_backfills_historical_outcome(api, engine):
    seed_canonical(engine, late_first=True)
    client, clock, _ = api
    original = create(api, price_basis="raw")
    clock.update(now=AS_OF, readonly=True)
    response = client.get(f"{PREFIX}/{original['creation_id']}/paper-outcome",
                           decision_at=DECISION.isoformat(), outcome_as_of=AS_OF.isoformat())
    assert response.status_code == 200, response.body
    result = response.body["evaluation"]["outcomes"][0]
    assert result["missing_trade_dates"] == [DATES[0].isoformat()]
    assert result["path_metrics"] == {}
    assert result["paper"]["trade_r"] is None


def test_canonical_missing_receipt_does_not_substitute_query_time(api, engine, monkeypatch):
    seed_canonical(engine)
    client, clock, _ = api
    original = create(api, price_basis="raw")
    clock.update(now=AS_OF, readonly=True)
    owner = service.read_taiwan_official_daily

    def missing_receipt(*args, **kwargs):
        result = owner(*args, **kwargs)
        bars = list(result.resolved.bars)
        bars[0] = bars[0].model_copy(update={"lineage": bars[0].lineage.model_copy(
            update={"received_at": None, "fetched_at": None})})
        return result.model_copy(update={"resolved": result.resolved.model_copy(update={"bars": tuple(bars)})})

    monkeypatch.setattr(service, "read_taiwan_official_daily", missing_receipt)
    response = client.get(f"{PREFIX}/{original['creation_id']}/paper-outcome",
                           decision_at=DECISION.isoformat(), outcome_as_of=AS_OF.isoformat())
    assert response.status_code == 200, response.body
    assert response.body["status"] == "insufficient_evidence"
    outcome = response.body["evaluation"]["outcomes"][0]
    assert outcome["missing_trade_dates"] == [DATES[0].isoformat()]
    assert outcome["paper"]["trade_r"] is None


def test_canonical_unavailable_returns_insufficient_evidence_without_refresh(api, monkeypatch):
    client, clock, _ = api
    original = create(api)
    clock["now"] = AS_OF

    def unavailable(*args, **kwargs):
        raise ValueError("No active canonical instrument")

    monkeypatch.setattr(service, "read_taiwan_official_daily", unavailable)
    response = client.get(f"{PREFIX}/{original['creation_id']}/paper-outcome",
                           decision_at=DECISION.isoformat(), outcome_as_of=AS_OF.isoformat())
    assert response.status_code == 200
    assert response.body["status"] == "insufficient_evidence"
    assert "canonical_daily_unavailable" in response.body["owner_limitations"]


def test_future_knowledge_invalid_cutoffs_and_wrong_pinned_revision_are_rejected(api):
    client, clock, _ = api
    original = create(api)
    url = f"{PREFIX}/{original['creation_id']}/paper-outcome"
    assert client.post(url, evaluation_body()).status_code == 422
    clock["now"] = AS_OF
    request = evaluation_body()
    request["outcome_as_of"] = (DECISION - timedelta(minutes=1)).isoformat()
    assert client.post(url, request).status_code == 422
    request = evaluation_body()
    request["expected_revision_id"] = "later-or-unrelated-revision"
    assert client.post(url, request).status_code == 409
    assert client.get(url, decision_at="2026-10-27T08:00:00", outcome_as_of=AS_OF.isoformat()).status_code == 422


def test_independent_router_has_documented_registration_and_no_clock_override(api):
    schema = api[0].get("/openapi.json").body
    assert set(schema["paths"][PREFIX]) == {"get", "post"}
    assert set(schema["paths"][PREFIX + "/{creation_id}/paper-outcome"]) == {"get", "post"}
    assert "now" not in schema["components"]["schemas"]["ProposalCreate"]["properties"]
    assert f"{PREFIX}/{{creation_id}}/monitor" in schema["paths"]
    assert f"{PREFIX}/{{creation_id}}/promote" in schema["paths"]


def test_unapplied_schema_reports_503_without_bootstrapping_database(api):
    empty = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    def empty_db():
        with Session(empty) as db:
            yield db

    api[0].app.dependency_overrides[get_db] = empty_db
    try:
        response = api[0].post(PREFIX, creation_body())
        assert response.status_code == 503
        assert response.body["detail"]["code"] == "RESEARCH_JOURNAL_SCHEMA_UNAVAILABLE"
        assert api[0].get(PREFIX + "/missing").status_code == 503
        assert inspect(empty).get_table_names() == []
    finally:
        empty.dispose()


def test_retired_tw_daily_nomination_and_discovery_are_rejected_before_io(api):
    client, _, statements = api
    from test_tw_swing_screening import CUTOFF, REQUESTED_AT
    body = {"stock_ids": ["2330"], "as_of_trade_date": CUTOFF.isoformat(),
            "requested_at": REQUESTED_AT.isoformat(), "strategy_profile": "daily", "horizon_sessions": 10}
    statements.clear()
    assert client.post(PREFIX + "/nominations", body).status_code == 422
    assert client.post(PREFIX + "/discovery", {"request": body}).status_code == 422
    assert statements == []
