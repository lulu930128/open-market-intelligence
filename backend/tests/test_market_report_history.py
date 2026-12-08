from datetime import date, datetime
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.dispatch import discord_market_report as report
from app.jobs import market_report_history as history
from app.jobs import scheduler

NOW = datetime(2026, 10, 2, 16, tzinfo=ZoneInfo("Asia/Taipei"))
DAY = NOW.date()
@pytest.mark.parametrize("mode", ["live", "replay"])
def test_prepare_uses_final_evidence_clock_and_phase_requirements(monkeypatch, mode):
    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return NOW.replace(minute=4).astimezone(zone)
    monkeypatch.setattr(history, "datetime", Clock)
    repair = Mock(return_value=(["6199"], {"quotes": ["6199"]}))
    monkeypatch.setattr(history, "_repair", repair)
    sections = {key: {"status": "selected"} for key in ("index.TAIEX", "index.TPEX", "breadth")}
    sections["daily_rankings"] = {"status": "daily_sample"}
    research = dict(journal_read="ok", groups=[], fixed=[], missing_quotes=[])
    model = SimpleNamespace(breadth={"status": "ready"}, phase_selection=dict(sections=sections, research_summary=research))
    def freeze(db, *, local_now, **kw):
        assert repair.call_count == int(mode == "live")
        return SimpleNamespace(model=model, local_now=local_now)
    monkeypatch.setattr(history, "finalize_report", freeze)
    result = history.prepare_discord_market_report_history(Mock(), "postclose",
        NOW.astimezone(ZoneInfo("UTC")), mode)
    assert result["selection"].local_now == (NOW if mode == "replay" else NOW.replace(minute=4))
    assert result["status"] == "ready" and result["journal_count"] == 0
    assert result["repaired"] == ([] if mode == "replay" else ["6199"])
    model.breadth["status"] = "partial"
    partial = history.prepare_discord_market_report_history(Mock(), "postclose", NOW, "replay")
    assert partial["status"] == "partial" and partial["partial_sections"] == ["breadth"]
    sections["daily_rankings"]["status"] = "historical_reference"
    sections["breadth"]["status"] = "unavailable"
    assert history._missing_sections("preopen", model.phase_selection, research) == []
    assert "research_not_read" in history._missing_sections("preopen", model.phase_selection, {})
    assert "groups" in history._missing_sections("intraday", model.phase_selection, research)


def test_readonly_uses_same_helper_and_frozen_selection_without_reselection(monkeypatch):
    engine = create_engine("sqlite://")
    with Session(engine) as db:
        db.execute(text("CREATE TABLE sentinel (value INTEGER)"))
        db.commit()
        preview = Mock(return_value={"metadata": {"value_leaders": [{"stock_id": "1459"}]}})
        monkeypatch.setattr(report.templates, "build_market_overview_preview", preview)
        selector = Mock(wraps=report.build_report_selection)
        monkeypatch.setattr(report, "build_report_selection", selector)
        monkeypatch.setattr(report, "finalize_report", selector)
        monkeypatch.setattr(report, "read_stock_analysis_facts", lambda *a, **kw: ({}, {}))
        monkeypatch.setattr(report, "build_tw_stock_price_map", lambda **kw: {})
        model, _, _ = report.build_readonly_presentation(db, phase="postclose", local_now=NOW, evidence_time_mode="replay")
        selector.assert_called_once()
        frozen = report.build_report_selection(db, phase="postclose", local_now=NOW, evidence_time_mode="replay")
        selector.reset_mock()
        preview.reset_mock()
        again, _, _ = report.build_readonly_presentation(
            db, phase="postclose", local_now=NOW, evidence_time_mode="replay", selection=frozen)
        assert again.stock_radar == model.stock_radar
        selector.assert_not_called()
        preview.assert_not_called()
        with pytest.raises(Exception, match="readonly"):
            db.execute(text("INSERT INTO sentinel VALUES (1)"))
    engine.dispose()


@pytest.mark.parametrize("fails", [False, True])
def test_scheduler_prepares_first_and_failure_still_sends(monkeypatch, caplog, fails):
    events = []
    def fallback(db, *, local_now, preparation, **kw):
        assert preparation["status"] == "failed" and preparation["reason"] == "RuntimeError"
        assert preparation["scheduled_for"] and preparation["evidence_cutoff"] == local_now.isoformat()
        return SimpleNamespace(local_now=local_now)
    monkeypatch.setattr(report, "finalize_report", fallback)
    selection = object()
    def prepare(*args, **kwargs):
        events.append("prepare")
        if fails:
            raise RuntimeError("preparation unavailable")
        return dict(status="partial", selected=["1459"], attempted=["1459"], repaired=[],
                    unresolved=["1459"], selection=selection)
    def send(*args, **kwargs):
        events.append("send")
        if fails:
            assert kwargs["now"] == kwargs["selection"].local_now
        assert (kwargs.get("selection") is selection) is (not fails)
        return {"status": "sent", "sent_chunks": 1}
    monkeypatch.setattr(history, "prepare_discord_market_report_history", prepare)
    monkeypatch.setattr(scheduler, "SessionLocal", MagicMock())
    monkeypatch.setattr(report, "run_discord_market_report", send)
    scheduler.send_discord_market_report("postclose")
    assert events == ["prepare", "send"]
    if fails:
        assert "stage=history_failed" in caplog.text
        assert "stage=completed" in caplog.text
        assert not any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("opt_in", [False, True])
def test_cli_preparation_is_explicit_and_replay_time_is_shared(monkeypatch, capsys, opt_in):
    import sys
    from app.db import session
    cli = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/run-discord-market-report.py"))
    selection = object()
    prep = Mock(return_value=dict(status="ready", selected=[], attempted=[], repaired=[], unresolved=[], results=[], selection=selection))
    send = Mock(return_value={"status": "sent"})
    monkeypatch.setattr(history, "prepare_discord_market_report_history", prep)
    monkeypatch.setattr(report, "run_discord_market_report", send)
    monkeypatch.setattr(session, "SessionLocal", MagicMock())
    argv = ["report", "--confirm-live-send", "--evidence-time-mode", "replay", "--now", NOW.isoformat()]
    if opt_in:
        argv.append("--prepare-history")
    monkeypatch.setattr(sys, "argv", argv)
    assert cli["main"]() == 0
    assert send.call_args.kwargs["now"] == NOW
    if opt_in:
        assert prep.call_args.args[2] == NOW
        assert prep.call_args.kwargs["evidence_time_mode"] == "replay"
        assert send.call_args.kwargs["selection"] is selection
        assert "history_preparation" in capsys.readouterr().out
    else:
        prep.assert_not_called()


def test_dispatch_read_module_cannot_reach_history_write_owner():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(report))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith(("app.jobs", "app.market.backfill", "app.sources", "app.market.providers"))
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
            assert not name.startswith(("backfill_", "prepare_", "fetch_", "persist_"))
            assert name not in {"commit", "flush", "add", "add_all"}


def test_cli_prepare_only_never_sends(monkeypatch):
    import sys
    from app.db import session
    cli = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/run-discord-market-report.py"))
    monkeypatch.setattr(history, "prepare_discord_market_report_history", Mock(return_value={
        "status": "partial", "selection": object(), "unresolved": ["fixture"]}))
    sender = Mock(side_effect=AssertionError("must not send"))
    monkeypatch.setattr(report, "run_discord_market_report", sender)
    monkeypatch.setattr(session, "SessionLocal", MagicMock())
    monkeypatch.setattr(sys, "argv", ["report", "--prepare-only", "--evidence-time-mode", "replay", "--now", NOW.isoformat()])
    assert cli["main"]() == 2
    sender.assert_not_called()


def test_failed_preparation_cannot_silently_move_to_next_trading_date(monkeypatch):
    ticks = iter((NOW, NOW.replace(day=3)))
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=lambda zone: next(ticks)))
    monkeypatch.setattr(scheduler, "SessionLocal", MagicMock())
    monkeypatch.setattr(history, "prepare_discord_market_report_history", Mock(side_effect=RuntimeError("failed")))
    send = Mock()
    monkeypatch.setattr(report, "run_discord_market_report", send)
    with pytest.raises(RuntimeError, match="REPORT_DATE_CHANGED"):
        scheduler.send_discord_market_report("postclose")
    send.assert_not_called()
