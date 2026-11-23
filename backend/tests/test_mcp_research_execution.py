"""Research management scope and production Desk staging without broker IO."""
from datetime import datetime, time, timedelta
import pytest
from sqlalchemy.orm import Session

from app.research.candidate_service import CandidateService
from app.research import research_order_service
from test_research_trade_journal import engine
from test_research_trade_journal_http import api, PREFIX, creation_body, revision_body
from test_conditional_candidates import setup, invoke


@pytest.mark.parametrize("market", ["TW", "US"])
def test_scope_move_stage_edit_and_delete_are_versioned(api, engine, monkeypatch, market):
    client, clock, _ = api
    monkeypatch.setattr(research_order_service, "utc_now", lambda: clock["now"])
    body = creation_body(market=market, workflow_origin="OMI_SCREEN")
    if market == "US":
        body["symbol"] = "NVDA"
        body["evidence"]["market"] = "US"
    initial = client.post(PREFIX + "/ai", body)
    assert initial.status_code == 201, initial.body
    p = initial.body["proposal"]
    path = PREFIX + "/ai/" + p["creation_id"]
    clock["now"] += timedelta(seconds=1)
    blocked = client.post(path + "/stage", {"expected_revision_id": p["revision_id"], "client_intent_id": "scope-intent"})
    assert blocked.status_code == 409
    moved = client.post(path + "/move", {"expected_revision_id": p["revision_id"], "origin": "AI_NOMINATION"})
    assert moved.status_code == 200, moved.body
    assert moved.body["proposal"]["evidence_hash"] == p["evidence_hash"]
    p = moved.body["proposal"]
    staged = client.post(path + "/stage", {"expected_revision_id": p["revision_id"], "client_intent_id": "scope-intent"})
    assert staged.status_code == 201, staged.body
    row = staged.body
    assert row["manual_stage"]["submission"] is None
    assert row["raw"]["protection"]["enabled"] is True
    assert len(row["raw"]["protection"]["targets"]) == len(p["strategy"]["targets"])
    changed = client.post(path + "/stage-revision", {"expected_revision_id": p["revision_id"], "stage_id": row["id"], "expected_stage_revision": row["revision"], "raw": {**row["raw"], "quantity_shares": 2000}})
    assert changed.status_code == 200, changed.body
    assert changed.body["raw"]["quantity_shares"] == 2000
    clock["now"] += timedelta(seconds=1)
    removed = client.request("DELETE", path, body={"expected_revision_id": p["revision_id"]})
    assert removed.status_code == 200
    assert client.get(PREFIX + "/ai", market=market).body["items"] == []
    with Session(engine) as db:
        with pytest.raises(ValueError, match="PROPOSAL_DELETED"):
            CandidateService(db, clock=lambda: clock["now"])._research_order_current(row["raw"])


def test_ai_scope_excludes_user_proposals_and_reversed_thesis_gets_new_risk_baseline(api):
    client, clock, _ = api
    personal = client.post(PREFIX, creation_body(workflow_origin="USER_NOMINATION")).body["proposal"]
    assert client.get(PREFIX + "/ai/" + personal["creation_id"]).status_code == 403
    assert client.get(PREFIX + "/ai").body["items"] == []
    p = client.post(PREFIX + "/ai", creation_body()).body["proposal"]
    clock["now"] += timedelta(seconds=1)
    request = revision_body(p)
    request["strategy"].update(direction=-1, entry_price=100, stop_price=105, targets=[{"price": 90, "fraction": 1}])
    result = client.post(PREFIX + "/ai/" + p["creation_id"] + "/revisions", request)
    assert result.status_code == 200, result.body
    assert result.body["proposal"]["creation_id"] != p["creation_id"]
    assert result.body["workflow_origin"] == "AI_NOMINATION"
    assert client.get(PREFIX + "/ai/" + p["creation_id"]).status_code == 410


def test_backend_single_submit_cli_reaches_existing_native_owner(setup):
    raw = {"client_intent_id": "protected-desk", "symbol": "TEST", "action": "Buy", "condition": "CASH",
        "lot": "Odd", "quantity_shares": 10, "price": "100", "protection": {
        "stop_loss": "95", "take_profit": "120", "exit_limit_price": "95", "enabled": True,
        "targets": [{"price": "110", "limit_price": "110", "fraction": "0.5"}, {"price": "120", "limit_price": "120", "fraction": "0.5"}]}}
    row = invoke(setup, "create", raw, owner_id="MCP", manual_stage=True)
    with setup[0]() as db:
        service = setup[1](db)
        original_control = service.control
        def control(value):
            result = original_control(value)
            return {**result, "session_date_matches": True} if value["operation"] == "status" else result
        service.control = control
        sent = service.send_staged(row["id"], expected_revision=row["revision"], expected_digest=row["digest"])
    assert sent["lifecycle"] == "SUBMITTED"
    calls = setup[4]
    commands = [call["request"]["argv"][0] for call in calls if call["operation"] == "command"]
    assert commands == ["desk-submit"]
    assert len(setup[3].broker.attempts) == 1
    execution = sent["manual_stage"]["submission"]["receipt"]["execution"]
    protection = setup[2].desk_order("TW", execution["execution_id"])["protection"]
    assert protection["rules"]["enabled"] is True
    assert len(protection["rules"]["targets"]) == 2


@pytest.mark.parametrize("horizon", [20, 40])
@pytest.mark.parametrize("screening", [False, True])
def test_mid_swing_stage_preserves_management_and_idempotent_readback(api, engine, monkeypatch, horizon, screening):
    from test_mid_swing import make_version
    from app.research import trade_journal
    client, clock, _ = api
    monkeypatch.setattr(research_order_service, "utc_now", lambda: clock["now"])
    with Session(engine) as db, db.begin():
        extra = {}
        if screening:
            from app.research.screening_contract import ScreeningManagement, ScreeningSignal
            extra = dict(management=ScreeningManagement(entry_atr=4.5862, trailing_atr=2.5,
                    close_invalidation_level=98, close_invalidation_action="warning_only"),
                screening=ScreeningSignal(family="reversal", research_category="LEFT_LONG", settings_revision="fixture",
                    event_id="fixture", direction=1, state="triggered", label="fixture", basis_date="2026-10-27",
                    anchor_start="2026-10-20", anchor_end="2026-10-26", rank_value=3.8, metrics={},
                    reason_codes=(), counter_evidence=(), plan_ready=True))
        if screening:
            from test_research_trade_journal import create, strategy
            from app.research.trade_proposal import MidSwingWindow
            version = create(db, horizon_sessions=horizon, mid_swing=MidSwingWindow(holding_sessions=horizon),
                strategy=strategy(version="tw.screening.reversal.v3", **extra))
        else:
            version = make_version(db, horizon)
        clock["now"] = version.recorded_at + timedelta(seconds=1)
        version = trade_journal.move_proposal(db, creation_id=version.creation_id,
            expected_revision_id=version.revision_id, origin="AI_NOMINATION", now=clock["now"])
    monkeypatch.setattr(research_order_service, "CandidateService",
        lambda db: CandidateService(db, clock=lambda: clock["now"]))
    request = {"expected_revision_id": version.revision_id, "client_intent_id": "mid-swing-local"}
    path = PREFIX + "/ai/" + version.creation_id + "/stage"
    staged = client.post(path, request)
    assert staged.status_code == 201, staged.body
    row = staged.body
    assert row["manual_stage"]["submission"] is None
    assert row["lifecycle"] == "STAGED"
    raw = row["raw"]
    assert raw["research_proposal"]["mid_swing"] == version.mid_swing.model_dump(mode="json")
    assert raw["research_proposal"]["strategy"] == version.strategy.model_dump(mode="json")
    assert raw["protection"]["research_management"]["holding_sessions"] == horizon
    assert raw["protection"]["research_management"]["holding_clock"] == "actual_fill_inclusive"
    if screening:
        assert raw["protection"]["research_management"]["contract"] == "omi.screening-management.v2"
        assert raw["protection"]["research_management"]["screening_management"] == version.strategy.management.model_dump(mode="json")
    assert client.post(path, request).body == row
    with Session(engine) as db:
        assert CandidateService(db, clock=lambda: clock["now"]).staged(row["id"]) == row
    assert row["stage_validity"]["reason"] == "STAGE_OUTSIDE_ENTRY_WINDOW"
    # An old Native process must never silently drop the frozen management.
    # Readiness failure occurs before the submission latch or any command.
    from app.research.candidate_control import SubmissionNotAttempted
    from app.research.conditional_candidate import TAIPEI
    clock["now"] = datetime.combine(version.planned_trade_dates[1], time(10), TAIPEI)
    calls = []
    def old_native(value):
        calls.append(value)
        return {"broker_session": "CONNECTED", "session_date_matches": True,
            "trade_date": clock["now"].astimezone(TAIPEI).date().isoformat()}
    with Session(engine) as db:
        with pytest.raises(SubmissionNotAttempted, match="EXECUTOR_RESEARCH_MANAGEMENT_NOT_LOADED") as caught:
            CandidateService(db, clock=lambda: clock["now"], control=old_native).send_staged(row["id"],
                expected_revision=row["revision"], expected_digest=row["digest"])
        assert caught.value.attempt["native_command_started"] is False
    assert calls == [{"operation": "status"}]
    with Session(engine) as db:
        current = CandidateService(db, clock=lambda: clock["now"]).staged(row["id"])
        assert current["stage_validity"]["state"] == "CURRENT"
        assert current["stage_validity"]["created_at"] == row["recorded_at"]
        assert current["digest"] == row["digest"]
    clock["now"] = datetime.combine(version.planned_trade_dates[version.mid_swing.entry_validity_sessions], time(10), TAIPEI)
    with Session(engine) as db, pytest.raises(ValueError, match="STAGE_DECISION_EXPIRED"):
        CandidateService(db, clock=lambda: clock["now"], control=old_native).send_staged(row["id"],
            expected_revision=row["revision"], expected_digest=row["digest"])
    assert calls == [{"operation": "status"}]
    with Session(engine) as db:
        changed = {**raw, "protection": {**raw["protection"], "research_management": None}}
        with pytest.raises(ValueError, match="RESEARCH_MANAGEMENT_IMMUTABLE"):
            CandidateService(db).change(row["id"], expected_revision=1, operation="revise", raw=changed)
