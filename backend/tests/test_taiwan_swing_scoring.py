"""Snapshot integrity, rotation order and rejection of stale read-ahead."""
from concurrent.futures import Future, ProcessPoolExecutor
from datetime import date
import importlib
import multiprocessing
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest


def _reader_probe():
    sample = importlib.import_module("app.test_screening_reader_sample")
    return sample.VALUE, "_omi_owned_release" in sys.modules, sys.meta_path[0].verified


@pytest.mark.skipif(sys.platform != "win32", reason="Windows redirected Runner control")
def test_control_reader_can_stay_blocked_while_score_interpreter_starts(tmp_path):
    # The first child must make progress before any further Runner command.
    # Confirm the original control stream also survives the detachment.
    script = tmp_path / "control_reader.py"
    script.write_text("""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing, os, sys, threading

if __name__ == "__main__":
    sys.path[:0] = sys.argv[1:3]
    from app.owned_uvicorn import detach_child_stdin
    assert sys.stdin.readline().strip() == "boot"
    assert detach_child_stdin()
    commands = []
    reader = threading.Thread(target=lambda: commands.append(sys.stdin.readline().strip()))
    reader.start()
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        assert pool.submit(os.getpid).result(timeout=15) != os.getpid()
        print("reader started", flush=True)
    reader.join(15)
    assert commands == ["finish"]
""", encoding="utf-8")
    root = Path(__file__).resolve().parents[2]
    with subprocess.Popen([sys.executable, "-I", "-S", "-B", str(script), str(root / "backend"),
                           str(root / ".venv/Lib/site-packages")],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          creationflags=subprocess.CREATE_NO_WINDOW) as child:
        from threading import Thread
        lines = []
        reader = Thread(target=lambda: lines.append(child.stdout.readline().strip()), daemon=True)
        reader.start()
        child.stdin.write("boot\n")
        child.stdin.flush()
        reader.join(15)
        started = lines == ["reader started"]
        if child.poll() is None:
            child.stdin.write("finish\n")
            child.stdin.flush()
        try:
            assert child.wait(20) == 0, child.stderr.read()
        finally:
            if child.poll() is None:
                child.kill()
        assert started


def test_spawn_uses_parent_snapshot_without_runner_authority(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    import owned_backend_entry as entry
    monkeypatch.setattr(entry, "ROOT", tmp_path)
    folder = tmp_path / "backend" / "app"
    folder.mkdir(parents=True)
    path = folder / "test_screening_reader_sample.py"
    path.write_text("VALUE = 17", encoding="utf-8")
    snapshot = entry.ApplicationSource()
    with pytest.raises(RuntimeError):
        snapshot.reader_initializer()
    snapshot.verified = True  # Only the above synthetic file is in this fixture.
    path.write_text("VALUE = 18", encoding="utf-8")
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                             initializer=snapshot.reader_initializer()) as pool:
        assert pool.submit(_reader_probe).result(timeout=25) == (17, False, False)
    assert snapshot.verified
    snapshot.entry_digest = b"changed"
    with pytest.raises(RuntimeError, match="READER_ENTRY_CHANGED"):
        snapshot.reader_initializer()


def test_ordered_window_does_not_submit_on_pause_or_evaluate_saved_claims(monkeypatch):
    from app.jobs import taiwan_swing_scoring as owner
    from app.config import settings

    entries = []
    class Pool:
        def __init__(self, **kw):
            assert kw["max_workers"] == 2
        def submit(self, operation, publication, symbol, basis, cutoff, frozen):
            entries.append(symbol)
            return Future()
        def shutdown(self, *, wait, cancel_futures):
            assert wait and cancel_futures
            entries.append("closed")

    monkeypatch.setattr("app.jobs.postgres_readers.ProcessPoolExecutor", Pool)
    monkeypatch.setattr(owner.os, "cpu_count", lambda: 8)
    monkeypatch.setitem(sys.modules, "_omi_owned_release", SimpleNamespace(
        verified=True, reader_stdin_detached=True, reader_initializer=lambda: None))
    monkeypatch.setattr(settings, "postgres_publication_id", uuid4())
    monkeypatch.setattr(settings, "taiwan_swing_research_score_workers", 2)
    records = {"A": {}, "B": {"observation_assessment": {"checkpoint_projection": True}},
               "C": {"observation_assessment": {"stock_id": "C"}}, "D": {}, "E": {}}
    stats = {}
    admitted = True
    scores = owner.ordered_scores(list(records), basis=date(2026, 11, 27), frozen_policy=None,
        records=records, enabled=True, can_submit=lambda: admitted, stats=stats)
    assert next(scores)[0] == "A"
    assert entries == ["A", "B"]
    assert next(scores)[0] == "B"
    assert next(scores) == ("C", None)
    admitted = False
    assert next(scores)[0] == "D"
    scores.close()
    assert entries == ["A", "B", "D", "closed"] and stats["read_submitted"] == 3
    sys.modules["_omi_owned_release"].reader_stdin_detached = False
    fallback = owner.ordered_scores(list(records), basis=date(2026, 11, 27), frozen_policy=None,
        records=records, enabled=True, can_submit=lambda: True, stats={})
    assert list(fallback) == [(s, None) for s in records]
    monkeypatch.delitem(sys.modules, "_omi_owned_release")
    ordinary = owner.ordered_scores(list(records), basis=date(2026, 11, 27), frozen_policy=None,
        records=records, enabled=True, can_submit=lambda: True, stats={})
    assert list(ordinary) == [(s, None) for s in records]


def test_superseded_or_failed_projection_returns_to_canonical_evaluation(monkeypatch):
    from app.jobs import taiwan_swing_scoring as owner
    from app.market import price_map_snapshot_repository as repo, technical_parameters
    monkeypatch.setattr(technical_parameters, "get_technical_analysis_parameters", lambda: SimpleNamespace(revision="T"))
    monkeypatch.setattr(repo, "read_price_map_external_revision", lambda: "C")
    monkeypatch.setattr(repo, "read_input_revisions", lambda db, symbols: {"2330": 12})
    good = dict(stock_id="2330", basis_date="2026-11-27", settings_revision="S",
                technical_parameter_revision="T", input_revision=12, external_revision="C")
    stats = dict(read_used=0)
    def take(result):
        task = Future()
        if result is None:
            task.set_exception(RuntimeError("reader"))
        else:
            task.set_result((result, 1.25))
        return owner.consume_score(None, task, stock_id="2330", basis=date(2026, 11, 27),
                                   frozen_policy=SimpleNamespace(revision="S"), stats=stats)
    assert take(good) == good
    for key in good:
        assert take({**good, key: "changed"}) is None
    assert take(None) is None
    assert stats["read_used"] == 1 and stats["read_changed"] == 6 and stats["read_failed"] == 1
