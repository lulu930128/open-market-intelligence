"""Per-publication workspaces for history capture and index maintenance."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory


def history_staging(project_root: Path, *, prefix: str) -> TemporaryDirectory[str]:
    """Keep live CSV and DuckDB scratch on the checked local volume, outside test retention."""
    if prefix not in ("cold-index-", "rolling-", "cold-"):
        raise ValueError("Invalid history staging prefix")
    if not project_root.is_absolute() or project_root.resolve(strict=True) != project_root:
        raise ValueError("Invalid history project root")
    staging = project_root / "data" / "market-history-staging"
    for folder in (staging.parent, staging):
        folder.mkdir(exist_ok=True)
        if folder.resolve(strict=True) != folder:
            raise ValueError("Redirected history staging directory")
    return TemporaryDirectory(dir=staging, prefix=prefix)
