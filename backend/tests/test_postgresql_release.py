from datetime import date
import json
from pathlib import Path
from uuid import uuid4

import pytest


def test_capture_time_requires_unique_offset_evidence(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from omi_postgres_publish import quote_clock

    wall = "2026-07-28 09:05:00"
    def infer(payload, captured=wall, scheduled=wall, quote=None):
        return quote_clock((42, captured, wall, wall, json.dumps(payload), "2026-07-28",
                            "09:05", scheduled, quote))

    assert infer({})[-1] == "unknown"
    assert infer({"nested": [wall + "+08:00"]})[-1] == "Asia/Taipei"
    assert infer({"timestamp": wall + "Z"})[-1] == "UTC"
    assert infer({"both": [wall + "+08:00", wall + "Z"]})[-1] == "unknown"
    assert infer({}, captured=wall + "+08:00")[-1] == "explicit"
    with pytest.raises(ValueError, match="schedule"):
        infer({}, scheduled="2026-07-28 09:06:00")
    with pytest.raises(ValueError, match="exchange"):
        infer({}, quote=wall)


def test_unknown_time_is_excluded_from_replay(monkeypatch):
    from unittest.mock import MagicMock
    from app.market import quote_contract_capture as capture

    db = MagicMock()
    row = MagicMock(capture_slot=capture.TAIWAN_QUOTE_CONTRACT_SLOTS[0], captured_at=None,
                    capture_status="captured", payload_json="unusable legacy evidence")
    db.query.return_value.filter.return_value.filter.return_value.order_by.return_value.all.return_value = [row]
    monkeypatch.setattr(capture, "_get_stock", lambda *_: None)
    result = capture.get_taiwan_quote_contract_replay(db=db, stock_id="2330", trade_date=date(2026, 7, 28))
    first = result["snapshots"][0]
    assert first["quote"] is None and first["semantic_reason"] == "capture_time_unknown"
    assert not first["semantic_ready"]


def test_cutover_fails_closed_and_isolated_urls_stay_isolated(tmp_path, monkeypatch):
    from app import config
    from app.db import postgres_profile
    target = tmp_path / "original.db"
    monkeypatch.setattr(config, "DEFAULT_DB_PATH", target)
    expected = uuid4()
    freeze = tmp_path / ".omi-pg-freeze"
    freeze.write_text(str(expected))
    options = dict(database_url=f"sqlite:///{target.as_posix()}", _env_file=None)
    with pytest.raises(RuntimeError, match="IN_PROGRESS"):
        config.Settings(**options)
    marker = tmp_path / ".omi-primary-publication"
    marker.write_text(str(uuid4()))
    with pytest.raises(RuntimeError, match="ID_MISMATCH"):
        config.Settings(**options)
    marker.write_text(str(expected))
    with pytest.raises(RuntimeError, match="PROFILE_UNAVAILABLE"):
        config.Settings(**options)
    monkeypatch.setattr(postgres_profile, "load_profile",
                        lambda _: (expected, "postgresql+psycopg://writer@localhost/test",
                                   "postgresql+psycopg://maintenance@localhost/test"))
    bound = config.Settings(**options)
    assert bound.postgres_publication_id == expected
    assert "writer@" not in repr(bound)
    isolated = config.Settings(database_url="sqlite:///:memory:", _env_file=None)
    assert isolated.postgres_publication_id is None and isolated.postgres_journal_maintenance_url is None
