"""Regression checks for per-run scratch, historical inputs and directory ownership."""
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from scripts.validation import pytest_workspace, workspace


check_source = runpy.run_path(str(workspace.ROOT / "scripts/check-test-output.py"))["check_source"]


def test_run_is_required_and_scoped_to_this_checkout(tmp_path, monkeypatch):
    run = workspace.project_run()
    assert workspace.run_output("suite", "receipt.json") == run / "suite" / "receipt.json"
    assert workspace.run_output(tmp_path / "own") == tmp_path / "own"
    for wrong in (run, "..", run.parent / ("run-" + "a" * 32), workspace.ROOT / "docs"):
        with pytest.raises(ValueError):
            workspace.run_output(wrong)
    for wrong in ("", ".", str(run.parent), str(tmp_path), str(tmp_path / ("run-" + "a" * 32))):
        monkeypatch.setenv("PROJECT_TEST_TEMP", wrong)
        with pytest.raises(RuntimeError):
            workspace.project_run()


def test_child_windows_folders_are_expanded_without_inheriting_other_settings(monkeypatch):
    monkeypatch.setenv("SystemDrive", "%SystemDrive%")
    monkeypatch.setenv("ProgramData", r"%SystemDrive%\ProgramData")
    monkeypatch.setenv("UNRELATED_TEST_SETTING", "excluded")
    env = workspace.windows_test_env()
    assert set(env) == {"SystemRoot", "WINDIR", "SystemDrive", "ProgramData", "TEMP", "TMP", "TMPDIR"}
    assert env["SystemDrive"] == Path(env["SystemRoot"]).drive
    assert Path(env["ProgramData"]) == Path(env["SystemRoot"]).parent / "ProgramData"
    assert all("%" not in env[key] for key in ("SystemDrive", "ProgramData"))
    assert all(Path(env[k]) == workspace.project_run() for k in ("TEMP", "TMP", "TMPDIR"))


def test_pytest_must_not_clear_existing_or_unscoped_files(tmp_path):
    sentinel = tmp_path / "keep"
    sentinel.write_text("protected")
    for path in (tmp_path, workspace.project_run(), workspace.ROOT):
        config = SimpleNamespace(option=SimpleNamespace(basetemp=str(path)))
        with pytest.raises(pytest.UsageError):
            pytest_workspace.pytest_configure(config)
    assert sentinel.read_text() == "protected"
    fresh = SimpleNamespace(option=SimpleNamespace(basetemp=None))
    pytest_workspace.pytest_configure(fresh)
    base = Path(fresh.option.basetemp)
    assert base.parent == workspace.project_run() and not base.exists()


@pytest.mark.parametrize("option", ["xmlpath", "log_file"])
def test_explicit_report_paths_stay_inside_current_run(option, tmp_path, monkeypatch):
    def scoped(value):
        config = SimpleNamespace(option=SimpleNamespace(basetemp=None, **{option: value}))
        pytest_workspace.pytest_configure(config)
        return Path(getattr(config.option, option))

    assert scoped("reports/validation.out") == workspace.run_output("reports/validation.out")
    monkeypatch.setenv("OMI_OUTSIDE_RUN", str(workspace.ROOT))
    for path in (str(workspace.ROOT / "receipt"), "$OMI_OUTSIDE_RUN/receipt", str(tmp_path)):
        with pytest.raises(pytest.UsageError):
            scoped(path)


def test_linked_output_rejected_and_only_pytest_sibling_alias_released(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    target = suite / "case0"
    target.mkdir()
    sentinel = target / "keep"
    sentinel.touch()
    unrelated = suite / "othercurrent"
    alias = suite / "casecurrent"
    try:
        try:
            alias.symlink_to(target, target_is_directory=True)
            unrelated.symlink_to(tmp_path, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Directory symlinks unavailable: {exc}")
        with pytest.raises(ValueError):
            workspace.run_output(alias, "forbidden")
        assert pytest_workspace.release_numbered_aliases(suite) == 1
        assert not alias.is_symlink() and unrelated.is_symlink() and sentinel.exists()
    finally:
        for link in (alias, unrelated):
            if link.is_symlink():
                link.unlink()


def test_new_playwright_suite_must_reuse_paths_and_reporters():
    config = "frontend/playwright.new.config.ts"
    good = """
        import { playwrightPaths } from "./scripts/test-workspace.cjs";
        const paths = playwrightPaths("new");
        export default defineConfig({ outputDir: paths.outputDir,
            reporter: [["json", {outputFile: paths.jsonFile}], ["html", {outputFolder: paths.reportDir}]] });
    """
    assert not check_source(config, good)
    for bad in ("export default defineConfig({})", *(good.replace(f"paths.{key}", "process.cwd()")
              for key in ("outputDir", "jsonFile", "reportDir"))):
        assert check_source(config, bad)


@pytest.mark.parametrize("directory", [".tmp", "tmp", "暫存區", "docs/exec-plans", "test-results"])
def test_historical_or_shared_tree_is_never_a_new_output(directory):
    for name, source in (
        ("scripts/test-new.ps1", f"Join-Path $repo '{directory}/new'"),
        ("backend/tests/test_new.py", f'folder = ROOT / "{directory}"'),
        ("frontend/e2e/new.ts", f'page.screenshot({{path: "../{directory}/image.png"}})'),
    ):
        assert check_source(name, source)
    assert check_source("scripts/new.py", "TemporaryDirectory(dir=ROOT)")
    assert not check_source("scripts/new.py", 'atomic = output.with_suffix(".tmp")')
