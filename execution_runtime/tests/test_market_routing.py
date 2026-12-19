"""One gateway envelope, regional Native senders, real temporary legacy Journals."""
import json
from unittest.mock import Mock

import pytest

from execution_runtime.market_routing import route
from execution_runtime.storage import Journal
from scripts import observe_us_quote as collector


def command(*argv, **scope):
    return dict(operation="command", request=dict(id="original-transport-id", argv=list(argv)), **scope)


def regional(state, selected=("TW", "US")):
    call = Mock(return_value={"ok": True, "result": {"existing": "receipt"}})
    return call, lambda request: route(request, call, selected, state_path=state, simulation=False)


def journal(state, market, *identities):
    path = state / ("production.us.sqlite" if market == "US" else "production.sqlite")
    store = Journal(path, "fixture", scope={"market": "US", "environment": "PRODUCTION"} if market == "US" else None)
    with store.connection() as db:
        for kind, identity in identities:
            if kind == "execution":
                db.execute("INSERT INTO intents VALUES(?, 'fixture', ?, ?, '{}')", (identity, identity, identity))
                db.execute("INSERT INTO orders VALUES(?, 'fixture', '2026-11-05', NULL, '{}', 'UNKNOWN', NULL, 1)",
                           (identity,))
            else:
                event, field = {"review": ("REVIEW_DRAFTED", "review_id"),
                                "strategy": ("STRATEGY_CREATED", "strategy_id")}[kind]
                db.execute("INSERT INTO journal(event_key,kind,occurred_at,payload) VALUES(?,?,?,?)",
                           (identity, event, "2026-11-05T13:00:00Z", json.dumps({field: identity})))
    return store


@pytest.mark.parametrize(("payload", "market"), [
    (command("desk-stage-executions", "--market", "US", "--intents", "[]"), "US"),
    (command("desk-submit", "--order-json", '{"market":"US"}', "--selection-json", "{}"), "US"),
    (command("desk-submit", "--order-json", "{}", "--selection-json", "{}"), "TW"),
    (command("trade-status"), "TW"), (command("protection-catalog"), "TW"),
    (command("list", market="US"), "US"),
    ({"operation": "readback", "market": "US"}, "US"), ({"operation": "readback"}, "TW"),
    ({"operation": "inventory-snapshot"}, "TW"),
    ({"operation": "us-status", "request_id": "original-request"}, "US"),
    ({"operation": "us-quote-observe", "symbol": "NVDA", "seconds": 1}, "US"),
    ({"operation": "reconnect", "market": "US"}, "US"), ({"operation": "reconnect"}, "TW"),
])
def test_explicit_and_legacy_commands_are_exact_single_dispatch(tmp_path, payload, market):
    call, dispatch = regional(tmp_path)
    assert dispatch(payload) is call.return_value
    call.assert_called_once_with(market, {k: v for k, v in payload.items() if k != "market"})
    assert list(tmp_path.iterdir()) == []


def test_id_only_reads_and_cancel_use_exact_original_market_even_without_other_owner(tmp_path):
    original = journal(tmp_path, "US", ("execution", "old-unknown"), ("review", "original-review"),
                       ("strategy", "original-protection"))
    call, dispatch = regional(tmp_path)
    for name in ("desk-order", "desk-cancel"):
        value = command(name, "--execution-id", "old-unknown")
        assert dispatch(value)["ok"]
        call.assert_called_with("US", command(name, "--execution-id", "old-unknown", "--market", "US"))
        assert "--market" not in value["request"]["argv"]
    for args in (("status", "original-review"), ("strategy-status", "original-protection"),
                 ("confirm", "original-review", "--expected-revision", "1", "--expected-digest", "fixture")):
        assert dispatch(command(*args))["ok"]
        call.assert_called_with("US", command(*args))
    assert call.call_count == 5 and not (tmp_path / "production.sqlite").exists()
    with original.connection(readonly=True) as db:
        assert tuple(db.execute("SELECT submit_stage,reconcile_required FROM orders").fetchone()) == ("UNKNOWN", 1)
        assert db.execute("SELECT count(*) FROM journal").fetchone()[0] == 2


def test_unavailable_duplicate_and_unknown_never_dispatch(tmp_path):
    journal(tmp_path, "US", ("execution", "same"))
    journal(tmp_path, "TW", ("execution", "same"))
    call, dispatch = regional(tmp_path)
    for identity, reason in (("missing", "UNKNOWN_EXECUTION"), ("same", "AMBIGUOUS_MARKET_IDENTITY")):
        assert dispatch(command("desk-cancel", "--execution-id", identity))["code"] == reason
    assert dispatch(command("desk-order", "--market", "US", "--execution-id", "same", market="TW")
                    )["code"] == "COMMAND_MARKET_MISMATCH"
    call.assert_not_called()
    for market in ("US", "TW"):
        assert dispatch(command("trade-status", "same", market=market))["ok"]
        call.assert_called_once_with(market, command("trade-status", "same"))
        call.reset_mock()
    only_tw, disabled = regional(tmp_path, ("TW",))
    assert disabled(command("desk-cancel", "--execution-id", "same"))["code"] == "AMBIGUOUS_MARKET_IDENTITY"
    only_tw.assert_not_called()
    assert dispatch(command("desk-order", "--execution-id", "same", market="US"))["ok"]
    call.assert_called_once_with("US", command("desk-order", "--execution-id", "same", "--market", "US"))


def test_unavailable_or_untrusted_journal_does_not_invent_identity_or_cross_send(tmp_path):
    (tmp_path / "production.sqlite").write_bytes(b"unreadable fixture")
    journal(tmp_path, "US", ("execution", "existing"))
    call, dispatch = regional(tmp_path)
    assert dispatch(command("desk-cancel", "--execution-id", "existing"))["code"] == "MARKET_JOURNAL_LOOKUP_UNAVAILABLE"
    call.assert_not_called()
    request = command("desk-cancel", "--market", "US", "--execution-id", "existing")
    call.side_effect = TimeoutError("dispatched; outcome unknown")
    with pytest.raises(TimeoutError):
        dispatch(request)
    call.assert_called_once_with("US", request)
    call, dispatch = regional(tmp_path, ("TW",))
    assert dispatch(request)["code"] == "US_ACCOUNT_UNAVAILABLE"
    call.assert_not_called()


def test_us_collector_has_no_tw_dependency_or_login_and_pins_both_processes(tmp_path, monkeypatch):
    state = tmp_path / "data" / "execution-runtime"
    state.mkdir(parents=True)
    journal(state, "US")
    monkeypatch.setattr(collector, "ROOT", tmp_path)
    before, used = collector.ledger()
    assert not used and before["US"]["strategies"] == 0 and before["TW"]["available"] is False
    assert not (state / "production.sqlite").exists()
    transport = Mock(return_value={"ok": True, "result": "receipt"})
    monkeypatch.setattr(collector, "request_control", transport)
    assert collector.rpc("us-quote-observe", 123, expected_market_pid=789, symbol="NVDA", seconds=1) == "receipt"
    transport.assert_called_once_with(dict(operation="us-quote-observe", market="US", expected_market_pid=789,
                                           symbol="NVDA", seconds=1), expected_pid=123, timeout=61)


def test_generic_draft_uses_versioned_codec_including_default_market(tmp_path):
    call, dispatch = regional(tmp_path)
    draft = {"owner_id": "fixture", "source": "MANUAL", "command": {
        "schema_version": 2, "account_id": "SELECTED", "trade_date": "2026-11-05", "request_id": "original",
        "intent_id": "intent", "symbol": "NVDA", "action": "Sell", "quantity": 1, "price": "200",
        "settlement_mode": "MUT", "environment": "PRODUCTION", "instrument_revision": "v1"}}
    request = command("draft", "--draft-json", json.dumps(draft))
    assert dispatch(request)["ok"]
    call.assert_called_once_with("US", request)


def test_collector_reports_disabled_market_before_dereferencing_live_fields(monkeypatch):
    from execution_runtime.market_health import unavailable_snapshot
    disabled = unavailable_snapshot("US", "US_DISABLED", None, "DISABLED", True)
    monkeypatch.setattr(collector, "rpc", lambda operation: disabled)
    with pytest.raises(RuntimeError, match="US_DISABLED"):
        collector.status()


def test_unscoped_read_can_overlap_short_journal_lock_without_dispatch_retry(tmp_path):
    import sqlite3
    from contextlib import closing
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    store = journal(tmp_path, "US", ("execution", "old"))
    call, dispatch = regional(tmp_path)
    opened = Event()
    connect = sqlite3.connect
    def observe(*args, **kwargs):
        db = connect(*args, **kwargs)
        opened.set()
        return db
    with ThreadPoolExecutor(max_workers=1) as pool, closing(connect(store.path)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sqlite3, "connect", observe)
            result = pool.submit(dispatch, command("desk-order", "--execution-id", "old"))
            assert opened.wait(3)
            writer.commit()
            assert result.result()["ok"]
    assert call.call_count == 1 and call.call_args.args[0] == "US"
