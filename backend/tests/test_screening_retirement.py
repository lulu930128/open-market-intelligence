"""Selector retirement, exact data cleanup and current consumer contracts."""
import importlib.util
import json
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.models import AppSetting
from app.research.observation_screening import TaiwanObservationSettings
from app.research.screening_contract import MultiStrategySettings, ScreeningSignal
from app.research.stock_nomination import StockNomination
from test_research_trade_journal import engine, DECISION
from test_research_trade_journal_http import api, assert_read_only


def migration(name):
    path = Path(__file__).parents[1] / "alembic" / "versions" / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HISTORY = migration("20261117_0102_retire_tw_selector_history.py")
SETTINGS = migration("20261117_0103_current_tw_screening.py")


@pytest.mark.parametrize("payload", [
    {"minimum_score": 50}, {"daily_weight": 1}, {"factors": {}},
    {"screening": {"reversal": {"minimum_move_pct": 10}}},
    {"screening": {"reversal": {"lookback": 20}}},
    {"screening": {"plan": {"stop_buffer_atr": .5}}},
    {"screening": {"quality": {"range_entry_mode": "retest"}}},
    *({"screening": {key: None}} for key in ("quality", "directions", "left_reversal", "consolidation")),
])
def test_retired_settings_and_downgrade_switches_are_rejected(payload):
    with pytest.raises(ValidationError):
        TaiwanObservationSettings.model_validate(payload)


def test_current_defaults_have_one_algorithm_per_family_and_no_tw_score():
    import app.research.multi_strategy as dispatcher
    import app.research.observation_screening as observation
    assert MultiStrategySettings().version == 4
    assert not hasattr(observation, "evaluate_scores")
    assert not hasattr(observation, "ObservationSettings")
    source = Path(dispatcher.__file__).read_text(encoding="utf-8")
    assert source.count("def evaluate_screens") == 1
    assert "legacy" not in source and "evaluate_quality_screens" not in source
    for name in ("screening_events_v2.py", "screening_directions.py"):
        assert not Path(dispatcher.__file__).with_name(name).exists()


def test_settings_migration_preserves_new_values_and_risk_only_removes_old_fields():
    current = TaiwanObservationSettings(screening={"plan": {"risk_budget_twd": 12345},
        "left_reversal": {"tail_probability": .1}, "consolidation": {"coil_width_ratio": .7},
        "directions": {"preparation": {"near_fraction": .3}}, "accumulation": {"minimum_rvol": 2.3}}).model_dump()
    old = json.loads(json.dumps(current))
    old.update(minimum_score=65, daily_weight=2, weekly_weight=3, factors={"trend": 4})
    old["screening"].pop("version")
    old["screening"]["reversal"].update(lookback=20, minimum_move_pct=11, minimum_deviation_atr=2)
    old["screening"]["quality"]["range_entry_mode"] = "retest"
    old["screening"]["plan"]["stop_buffer_atr"] = .5
    result = SETTINGS.migrate_payload(old)
    assert result == current
    assert SETTINGS.migrate_payload(result) == result
    assert old["minimum_score"] == 65  # Pure one-time converter does not mutate evidence.
    assert TaiwanObservationSettings.model_validate(SETTINGS.migrate_payload({"screening": None})).screening.version == 4


def test_http_settings_roundtrip_rejects_old_tw_and_keeps_us_separate(api, engine):
    from app.routers.settings import router
    from app.us_market.observation_scoring import USObservationSettings
    client, clock, statements = api
    client.app.include_router(router, prefix="/api/settings")
    AppSetting.__table__.create(engine)
    path = "/api/settings/observation-screening"
    current = TaiwanObservationSettings(screening={"volume": {"minimum_rvol": 3}}).model_dump(mode="json")
    assert client.request("PUT", path, body=current).status_code == 200
    assert client.request("PUT", path, body={"minimum_score": 60}).status_code == 422
    us = USObservationSettings(minimum_score=65, factors={"momentum": 0}).model_dump(mode="json")
    assert client.request("PUT", path, params={"market": "US"}, body=us).status_code == 200
    clock["readonly"] = True
    statements.clear()
    assert client.get(path).body["settings"] == current
    assert client.get(path, market="US").body["settings"] == us
    assert_read_only(statements)


@pytest.mark.parametrize("preparation", ["omitted", None, {}, {"near_fraction": .3},
    {"near_fraction": .25, "minimum_range_atr": .8, "minimum_breakout_rvol": 2.1,
     "strong_close_fraction": .7, "compression_ratio": .75}])
def test_preparation_normalization_and_full_http_edit_preserve_other_settings(api, engine, preparation):
    from app.research.screening_contract import RightPreparationSettings
    from app.routers.settings import router
    client, clock, statements = api
    client.app.include_router(router, prefix="/api/settings")
    AppSetting.__table__.create(engine)
    path = "/api/settings/observation-screening"
    raw = TaiwanObservationSettings(automatic_analysis=False, screening={
        "plan": {"risk_budget_twd": 12345, "max_notional_twd": 765432},
        "left_reversal": {"tail_probability": .1}, "consolidation": {"coil_width_ratio": .7},
        "volume": {"minimum_rvol": 3}, "accumulation": {"minimum_rvol": 2.3},
        "quality": {"volume_plan": {"minimum_first_target_rr": 1.7}},
    }).model_dump(mode="json")
    if preparation == "omitted":
        raw["screening"]["directions"].pop("preparation")
    else:
        raw["screening"]["directions"]["preparation"] = preparation
    with Session(engine) as db:
        db.add(AppSetting(setting_key="tw_observation_screening", value_json=json.dumps(raw)))
        db.commit()
    expected = TaiwanObservationSettings.model_validate(raw).model_dump(mode="json")
    statements.clear()
    initial = client.get(path)
    assert initial.status_code == 200
    assert initial.body["settings"] == expected
    assert initial.body["direction_defaults"]["preparation"] == RightPreparationSettings().model_dump()
    assert_read_only(statements)  # GET normalizes the representation, never writes settings.
    with Session(engine) as db:
        assert json.loads(db.query(AppSetting).one().value_json) == raw
    # PUT also accepts omitted/null using the same owner; no empty-object override.
    assert client.request("PUT", path, body=raw).body["settings"] == expected
    edited = initial.body["settings"]
    edited["screening"]["directions"]["preparation"]["near_fraction"] = .35
    expected["screening"]["directions"]["preparation"]["near_fraction"] = .35
    saved = client.request("PUT", path, body=edited)
    assert saved.status_code == 200 and saved.body["settings"] == expected
    statements.clear()
    reread = client.get(path)
    assert reread.body["settings"] == expected
    assert reread.body["revision"] == saved.body["revision"]
    assert_read_only(statements)


def test_old_standalone_scanner_routes_and_catalog_are_absent():
    from app.routers.market import router
    from app.ai import capability_contract
    paths = {route.path for route in router.routes}
    assert not {"/screening/swing", "/screening/swing-discovery"} & paths
    source = Path(capability_contract.__file__).read_text(encoding="utf-8")
    assert 'capability_id="screening.swing"' not in source
    assert 'capability_id="screening.swing_discovery"' not in source
    with pytest.raises(ValidationError, match="TW_DAILY_SELECTOR_RETIRED"):
        StockNomination(stock_ids=("2330",), as_of_trade_date=DECISION.date(), requested_at=DECISION)


def test_modern_plan_does_not_call_mid_swing_timing_selector(monkeypatch):
    from app.market import tw_swing_screening as owner
    from test_tw_swing_screening import _evidence, CUTOFF, REQUESTED_AT
    monkeypatch.setattr(owner, "_stock_candidates", lambda *a: pytest.fail("Old timing selector ran"))
    request = owner.SwingScreenRequest(stock_ids=("2330",), as_of_trade_date=CUTOFF, requested_at=REQUESTED_AT)
    result = owner.assess_tw_swing_inputs(request, (_evidence("2330"),))
    assert result.assessments and not result.candidates
    assert "NO_SETUP" not in {r.value for r in result.assessments[0].reason_codes}


def seed(connection, identity, value, revision=1):
    rid = f"{identity}-{revision}"
    connection.execute(text("INSERT INTO research_trade_proposal_version VALUES (:rid,:id,:revision,:parent,'2026-11-17','2026-11-17',:payload,'hash')"),
        {"rid": rid, "id": identity, "revision": revision, "parent": f"{identity}-{revision-1}" if revision > 1 else None,
         "payload": json.dumps(value)})


def test_physical_purge_exact_chains_protected_orders_and_rollback(tmp_path):
    db = create_engine(f"sqlite:///{tmp_path/'cleanup.db'}")
    with db.begin() as c:
        c.exec_driver_sql("PRAGMA foreign_keys=ON")
        with Operations.context(MigrationContext.configure(c)):
            migration("20261030_0094_research_trade_journal.py").upgrade()
            migration("20261030_0095_conditional_candidates.py").upgrade()
        c.exec_driver_sql("CREATE TABLE job_run (id INTEGER PRIMARY KEY, job_type TEXT, target TEXT, status TEXT)")
        old = {"market": "TW", "strategy": {"version": "tw.research.observation.v1"}, "evidence": {"items": []}}
        seed(c, "old", old); seed(c, "old", old, 2)
        for family, (field, version) in HISTORY.CURRENT.items():
            for sign in ((-1, 0, 1) if family == "range" else (-1, 1)):
                value = {"market": "TW", "strategy": {"screening": {"policy": "tw.screening.research_directions.v3",
                    "family": family, "direction": sign, field: {"version": version}}}}
                seed(c, f"new-{family}-{sign}", value)
            seed(c, "old-"+family, {"market": "TW", "strategy": {"screening": {
                "policy": "tw.screening.research_directions.v3", "family": family}}})
        for identity, value in {
            "volume": {"market": "TW", "strategy": {"screening": {"family": "volume", "policy": "tw.screening.three_families.v1"}}},
            "accumulation": {"market": "TW", "strategy": {"screening": {"family": "volume", "event_subtype": "accumulation_launch"}}},
            "mid": {"market": "TW", "strategy": {"version": "tw.nomination.mid_swing.v1"}},
            "us": {**old, "market": "US"},
        }.items(): seed(c, identity, value)
        seed(c, "derived", {"market": "TW", "strategy": {"version": "tw.nomination.mid_swing.v1"}, "evidence": {
            "items": [{"snapshot_json": json.dumps({"observation_source": {"creation_id": "old"}})}]}})
        for identity, kind in (("conditional", "conditional"), ("order", "manual_stage"), ("selected", "conditional")):
            payload = json.dumps({"kind": kind, "raw": {"reference_notes": {"research_proposal": {"proposal_id": "old"}}}})
            c.execute(text("INSERT INTO research_candidate_revision VALUES (:id,1,:id,'now',:payload,'digest')"), {"id": identity, "payload": payload})
        c.execute(text("INSERT INTO research_candidate_pending_revision VALUES ('pending',1,'selected','now',:payload,'digest')"),
            {"payload": json.dumps({"state": "SELECTION_UNKNOWN", "native": None})})
        c.exec_driver_sql("INSERT INTO job_run VALUES (1,'tw.program_nomination','old','success'),(2,'us.program_nomination','us','success')")
        preserved = c.execute(text("SELECT payload_json FROM research_trade_proposal_version WHERE creation_id LIKE 'new-%' ORDER BY creation_id")).scalars().all()
    with db.connect() as c:
        c.exec_driver_sql("BEGIN IMMEDIATE")
        plan = HISTORY.purge(c)
        assert plan["counts"]["proposal_versions"] == 6
        assert plan["counts"]["research_candidates"] == 1
        c.rollback()
        assert HISTORY.cleanup_plan(c)["counts"]["proposal_versions"] == 6
        c.rollback()
        c.exec_driver_sql("BEGIN IMMEDIATE")
        result = HISTORY.purge(c); c.commit()
        assert result["counts"]["retained_versions"] == 11
        assert c.execute(text("SELECT payload_json FROM research_trade_proposal_version WHERE creation_id LIKE 'new-%' ORDER BY creation_id")).scalars().all() == preserved
        assert set(c.execute(text("SELECT id FROM research_candidate_revision")).scalars()) == {"order", "selected"}
        assert c.execute(text("SELECT id FROM research_candidate_pending_revision")).scalars().all() == ["pending"]
        assert c.execute(text("SELECT id FROM job_run")).scalars().all() == [2]
        assert c.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert HISTORY.cleanup_plan(c)["counts"]["proposal_versions"] == 0
        with pytest.raises(Exception, match="immutable"):
            c.execute(text("DELETE FROM research_trade_proposal_version WHERE creation_id='mid'"))
    db.dispose()
