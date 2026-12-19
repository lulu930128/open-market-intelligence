"""Frozen compatibility and durable multi-basis work; no live data or IO."""
from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.jobs import scheduler
from app.research import observation_screening as observation, trade_journal
from app.research.screening_contract import current_screening_observation
from app.research.screening_frozen_settings import parse_frozen_settings, observation_policy
from app.research.trade_proposal import content_hash, ObservationStrategy
from test_research_trade_journal import engine, evidence, DECISION
from test_taiwan_mid_swing_scheduler import harness, valid_result
from test_multi_strategy_screening import frozen_signal


def test_large_checkpoint_yields_between_rows_without_changing_json(tmp_path, monkeypatch):
    path = tmp_path / "large.json"
    state = {"deferred": {str(i): {"nested": [None, True, 1.125, "台股", {"value": "x" * 1024}]}
                          for i in range(1024)}, "checkpoint": {"rows": [1, 2]}, "last": 12345678901234567890}
    encoded = " \n " + json.dumps(state, ensure_ascii=False) + "\t"
    path.write_text(encoded, encoding="utf-8")
    decode = json.JSONDecoder.raw_decode
    offsets = []
    def track(self, doc, idx=0):
        offsets.append(idx)
        return decode(self, doc, idx)
    monkeypatch.setattr(json.JSONDecoder, "raw_decode", track)
    result = scheduler._read_research_checkpoint(path)
    assert len(offsets) >= len(state["deferred"])
    assert json.dumps(result) == json.dumps(state)
    path.write_bytes(encoded.encode("utf-16"))
    assert scheduler._read_research_checkpoint(path, historical_bytes=True) == state
    for corrupt in (encoded + "{}", encoded[:-3], encoded.replace('"nested":', '"nested"', 1)):
        path.write_text(corrupt, encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            scheduler._read_research_checkpoint(path)


def old_settings():
    raw = observation.TaiwanObservationSettings().model_dump(mode="json")
    raw.update(minimum_score=50., daily_weight=1., weekly_weight=1., factors={
        "trend": 3., "momentum": 2., "rsi": 1., "directional_strength": 1., "money_flow": 1.})
    raw["screening"].pop("version")
    raw["screening"]["reversal"].update(lookback=20, minimum_move_pct=10., minimum_deviation_atr=1.5)
    raw["screening"]["plan"]["stop_buffer_atr"] = .5
    raw["screening"]["quality"]["range_entry_mode"] = "retest"
    raw["screening"]["quality"].pop("structure_break_margin_atr")
    raw["screening"]["directions"].pop("preparation")
    return raw


def test_frozen_parser_exact_hash_and_no_current_configuration_escape():
    raw = old_settings()
    before = deepcopy(raw)
    revision = content_hash({"policy": "tw.observation.screening.v1", **raw})
    policy = parse_frozen_settings(raw, expected_revision=revision)
    assert policy.model_dump(mode="json") == before == raw
    assert policy.revision == revision and policy.screening.directions.preparation is None
    with pytest.raises(ValueError):
        observation.TaiwanObservationSettings.model_validate(raw)
    with pytest.raises(ValueError, match="REVISION_MISMATCH"):
        parse_frozen_settings(raw, expected_revision="changed")
    for version in (None, 3, 5):
        bad = deepcopy(raw); bad["screening"]["version"] = version
        with pytest.raises(ValueError):
            parse_frozen_settings(bad)
    bad = deepcopy(raw); bad["screening"].pop("consolidation")
    with pytest.raises(ValueError, match="ALGORITHM_UNSUPPORTED"):
        parse_frozen_settings(bad)


def test_frozen_command_support_preserves_journal_and_rejects_old_algorithms(engine):
    raw = old_settings(); policy = parse_frozen_settings(raw)
    signal = frozen_signal().model_copy(update={"settings_revision": policy.screening.revision})
    frozen = evidence()
    item = frozen.items[0].model_copy(update={"source_ref": "research.stock_nomination.v1", "snapshot_json": json.dumps({
        "observation": {"settings": raw, "settings_revision": policy.revision}})})
    with Session(engine) as db:
        version = trade_journal.create_observation(db, symbol="2330", creation_id="old-current-volume", now=DECISION,
            evidence=frozen.model_copy(update={"items": (item,)}), strategy=ObservationStrategy(
                version="tw.research.observation.v2", direction=0, screening=signal, thesis="frozen"))
        db.commit()
        before = version.model_dump_json()
        assert current_screening_observation(version)
        assert observation_policy(version).revision == policy.revision
        assert version.model_dump_json() == before
        unsupported = version.model_copy(update={"strategy": version.strategy.model_copy(update={
            "screening": signal.model_copy(update={"family": "reversal", "reversal_evidence": None})})})
        assert not current_screening_observation(unsupported)


def test_frozen_geometry_keeps_original_coupled_margin():
    from test_consolidation_integration import breakout, geometry_fixture
    from app.research.screening_setup import build_setup
    from app.market.tw_swing_screening import SwingRiskBudget
    raw = old_settings()
    raw["screening"]["plan"]["lot_size"] = 1
    policy = parse_frozen_settings(raw)
    _, signal, _ = breakout()
    risk = SwingRiskBudget(risk_budget_twd=10000, lot_size=1, max_notional_twd=1000000)
    result = build_setup(geometry_fixture(), signal, policy.screening.plan, risk,
        quality=policy.screening.quality, directions=policy.screening.directions)
    assert result["prices"] == [105., 100., 115., 120.]
    assert float(result["weighted_gross_rr"]) == 2.5


def test_two_dates_progress_after_disk_reload_and_old_basis_finishes(harness, monkeypatch):
    harness.symbols = [str(1000+i) for i in range(8)]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 2)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    seen = []
    def score(*a, **kw):
        seen.append((str(kw["basis"]), kw["stock_id"]))
        return deepcopy(harness.score.return_value)
    harness.score.side_effect = score
    harness.run(); old_path = harness.path(); old_basis = str(harness.now.date())
    harness.now += timedelta(days=1)
    harness.run(); current_path = harness.path(); new_basis = str(harness.now.date())
    # Same owner, new invocation and on-disk cursor each time, including retries.
    for _ in range(18):
        harness.now += timedelta(minutes=5)
        harness.run()
        old = json.loads(old_path.read_text()); new = json.loads(current_path.read_text())
        if old["status"] == new["status"] == "completed":
            break
    assert old["status"] == new["status"] == "completed"
    assert len(seen) == len(set(seen)) == 16
    assert {b for b, _ in seen} == {old_basis, new_basis}
    assert old["research_evaluation_context"]["mode"] == "historical_reconstruction"
    assert old["research_evaluation_context"]["knowledge_cutoff"] > old_basis
    assert old["progress"]["eligible_detail_remaining"] == 0
    assert new["progress"]["considered"] == new["progress"]["universe"] == 8
    assert all(item["research_attempts"] == 1 for item in new["deferred"].values())


def test_first_pass_does_not_override_retry_deadline_of_an_early_due_turn(harness, monkeypatch):
    harness.symbols = ["1000", "1001"]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    state = harness.read()
    # Simulate a carried symbol already checked ahead of the primary cursor.
    retry_at = harness.now + timedelta(minutes=15)
    state["checked_symbols"].append("1001")
    state["deferred"]["1001"] = dict(reason="CURRENT_OFFICIAL_DAILY_NOT_QUALIFIED",
        research_attempts=0, eod_qualified=False, next_check_at=retry_at.isoformat())
    harness.path().write_text(json.dumps(state), encoding="utf-8")
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.read()["last_batch"]["stock_ids"] == []
    assert harness.read()["status"] == "waiting_data"
    harness.now = retry_at
    harness.run()
    assert harness.read()["last_batch"]["due_stock_ids"] == ["1001"]
    assert harness.read()["progress"]["research_work_complete"]
    assert harness.discover.call_count == 2


def test_settings_change_keeps_original_work_and_both_revisions_finish(harness, monkeypatch):
    harness.symbols = [str(1000+i) for i in range(4)]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    harness.run()
    first = harness.read()["observation_settings_revision"]
    policy = observation.TaiwanObservationSettings()
    policy = policy.model_copy(update={"screening": policy.screening.model_copy(update={
        "minimum_turnover_twd": policy.screening.minimum_turnover_twd + 1})})
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    harness.now += timedelta(minutes=5); harness.run()
    preserved = harness.path().parent / "previous-settings" / f"{harness.now.date()}-{first}.json"
    assert preserved.exists()
    for _ in range(16):
        harness.now += timedelta(minutes=5); harness.run()
        old = json.loads(preserved.read_text())
        if old["status"] == harness.read()["status"] == "completed":
            break
    assert old["status"] == harness.read()["status"] == "completed"
    assert old["observation_settings_revision"] == first
    assert harness.read()["observation_settings_revision"] == policy.revision


def test_unrecoverable_old_settings_cannot_replace_current_or_claim_completion(harness, monkeypatch):
    harness.symbols = ["2330", "2640"]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.run(); old_path = harness.path()
    old = harness.read(); old.pop("frozen_observation_settings")
    for item in old["deferred"].values():
        item.pop("observation_assessment", None)
    old_path.write_text(json.dumps(old), encoding="utf-8")
    harness.now += timedelta(days=1); harness.run()
    harness.now += timedelta(minutes=5); result = harness.run()
    assert result["basis_trade_date"] == str(harness.now.date())
    assert json.loads(old_path.read_text())["status"] != "completed"
    rotation = json.loads((old_path.parent / "basis-rotation.json").read_text())
    assert rotation["blocked"]["reason"] == "CHECKPOINT_FROZEN_SETTINGS_UNAVAILABLE"


def test_failed_assessment_reuse_requires_full_canonical_and_parameter_revision(monkeypatch):
    from types import SimpleNamespace
    policy = observation.TaiwanObservationSettings()
    monkeypatch.setattr(observation, "read_settings", lambda db=None: policy)
    monkeypatch.setattr(observation, "get_technical_analysis_parameters", lambda: SimpleNamespace(revision="parameters"))
    value = {"decision_usable": True, "stock_id": "2640", "basis_date": str(DECISION.date()),
        "settings_revision": policy.revision, "technical_parameter_revision": "parameters", "input_revision": 7,
        "external_revision": "external", "technical_revisions": {"daily": "one", "base": "two"}}
    verifier = Mock(return_value=deepcopy(value))
    monkeypatch.setattr(observation, "_evaluate_screening", verifier)
    def reuse():
        return observation.reusable_observation_assessment(None, assessment=value, stock_id="2640",
            basis=DECISION.date(), cutoff=DECISION)
    assert reuse() is value and verifier.call_args.kwargs["inputs_only"] is True
    for key, changed in (("input_revision", 8), ("external_revision", "changed"),
            ("technical_revisions", {"daily": "changed", "base": "two"}), ("decision_usable", False)):
        verifier.return_value = {**value, key: changed}
        assert reuse() is None
    verifier.reset_mock()
    value["checkpoint_projection"] = "completed_assessment_without_day_states.v1"
    assert reuse() is None and not verifier.called


def test_obsolete_assessment_detaches_only_after_exact_preserved_copy(tmp_path):
    archive = tmp_path / "previous-settings"
    archive.mkdir()
    original = {"basis_trade_date": "2026-11-17", "deferred": {
        "2640": {"observation_assessment": {"settings_revision": "old", "full": [1, 2]}},
        "6901": {"observation_assessment": {"settings_revision": "current", "full": [3, 4]}},
        "2330": {"observation_assessment": {"settings_revision": "old", "full": [5, 6]}},
    }}
    state = deepcopy(original)
    state["deferred"]["2330"]["observation_assessment"]["full"].append(7)
    before = deepcopy(state)
    assert scheduler._detach_archived_screening_assessments(tmp_path, "2026-11-17", state, "current") == 0
    assert state == before
    p = archive / "2026-11-17-old.json"
    p.write_text(json.dumps(original), encoding="utf-8")
    assert scheduler._detach_archived_screening_assessments(tmp_path, "2026-11-17", state, "current") == 1
    assert "observation_assessment" not in state["deferred"]["2640"]
    assert state["deferred"]["2640"]["prior_assessment_checkpoint"]["path"] == "previous-settings/2026-11-17-old.json"
    assert state["deferred"]["6901"] == before["deferred"]["6901"]
    assert state["deferred"]["2330"] == before["deferred"]["2330"]
    assert json.loads(p.read_text()) == original
    assert scheduler._detach_archived_screening_assessments(tmp_path, "2026-11-17", state, "current") == 0


def test_incompatible_files_do_not_consume_viable_turn_and_repaired_file_is_rechecked(harness, monkeypatch):
    harness.symbols = ["2330", "2640", "2676"]
    monkeypatch.setattr(scheduler.settings, "taiwan_swing_research_batch_size", 1)
    harness.run()
    current = harness.path()
    day = harness.now.date()
    older, eligible = day - timedelta(days=2), day - timedelta(days=1)
    first = current.with_name(f"{older}.json")
    second = current.with_name(f"{eligible}.json")
    state = {**harness.read(), "status": "partial"}
    scheduler._write_taiwan_swing_checkpoint(first, {
        **state, "frozen_observation_settings": None, "basis_trade_date": str(older), "deferred": {},
    })
    scheduler._write_taiwan_swing_checkpoint(second, {**state, "basis_trade_date": str(eligible)})
    original = first.read_bytes()
    rotation = current.with_name("basis-rotation.json")

    def pick():
        harness.now += timedelta(minutes=1)
        cfg = json.loads(rotation.read_bytes()) if rotation.exists() else {}
        cfg.update(next_historical=True, after_path="")
        scheduler._write_taiwan_swing_checkpoint(rotation, cfg)
        return scheduler._select_taiwan_research_checkpoint(current.parent, day, harness.now)[0]

    assert pick() == second and first.read_bytes() == original
    assert json.loads(rotation.read_bytes())["unavailable"][first.name]["reason"] == "CHECKPOINT_FROZEN_SETTINGS_UNAVAILABLE"
    parse = Mock(wraps=scheduler._checkpoint_screening_policy)
    monkeypatch.setattr(scheduler, "_checkpoint_screening_policy", parse)
    assert pick() == second and parse.call_count == 1
    monkeypatch.setattr(scheduler, "_checkpoint_reader_generation", "replacement")
    assert pick() == second and parse.call_count == 3
    scheduler._write_taiwan_swing_checkpoint(first, {**state, "basis_trade_date": str(older)})
    assert pick() == first and "unavailable" not in json.loads(rotation.read_bytes())
