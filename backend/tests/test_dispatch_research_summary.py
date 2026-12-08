from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace as Obj
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.dispatch.discord_report_events import record_delivery
from app.dispatch.market_research_text import research_text, _size
from app.research import observation_summary as obs

AT = datetime(2026, 12, 4, 2, tzinfo=timezone.utc)


def scenario(price=176, side="long", phase="NEAR_TRIGGER", reliability="valid", alignment="aligned"):
    right = Obj(phase=phase, proximity_status=reliability, upper=175.5, lower=171,
                trigger=175.7 if side == "long" else 170.8, price_basis="completed_reference_adjusted",
                measurements={"window_breakout_trigger": 177 if side == "long" else 170},
                basis_revision="r", conditions={"volume_confirmation": "fail"},
                invalidation_reasons=["PREVIOUS_STRUCTURE_REDRAWN"])
    signal = Obj(right_trend=right, basis_date="2026-12-03", label="右側", state="watching",
                 price_research=None, event_id="event")
    item = Obj(symbol="6199", direction=side, screening=signal, status="active",
               creation_id="creation", revision_id="version", evidence_hash="hash")
    quote = {} if price is None else dict(trade_date="2026-12-04", label=str(price),
        evidence=dict(source="MIS", source_at=AT, revision="raw", value=price))
    cache = {(item.symbol, signal.basis_date, "2026-12-04"): {"status": alignment, "revision": "basis"}}
    return obs.describe(item, quote, AT, basis_cache=cache)


@pytest.mark.parametrize("phase", ["preopen", "intraday", "postclose"])
def test_group_delivery_never_reads_private_positions(monkeypatch, phase):
    import json
    from app.dispatch import discord_market_report as report, market_report_research as scope
    from app.dispatch.market_report_presentation import build_presentation
    from app.portfolio import service as portfolio

    held = Mock(return_value=[Obj(symbol="PRIVATE_ONLY", quantity=500, account_ref="private-account"),
                              Obj(symbol="6199", quantity=1000, account_ref="private-account")])
    monkeypatch.setattr(portfolio, "effective_holdings", held)
    monkeypatch.setattr(scope, "effective_holdings", held, raising=False)
    item = Obj(revision_id="version")
    stock = Obj(symbol="6199", stock_name="天品", scenarios=[item], empty_reason=None)
    fixed = Obj(symbol="0050", stock_name="固定觀察", scenarios=[], empty_reason="empty")
    monkeypatch.setattr(scope.trade_journal, "list_stock_proposal_heads", lambda *a, **k: ([], 0))
    monkeypatch.setattr(scope.trade_journal, "first_screening_basis", lambda *a, **k: {})
    monkeypatch.setattr(scope, "stock_groups", lambda heads: [stock])
    monkeypatch.setattr(scope, "read_stock_groups", lambda *a, **k: Obj(items=[fixed], has_more=False))
    prices = Mock(return_value={})
    monkeypatch.setattr(scope, "read_research_prices", prices)
    for name in ("published_maps", "frozen_nomination_maps"):
        monkeypatch.setattr(scope, name, lambda *a, **k: {})
    monkeypatch.setattr(scope, "describe", lambda *a, **k: scenario())
    preview = {"metadata": {"phase_selection": {"daily_sample_cap": "2026-12-03", "groups": {}, "candidates": {}}}}
    model = build_presentation(preview, phase=phase, report_date=AT.date())
    model.evidence_axes["evidence_time_mode"] = "live"
    selection = report.ReadonlyReportSelection(phase, AT, "live", model, preview)
    monkeypatch.setattr(report, "build_report_selection", lambda *a, **k: selection)
    final = report.finalize_report(Mock(), phase=phase, local_now=AT)
    rich = report.build_rich_report(final.model)
    assert {a.filename for a in rich.attachments} == {"full_report.txt", "research.csv"}
    for field in [json.dumps(final.model.evidence(), ensure_ascii=False, default=str), rich.content,
                  *(a.data.decode("utf-8-sig") for a in rich.attachments)]:
        assert all(x not in field for x in ("PRIVATE_ONLY", "private-account", "holdings", "持倉"))
    assert all("6199" in a.data.decode() and "0050" in a.data.decode() for a in rich.attachments)
    # Preparation uses only the public quote and publication targets as well.
    from app.jobs import market_report_history as history
    monkeypatch.setattr(history, "build_report_selection", lambda *a, **k: selection)
    monkeypatch.setattr(history, "_repair_basis", lambda *a: None)
    targets = []
    monkeypatch.setattr(history, "_attempt", lambda db, receipts, operation, target, call: targets.append((operation, target)))
    model.phase_selection["sections"] = {k: {"status": "selected"} for k in ("index.TAIEX", "index.TPEX", "volume", "breadth", "groups", "candidates")}
    model.evidence_axes["daily_sample_cap"] = "2026-12-03"
    focus, _ = history._repair(Mock(), phase, AT, 20, [])
    assert set(focus) == {"0050", "6199"}
    assert "PRIVATE_ONLY" not in repr(targets)
    held.assert_not_called()
    assert set(prices.call_args.args[1]) == {"6199", "0050"}


def test_poll_identity_local_edge_and_formal_confirmation_are_separate():
    s = scenario()
    assert s["state"] == "LOCAL_ONLY" and "177" in s["next_condition"] and not s["execution_ready"]
    assert "量能" in str(s["limitations"]) and "revision_id=version" in s["href"]
    key = obs.observation_identity(s)
    s.update(checked_at=str(AT + timedelta(minutes=5)), why="different wording")
    s["quote"].update(freshness={"age_seconds": 400})
    assert obs.observation_identity(s) == key
    s["quote"]["evidence"]["revision"] = "next"
    assert obs.observation_identity(s) != key
    assert obs.observation_identity(scenario(178)) != key


def test_direction_reliability_and_completed_basis_do_not_hide_new_observation():
    assert scenario(175.5)["state"] == "AT_EDGE"
    assert scenario(177)["state"] == "AT_TRIGGER"
    assert scenario(178)["state"] == "CROSSED_WAIT_CLOSE"
    assert scenario(169, "short")["state"] == "CROSSED_WAIT_CLOSE"
    assert scenario(None, phase="CLOSE_CONFIRMED")["state"] == "NO_QUOTE"
    for price, side in [(160, "long"), (180, "short")]:
        assert scenario(price, side, phase="CLOSE_CONFIRMED")["state"] == "ADVERSE_CROSS"
    assert scenario(178, reliability="unreliable")["state"] == "DATA_UNKNOWN"
    assert scenario(178, phase="DATA_UNKNOWN")["quote"]
    assert scenario(178, phase="INVALIDATED")["state"] == "INVALIDATED"
    for basis in ("unknown", "changed"):
        assert scenario(178, alignment=basis)["state"] == "NOT_COMPARABLE"


def test_delivery_hash_and_durable_attempt_prevent_duplicate_transport(tmp_path):
    send = Mock(return_value={"status": "sent", "message_id": "123"})
    rich = Obj(model=Obj(phase="intraday", report_date="2026-12-04", evidence=lambda: {"version": 1}),
               content="摘要", embeds=[], attachments=[])
    args = dict(directory=tmp_path, delivery_id=str(uuid4()), expected_content_sha256="wrong", send=send)
    with pytest.raises(ValueError, match="preview"):
        record_delivery(rich, **args)
    send.assert_not_called()
    args["expected_content_sha256"] = sha256(rich.content.encode()).hexdigest()
    first = record_delivery(rich, **args)
    assert record_delivery(rich, **args) == first and first["message_id"] == "123"
    send.assert_called_once()
    args["delivery_id"] = str(uuid4())
    (tmp_path / args["delivery_id"]).mkdir()
    with pytest.raises(RuntimeError, match="UNKNOWN_DELIVERY"):
        record_delivery(rich, **args)
    send.assert_called_once()


def test_observation_map_repair_reads_publication_without_creating_plan(monkeypatch):
    from app.jobs import tw_program_nomination as jobs
    signal = Obj(plan_ready=False, reason_codes=[], price_research=Obj(status="data_unknown",
        reason_codes=["SNAPSHOT_REVISION_STALE"], model_dump=lambda **kw: {}), model_dump=lambda **kw: {})
    source = Obj(symbol="6199", strategy=Obj(screening=signal), evidence=Obj(
        as_of_trade_date=AT.date(), items=[Obj(snapshot_json='{"observation":{}}')]))
    monkeypatch.setattr(jobs, "_research_cutoff", lambda *_: (AT, "current_basis"))
    produce = Mock(return_value={"status": "completed_batch"})
    monkeypatch.setattr(jobs, "produce_taiwan_price_map_snapshots", produce)
    monkeypatch.setattr(obs, "published_maps", lambda *a, **kw: {})
    assert jobs._analyze_screening(Mock(), source, {})["status"] == "data_blocked"
    monkeypatch.setattr(obs, "published_maps", lambda *a, **kw: {"6199": dict(basis_date=str(AT.date()), usable=True)})
    r = jobs._analyze_screening(Mock(), source, {})
    assert r["status"] == "watching" and r["map_review"]["publication"]["usable"]
    assert not r["execution_ready"] and not r["proposal_refs"] and produce.call_count == 2


def test_stale_index_is_only_a_timed_reference_in_intraday_report():
    from copy import deepcopy
    from app.market.index_resolution import delayed_index_reference
    from app.dispatch.market_report_phase import select_phase_preview
    from app.dispatch.market_research_text import research_attachments

    cutoff = datetime.fromisoformat("2026-12-04T11:42:01.379355+08:00")
    stamp = "2026-12-04T11:40:40+08:00"
    identity = dict(index_id="TPEX", trade_date="2026-12-04", source="fugle_http_index_quote",
                    provider="fugle_marketdata")
    headline = dict(**identity, value=319.67, event_time=stamp, finalization="intraday",
                    quote_semantics="current_session_last_trade", freshness_status="stale",
                    decision_usable=False, research_usable=False, resolution_id="v4-test")
    observation = dict(**identity, close=319.67, session="continuous", provisional=True,
        resolved_health=dict(status="stale", facts_usable=True, selected_event_at=stamp,
                             selected_source=identity["source"], selected_provider=identity["provider"]),
        lineage=dict(event_at=stamp, received_at="2026-12-04T03:40:41.479074Z",
                     fetched_at="2026-12-04T03:40:41.479074Z", raw_receipt_id="raw_fetch_result:1564115"))
    ref = delayed_index_reference(headline, observation, cutoff=cutoff)
    assert ref["facts_usable"] and not ref["decision_usable"] and not ref["research_usable"]
    assert ref["raw_receipt_id"] == observation["lineage"]["raw_receipt_id"]
    assert ref["provisional"] is True and ref["finalization"] == "intraday"
    row = dict(headline, current_for_requested_session=False, delayed_reference=ref,
               freshness={"status": "stale"})
    def select(phase, now=cutoff):
        return select_phase_preview({"metadata": {"market": {"indices": {"items": [row]}}}},
            phase=phase, now=now, daily_cap=AT.date() - timedelta(days=1))["metadata"]

    data = select("intraday")
    indices = data["market"]["indices"]
    selection = data["phase_selection"]
    assert indices["items"] == [] and indices["delayed_references"] == [ref]
    assert selection["sections"]["index.TPEX"]["status"] == "pending"
    selection["research_summary"] = dict(groups=[], fixed=[], holdings=[], holdings_scope="current",
                                       missing_quotes=[], checked_at=cutoff.isoformat())
    model = Obj(phase="intraday", report_date=cutoff.date(), indices=indices, breadth={}, volume={},
                evidence_axes=dict(evidence_time_mode="live"), phase_selection=selection)
    message = research_text(model)
    assert all(term in message for term in ("櫃買", "319.67", "11:40:40", "延遲參考", "Fugle"))
    assert "319.67" in research_attachments(model, message)[0].data.decode()
    ref["display_usable"] = False
    assert not select("intraday")["market"]["indices"].get("delayed_references")
    ref["display_usable"] = True
    for phase in ("preopen", "postclose"):
        assert not select(phase)["market"]["indices"].get("delayed_references")
    assert not select("intraday", cutoff - timedelta(seconds=81))["market"]["indices"].get("delayed_references")
    assert not select("intraday", cutoff + timedelta(days=1))["market"]["indices"].get("delayed_references")

    # A long delay does not invalidate a same-session fact. No fixed display TTL.
    assert delayed_index_reference(headline, observation, cutoff=cutoff + timedelta(minutes=45))
    for key, value in (("facts_usable", False), ("selected_source", "other")):
        invalid = deepcopy(observation)
        invalid["resolved_health"][key] = value
        assert delayed_index_reference(headline, invalid, cutoff=cutoff) is None
    for key, value in (("session", "opening_auction"), ("close", None), ("close", 100),
                       ("index_id", "TAIEX"), ("session", "pre_open")):
        assert delayed_index_reference(headline, {**observation, key: value}, cutoff=cutoff) is None
    for key, value in (("event_time", stamp[:19]), ("quote_semantics", "trial"),
                       ("finalization", "final"), ("value", float("nan"))):
        assert delayed_index_reference({**headline, key: value}, observation, cutoff=cutoff) is None
    for key, value in (("received_at", stamp[:19]), ("fetched_at", "2026-12-04T11:43:00+08:00")):
        invalid = deepcopy(observation)
        invalid["lineage"][key] = value
        assert delayed_index_reference(headline, invalid, cutoff=cutoff) is None
    assert delayed_index_reference(headline, observation, cutoff=cutoff + timedelta(days=1)) is None

    # Actual TAIEX clocks. Vendor trade time is slightly ahead of local receipt time.
    event = "2026-12-04T11:41:55+08:00"
    receipt = "2026-12-04T11:41:54.552215+08:00"
    tw = dict(headline, index_id="TAIEX", event_time=event, value=41369.46)
    obs_tw = dict(observation, index_id="TAIEX", close=41369.46,
                  resolved_health=dict(observation["resolved_health"], selected_event_at=event),
                  lineage=dict(observation["lineage"], event_at=event, received_at=receipt,
                               fetched_at=receipt, raw_receipt_id="test-taiex"))
    assert delayed_index_reference(tw, obs_tw, cutoff=cutoff + timedelta(minutes=2))
    assert delayed_index_reference(tw, obs_tw, cutoff=datetime.fromisoformat(receipt)) is None
    obs_tw["lineage"]["received_at"] = "2026-12-04T11:43:00+08:00"
    assert delayed_index_reference(tw, obs_tw, cutoff=cutoff) is None


def test_utf16_display_budget_keeps_actual_count_revision_and_full_list():
    s = scenario()
    rows = [dict(symbol=str(i), name="天品", scenarios=[s], quote=s["quote"]) for i in range(40)]
    research = dict(groups=rows, fixed=[], holdings=[], holdings_scope="current", missing_quotes=[], checked_at=AT)
    model = Obj(phase="intraday", report_date=AT.date(), indices={}, breadth={}, volume={},
        evidence_axes=dict(evidence_time_mode="live"), phase_selection=dict(research_summary=research,
        daily_sample_cap="2026-12-03", candidates={}, groups={"groups": [{"group_name": "📈" * 1100}]}))
    displayed = []
    text = research_text(model, displayed=displayed)
    assert 0 < len(displayed) < len(rows) and len(rows) == 40
    assert f"本則 {len(displayed)}／研究庫 40 檔" in text
    assert _size(text) <= 2000 and "完整研究" in text and "177" not in text and "localhost" not in text


def test_price_publication_demand_preserves_strategy_and_closed_scope():
    from app.research.screening_contract import observation_map_demand as demand
    gap = ["SNAPSHOT_BASIS_MISMATCH"]
    assert demand("invalidated", "data_unknown", gap) == "not_required_closed"
    assert demand("watching", "data_unknown", gap) == "publication_required"
    assert demand("watching", "data_unknown", ["CONSOLIDATION_DIRECTION_UNCONFIRMED"]) == "strategy_condition_unresolved"
    assert demand("triggered", "available", []) == "frozen_available"


@pytest.mark.parametrize("reason", ["DAILY_HISTORY_GAP", "TECHNICAL_NOT_USABLE", "SOURCE_TIME_UNKNOWN"])
def test_input_gap_requires_original_repair_and_reassessment(monkeypatch, reason):
    from app.jobs import market_report_history as history, tw_program_nomination as jobs
    from app.research.screening_setup import build_price_research

    signal = Obj(state="watching", plan_ready=False, right_trend=None, consolidation=None,
                 reason_codes=[reason], model_dump=lambda **kw: {})
    signal.price_research = build_price_research(None, signal, None, blocked=(reason, "SNAPSHOT_REVISION_STALE"))
    assert jobs._needs_watch_map(signal)
    assert jobs._legacy_map_gap(dict(status="watching", price_research=signal.price_research.model_dump(mode="json")))
    group = dict(symbol="6199", scenarios=[dict(map_demand="input_unresolved", price_map={"usable": True})])
    assert history._gaps(dict(groups=[group], fixed=[], missing_quotes=[]))["screening_inputs"] == ["6199"]
    source = Obj(symbol="6199", strategy=Obj(screening=signal), evidence=Obj(
        as_of_trade_date=AT.date(), items=[Obj(snapshot_json='{"observation":{"settings":{"version":1}}}')]))
    monkeypatch.setattr(jobs, "_research_cutoff", lambda *_: (AT, "current_basis"))
    monkeypatch.setattr("app.research.screening_frozen_settings.observation_policy",
                        lambda *_: Obj(model_dump=lambda **kw: {}))
    monkeypatch.setattr("app.market.price_map_snapshot_repository.read_input_revisions", lambda *_: {"6199": 7})
    repair = Mock(return_value={"status": "pending"})
    check = Mock(return_value={"decision_usable": False, "missing": [reason]})
    monkeypatch.setattr("app.jobs.taiwan_historical_input_repair.admit_taiwan_historical_input_repair", repair)
    monkeypatch.setattr("app.research.observation_screening._evaluate_screening", check)
    result = jobs._analyze_screening(Mock(), source, {})
    assert repair.call_args.kwargs["repair_scope"] == "screening_daily" and check.called
    assert result["status"] == "data_blocked" and result["reason_codes"] == [reason]
    assert repair.call_args.kwargs["frozen_policy"] == {"version": 1}
    assert result["input_repair"]["status"] == "pending" and not result["execution_ready"]


def test_group_files_share_frozen_revisions_and_exclude_private_links():
    import csv
    import io
    from app.dispatch.market_research_text import research_attachments
    from app.dispatch.discord_sender import encode_rich_payload

    a = scenario()
    b = dict(a, revision_id="next", state="INVALIDATED", why="=formula")
    g = dict(symbol="6199", name="天品", quote=a["quote"], scenarios=[a, b])
    empty = dict(symbol="0050", name="固定", quote={}, scenarios=[])
    research = dict(groups=[g], fixed=[g, empty], checked_at=AT)
    model = Obj(phase_selection={"research_summary": research})
    txt, table = research_attachments(model, "測試派報")
    assert table.data.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(table.data.decode("utf-8-sig"))))
    assert [r["revision_id"] for r in rows] == ["version", "next", ""]
    assert [r["狀態"] for r in rows] == ["研究追蹤", "已失效", "名單無情境"]
    assert rows[1]["入選原因"] == "'=formula" and all("href" not in r for r in rows)
    assert "版本 next" in txt.data.decode()
    body, _ = encode_rich_payload(content="測試派報", embeds=[], attachments=[txt, table])
    assert all(a.data in body for a in (txt, table))
    assert b"/research?" not in body and b"localhost" not in body


def test_sender_receipt_keeps_confirmed_file_identity_without_webhook_or_cdn(monkeypatch):
    from app.dispatch import discord_sender as sender
    conn = Mock()
    response = conn.getresponse.return_value
    response.status = 200
    response.read.return_value = (b'{"id":"33","attachments":[{"id":"44","filename":"research.csv",'
                                  b'"size":3,"url":"private"}],"channel_id":"private"}')
    monkeypatch.setattr(sender, "_webhook_target", lambda _: ("example.invalid", "/hook?wait=true"))
    monkeypatch.setattr(sender.http.client, "HTTPSConnection", lambda *a, **kw: conn)
    result = sender.send_discord_rich_report("configured", content="測試派報",
        attachments=[sender.DiscordAttachment("research.csv", b"csv", "text/csv; charset=utf-8")])
    assert result["message_id"] == "33"
    assert result["confirmed_attachments"] == [{"id": "44", "filename": "research.csv", "size": 3}]
    assert "private" not in str(result)
    conn.request.assert_called_once()


def test_successor_needs_exact_corporate_assessment_and_cannot_clear_other_inputs(monkeypatch):
    import json
    from app.research import trade_journal
    day = "2026-12-03"
    published = "2026-12-03T15:00:00Z"
    action = dict(coverage_status="complete", affected_dates=["2026-10-01"], adjustment_applied=True)
    basis = dict(trade_date=day, price_map_basis_revision="map1", price_map_published_at=published,
                 requested_at="2026-12-03T15:01:00Z")
    saved = dict(assessment=dict(status="qualified", stock_id="6199", basis=basis),
                 price_research=dict(status="available", basis_revision="map1"),
                 price_map=dict(status="ready", published_at=published, payload=dict(
                     stock_id="6199", requested_timeframe="daily", reference=dict(trade_date=day),
                     basis_revision="map1", structure_input_usable=True, decision_usable=True,
                     corporate_action=action, nearest_upside=dict(lower_bound=175, upper_bound=180))))
    reasons = ["SNAPSHOT_REVISION_STALE", "CORPORATE_ACTION_UNKNOWN"]
    price = Obj(status="data_unknown", reason_codes=reasons)
    signal = Obj(price_research=price, state="watching", basis_date=day, label="觀察",
                 right_trend=None, consolidation=None, event_subtype=None, counter_evidence=[], event_id="e",
                 reversal_evidence=None)
    item = Obj(workflow_origin="PROGRAM_NOMINATION", status="active", symbol="6199", screening=signal,
               creation_id="id", revision_id="r", direction="long", evidence_hash="hash")
    groups = [Obj(market="TW", scenarios=[item])]
    def versions(*_):
        ev = Obj(source_ref="research.stock_nomination.v1", snapshot_json=json.dumps(saved))
        return [Obj(revision_id="r", recorded_at=AT, symbol="6199",
                    evidence=Obj(as_of_trade_date=day, items=[ev]))]
    monkeypatch.setattr(trade_journal, "read_frozen_proposals", versions)
    def read():
        verified = obs.frozen_nomination_maps(None, groups, AT)
        return obs.describe(item, {}, AT, frozen=verified.get("r"))
    assert read()["map_demand"] == "frozen_nomination"
    assert "只適用於舊圖" in str(read()["limitations"])
    assert "另行核對" not in str(obs.describe(item, {}, AT)["limitations"])
    for key, value in (("trade_date", "2026-11-01"), ("price_map_basis_revision", "other"),
                       ("requested_at", "2026-12-04T04:00:00Z")):
        prior = basis[key]
        basis[key] = value
        assert read()["map_demand"] == "input_unresolved"
        basis[key] = prior
    action["adjustment_applied"] = False
    assert read()["price_map"] is None
    action.update(adjustment_applied=True, coverage_status="partial")
    assert read()["map_demand"] == "input_unresolved"
    action["coverage_status"] = "complete"
    reasons.append("DAILY_HISTORY_GAP")
    assert read()["map_demand"] == "input_unresolved"


def test_display_source_label_preserves_original_quote_key_and_delay():
    fact = Obj(source_at=AT, received_at=AT, available_at=AT, value=176, quality="delayed",
               model_dump=lambda **kw: {"value": 176})
    market = Obj(values={"price": fact}, price_evidence=dict(source="twse_mis_live_breadth",
        facts_usable=True, actual_trade_occurred=True, price_semantics="actual_trade", trade_date="2026-12-04"))
    quote = obs.display_quote(market, AT)
    assert quote["source"] == "twse_mis_live_breadth" and quote["source_label"] == "證交所基本市況報導"
    assert quote["delayed"] and "延遲參考" in quote["label"]



def _timed(price, minute, **extra):
    s = scenario(price)
    if price:
        s["quote"].update(actual_trade_occurred=True, trade_at=(AT + timedelta(minutes=minute)).isoformat())
    s.update(extra)
    return s


def test_only_verified_sent_scope_before_cutoff_can_be_frozen(tmp_path):
    import json
    from app.dispatch.discord_report_events import previous_delivery, prior_delivery_receipt
    from app.dispatch.market_report_research import compare_research
    from app.dispatch.market_research_text import _highlights

    def stamp(minutes):
        return (AT + timedelta(minutes=minutes)).isoformat()

    def scope(minute, *scenarios):
        return dict(checked_at=stamp(minute), journal_read="ok", fixed=[], groups=[
            dict(symbol="6199", name="天品", quote=scenarios[0]["quote"], scenarios=list(scenarios))])

    def sent(minute, end, *, phase="intraday", status="sent", mode="live", corrupt=False):
        identity = str(uuid4())
        model = dict(phase=phase, report_date="2026-12-04", as_of="2026-12-03" if phase == "preopen" else stamp(minute),
                     evidence_axes=dict(evidence_time_mode=mode),
                     phase_selection=dict(research_summary=scope(minute, _timed(175, minute))))
        rich = Obj(model=Obj(**model, evidence=lambda: model), content="試報", embeds=[], attachments=[])
        result = record_delivery(rich, delivery_id=identity, expected_content_sha256=None,
                                 send=lambda: dict(status=status), directory=tmp_path)
        folder = tmp_path / identity
        for name, key, value in [("attempt", "started_at", minute), ("receipt", "ended_at", end)]:
            path = folder / (name + ".json")
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), **{key: stamp(value)})))
        if corrupt:
            (folder / "snapshot.json").write_bytes(b"{}")
        return result

    first = sent(1, 2)
    sent(0, 8)  # older evidence delivered later
    sent(3, 4, status="failed")
    sent(3, 4, status="unknown")
    sent(4, 5, mode="replay")
    preopen = sent(5, 6, phase="preopen")
    sent(6, 7, corrupt=True)
    sent(7, 11)
    when = AT + timedelta(minutes=10)
    assert previous_delivery("preopen", when, directory=tmp_path)[0]["delivery_id"] == preopen["delivery_id"]
    research = scope(10, _timed(178, 9))
    compare_research(research, "intraday", when, directory=tmp_path)
    assert research["comparison"]["baseline"]["delivery_id"] == first["delivery_id"]
    assert research["comparison"]["counts"] == {"moved": 1}
    sent(8, 9)
    assert previous_delivery("intraday", when, directory=tmp_path)[0]["delivery_id"] != first["delivery_id"]
    assert previous_delivery("intraday", when + timedelta(days=1), directory=tmp_path) == (None, [])
    assert "未到邊界→越門檻待核收盤與量能" in _highlights(research)[0][0][2]
    assert prior_delivery_receipt(first["delivery_id"], "intraday", None, first["content_sha256"],
                                  directory=tmp_path)["status"] == "sent"
    with pytest.raises(ValueError):
        prior_delivery_receipt(first["delivery_id"], "intraday", None, "changed", directory=tmp_path)


def test_only_semantic_change_is_a_move_and_loss_or_recovery_is_not_a_crossing():
    from app.dispatch.market_report_research import _change

    def compare(old, new):
        return _change(old, new, "2026-12-04", AT, AT + timedelta(minutes=2))

    before = _timed(175, 0)
    after = _timed(178, 1)
    assert compare(before, after) == "moved"
    assert compare(before, _timed(170, 1)) == "moved"  # adverse, not invalid
    assert compare(before, _timed(174, 1, observation_id="tick2")) == "unchanged"
    assert compare(before, _timed(178, 3)) == "unresolved"
    for minute in (-1, 0):
        assert compare(before, _timed(178, minute)) == "unresolved"
    naive = _timed(178, 1)
    naive["quote"]["trade_at"] = "2026-12-04T10:01:00"
    assert compare(before, naive) == "unresolved"
    assert compare(before, dict(before, price_map={"revision": "new-map"})) == "unchanged"
    assert compare(before, dict(after, revision_id="next")) == "revised"
    assert compare(None, after) == "added"
    assert compare(before, dict(after, state="EXPIRED")) == "closed"
    assert compare(before, dict(after, comparison_basis=dict(after["comparison_basis"], revision="other"))) == "basis_changed"
    for state in ("NO_QUOTE", "NOT_COMPARABLE", "DATA_UNKNOWN"):
        missing = dict(before, state=state)
        assert compare(missing, after) == "restored"
        assert compare(after, missing) == "lost"


def test_all_active_directions_survive_inactive_first_and_no_change_is_not_padded():
    from app.dispatch.market_research_text import _highlights

    items = [_timed(178, 0, state="INVALIDATED", revision_id="old"), _timed(178, 0),
             _timed(178, 0, direction="short", state="OBSERVED", revision_id="other")]
    research = dict(groups=[dict(symbol="9907", name="統一實", scenarios=items, quote=items[1]["quote"])], fixed=[])
    line = _highlights(research)[0][0][2]
    assert "多空並存" in line and "待核收盤與量能" in line and "空方續核" in line
    assert "失效停用" not in line
    research["fixed"] = [dict(research["groups"][0], scenarios=[dict(items[2], revision_id="prior-head")])]
    items[2]["state"] = "EXPIRED"
    assert "多空並存" not in _highlights(research)[0][0][2]
    research["comparison"] = dict(baseline={"delivery_id": "prior"})
    items[1]["change"] = dict(kind="unchanged")
    assert _highlights(research) == ([], 1)



def test_empty_roster_cannot_authorize_transport_or_reuse_private_snapshot(monkeypatch):
    from app.dispatch import discord_market_report as report

    research = dict(groups=[], fixed=[dict(symbol="0050", quote={}, scenarios=[])],
                    missing_quotes=["0050"], checked_at=AT, holdings=[dict(symbol="PRIVATE_ONLY")])
    model = Obj(phase="intraday", report_date=AT.date(), indices={}, breadth={}, volume={},
                evidence_axes=dict(evidence_time_mode="live"),
                phase_selection=dict(groups={}, research_summary=research, daily_sample_cap="2026-12-03"))
    with pytest.raises(ValueError, match="Private legacy"):
        report.build_rich_report(model)
    del research["holdings"]
    monkeypatch.setattr(report, "settings", Obj(discord_market_report_webhook_url="unused"))
    monkeypatch.setattr(report, "build_taiwan_calendar_status", lambda **kw: dict(is_trading_day=True))
    monkeypatch.setattr(report, "build_readonly_presentation", lambda *a, **kw: (model, {}, 0))
    send = Mock()
    monkeypatch.setattr(report, "send_discord_rich_report", send)
    assert report.run_discord_market_report("intraday", now=AT)["reason"] == "no_report_evidence"
    send.assert_not_called()



def test_screened_plan_before_entry_window_keeps_progress_without_promoting_trade(monkeypatch):
    from app.research import proposal_monitor as monitor, trade_journal_http_service as service

    strategy = Obj(paper_eligibility="ineligible", screening=Obj(reversal_evidence=None), mode="confirmed")
    version = Obj(market="TW", symbol="4571", revision_id="plan", revision=1,
                  contract_version="research.trade_proposal.v1", strategy=strategy,
                  mid_swing=None, evidence=Obj(items=[]),
                  planned_trade_dates=[AT.date() + timedelta(days=n) for n in range(1, 16)])
    monkeypatch.setattr(monitor, "utc_now", lambda: AT)
    monkeypatch.setattr(monitor, "read_at", lambda *a: Obj(proposal=version))
    item = Obj(symbol="4571", revision_id="plan", creation_id="id", evidence_hash="hash",
               direction="short", screening=None, status="proposed", workflow_origin="PROGRAM_NOMINATION",
               as_of_trade_date=AT.date())
    monkeypatch.setattr(service, "_proposal_summary", lambda *a: item)
    provider = Mock(return_value=None)
    monkeypatch.setattr(monitor, "read_research_price_evidence", provider)
    monkeypatch.setattr(obs, "published_maps", lambda *a, **kw: {})
    monkeypatch.setattr(obs, "display_quote", lambda *a: {"label": "延遲參考", "delayed": True})
    result = monitor.read_proposal_monitor(Mock(), "id")
    assert result["status"] == "WAITING_PRICE" and result["reason_codes"] == ["VALID_FROM_NOT_REACHED"]
    assert result["quote"] == {} and result["execution_ready"] is False
    summary = result["research_summary"]
    assert summary["revision_id"] == "plan" and summary["quote"]["delayed"] and summary["next_condition"]
    assert summary["position"] == "已有成交報價，依原情境追蹤"
    provider.assert_called_once()


def test_quote_batch_uses_one_calendar_per_read(monkeypatch):
    from app.market import exchange_calendar_cache as calendar, public_quote_platform as platform
    from app.research.candidate_evidence import read_research_prices

    read = Mock(return_value={})
    monkeypatch.setattr(calendar, "read_exchange_calendar_cache", read)

    def batch(db, *, symbols, requested_at):
        for _ in symbols:
            calendar.cached_market_holiday("tw", requested_at.date())
        return ()

    monkeypatch.setattr(platform, "read_research_last_trades", batch)
    for _ in range(2):
        read_research_prices(None, ["6199", "4571"], AT)
    assert read.call_count == 2


def test_unmatched_publication_skips_external_revision(monkeypatch):
    from types import SimpleNamespace
    from app.market import price_map_snapshot_repository as repo
    from app.research.observation_summary import published_maps

    external = Mock()
    row = SimpleNamespace(payload_json="{}", basis_date=AT.date(), input_revision=1)
    monkeypatch.setattr(repo, "snapshot_storage_available", lambda db: True)
    monkeypatch.setattr(repo, "read_input_revisions", lambda *args: {"6199": 2})
    monkeypatch.setattr(repo, "read_price_map_snapshots", lambda *args: {"6199": row})
    monkeypatch.setattr(repo, "read_price_map_external_revision", external)
    assert published_maps(None, ["6199"], AT) == {}
    external.assert_not_called()
