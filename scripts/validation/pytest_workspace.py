"""Scope pytest's destructive --basetemp and leave the run eligible for retention."""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from .workspace import run_output


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # pytest will recursively clear an existing --basetemp. Never give it an
    # existing path, the run root, or a path outside the current isolated run.
    requested = config.option.basetemp or f"pytest-{uuid4().hex}"
    try:
        base = run_output(requested)
    except (ValueError, RuntimeError, OSError) as exc:
        raise pytest.UsageError(str(exc)) from exc
    if base.exists() or base.is_symlink():
        raise pytest.UsageError("Use a new pytest --basetemp below PROJECT_TEST_TEMP")
    config.option.basetemp = str(base)
    # The JUnit plugin expands variables again when opening the file. Resolve
    # them before validating, and never let either reporter occupy basetemp.
    for option in ("xmlpath", "log_file"):
        value = getattr(config.option, option, None)
        if option == "log_file" and not value and hasattr(config, "getini"):
            value = config.getini("log_file")
        if not value:
            continue
        try:
            report = run_output(os.path.expanduser(os.path.expandvars(value)))
        except (ValueError, RuntimeError, OSError) as exc:
            raise pytest.UsageError(str(exc)) from exc
        if (report.exists() or report.is_relative_to(base) or base.is_relative_to(report)
                or os.path.expandvars(str(report)) != str(report)):
            raise pytest.UsageError(f"Use a new {option} below PROJECT_TEST_TEMP outside pytest basetemp")
        setattr(config.option, option, str(report))


def release_numbered_aliases(base: Path) -> int:
    """Unlink only pytest's sibling aliases. Never follow a link to remove its target."""
    if not base.is_dir() or base.resolve() != base:
        return 0
    removed = 0
    for alias in base.glob("*current"):
        if not alias.is_symlink():
            continue
        target = alias.resolve()
        prefix = alias.name.removesuffix("current")
        if (target.parent == base and target.name.startswith(prefix)
                and target.name[len(prefix):].isdecimal() and target.is_dir()):
            alias.unlink()
            removed += 1
    return removed


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    # The shared cleaner deliberately skips *any* tree with reparse points.
    # Test directories and evidence are retained, including failures.
    release_numbered_aliases(run_output(session.config.option.basetemp))
