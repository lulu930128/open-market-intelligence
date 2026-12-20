"""Paths for disposable OMI validation only. Never create a fallback in the checkout."""
from __future__ import annotations

import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]


def project_run() -> Path:
    """Require the current checkout's existing, unlinked, per-run directory."""
    run = Path(os.environ.get("PROJECT_TEST_TEMP", ""))
    if (not run.is_absolute() or run.parent != ROOT / "temp"
            or not re.fullmatch(r"run-[0-9a-f]{32}", run.name, re.I)
            or not run.is_dir() or run.resolve(strict=True) != run):
        raise RuntimeError("Run OMI validation through ProjectTestTemp.ps1 or scripts/run-safe-validation.ps1")
    return run


def run_output(*parts: str | Path) -> Path:
    """Return a child only. Existing links cannot redirect writes to another location."""
    run = project_run()
    output = run.joinpath(*parts)
    if (output == run or not output.is_relative_to(run) or ".." in output.parts
            or output.resolve() != output):
        raise ValueError("Output must be a child of PROJECT_TEST_TEMP without links")
    return output


def windows_test_env() -> dict[str, str]:
    """Allow only system locations and this run's scratch in an isolated test child."""
    run = str(project_run())
    system = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    if not system.is_absolute() or not re.fullmatch(r"[a-z]:", system.drive, re.I) or "%" in str(system):
        raise RuntimeError("Expanded Windows system path required")
    common = Path(os.environ.get("ProgramData", ""))
    if not common.is_absolute() or common.drive.upper() != system.drive.upper() or "%" in str(common):
        common = Path(system.anchor) / "ProgramData"
    return {"SystemRoot": str(system), "WINDIR": str(system), "SystemDrive": system.drive,
            "ProgramData": str(common), "TEMP": run, "TMP": run, "TMPDIR": run}
