import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import DEFAULT_COLD_STORAGE_ROOT, Settings, settings
from app.us_market import ownership_13f_manifest as manifest
from app.us_market.ownership_13f_storage import cold_target, holdings_read_path, mark_verified, staged_holdings_path
from app.us_market.sec_ownership import archive


def test_interrupted_copy_conflict_and_replay(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"original")
    target = tmp_path / "other" / "target"
    digest = archive.file_sha256(source)

    def interrupt(stream, output, size):
        output.write(stream.read(2))
        raise InterruptedError("fixture")

    with monkeypatch.context() as patch:
        patch.setattr(archive.shutil, "copyfileobj", interrupt)
        with pytest.raises(InterruptedError):
            archive.verified_copy(source, target, digest, True)
    assert not target.exists() and not list(target.parent.iterdir())
    assert archive.verified_copy(source, target, digest, True) == "copied"
    assert archive.verified_copy(source, target, digest, True) == "already_verified"
    target.write_bytes(b"conflict")
    with pytest.raises(ValueError, match="conflict"):
        archive.verified_copy(source, target, digest, True)
    assert target.read_bytes() == b"conflict"
    assert archive.file_sha256(source) == digest


def test_verified_legacy_read_and_unmounted_fallback(tmp_path_factory, monkeypatch):
    # Leave room on Windows for a full release hash and the atomic copy name.
    tmp_path = tmp_path_factory.mktemp("f")
    cold = tmp_path / "cold"
    (cold / "fundamentals").mkdir(parents=True)
    legacy = tmp_path / "warehouse"
    part = SimpleNamespace(period_key="2024JANFEB", source_sha256="a"*64)
    source = legacy / "period_key=2024JANFEB" / ("release=" + part.source_sha256) / "holdings.parquet"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"abcd")
    part.holdings_path = str(source)
    part.holdings_sha256 = archive.file_sha256(source)
    part.file_size_bytes = 4
    monkeypatch.setattr(settings, "omi_cold_storage_root", cold)
    monkeypatch.setattr(settings, "us_sec_13f_warehouse_path", legacy)
    monkeypatch.setattr(settings, "us_sec_13f_cold_enabled", True)
    staged = staged_holdings_path(part)
    assert holdings_read_path(part) == source
    archive.verified_copy(source, staged, part.holdings_sha256, True)
    assert holdings_read_path(part) == source
    mark_verified(staged, part.holdings_sha256)
    assert holdings_read_path(part) == staged
    staged.write_bytes(b"short")
    assert holdings_read_path(part) == source
    cold.rename(tmp_path / "unplugged")
    assert holdings_read_path(part) == source and not cold.exists()
    monkeypatch.setattr(settings, "omi_cold_storage_root", Path("relative-hdd"))
    with pytest.raises(ValueError, match="Absolute"):
        cold_target("fundamentals")
    assert not Path("relative-hdd").exists()


def test_updated_manifest_has_verifiable_versions(tmp_path, monkeypatch):
    (tmp_path / "raw").mkdir()
    monkeypatch.setattr(settings, "omi_cold_storage_root", tmp_path)
    monkeypatch.setattr(settings, "us_sec_13f_cold_enabled", True)
    monkeypatch.setattr(settings, "us_sec_user_agent", "fixture fixture@example.com")
    page = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
    for period in ("2023q4", "2024q1"):
        html = f'<a href="/files/structureddata/data/form-13f-data-sets/{period}_form13f.zip">form13f</a>'
        monkeypatch.setattr(manifest.sec_provider, "fetch_sec_13f_dataset_manifest_html", lambda **_: (html, page))
        manifest.refresh_13f_manifest()
        path = manifest.manifest_cache_path()
        receipt = manifest.preserve_manifest(path, path.parent, stage=False)
        assert receipt["sha256"] == archive.file_sha256(path)
        assert manifest.load_cached_13f_manifest()["entries"][0]["period_key"] == period.upper()
    snapshots = list((path.parent / "manifests").glob("*.json"))
    assert {json.loads(p.read_bytes())["entries"][0]["period_key"] for p in snapshots} == {"2023Q4", "2024Q1"}

def test_isolated_db_does_not_inherit_production_hdd(tmp_path):
    fields = dict(_env_file=None, database_url="sqlite:///:memory:", us_sec_13f_cold_enabled=True)
    assert not Settings(**fields, omi_cold_storage_root=DEFAULT_COLD_STORAGE_ROOT).us_sec_13f_cold_enabled
    assert Settings(**fields, omi_cold_storage_root=tmp_path).us_sec_13f_cold_enabled
