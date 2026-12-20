"""Guard OMI validation sources against reintroducing shared or historical output paths."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("scripts", "backend/tests", "frontend/scripts", "frontend/e2e",
           "execution_kgi_simulator", "execution_manual_mock")
EXTENSIONS = {".py", ".ps1", ".ts", ".js", ".cjs", ".mjs", ".mts", ".cts"}
CONFIG = re.compile(r"playwright(?:\.[\w-]+)*\.config\.[cm]?[tj]s$")
# Match directory components, not atomic *.tmp suffixes used by product writers.
LEGACY = re.compile(r"""(?:['"@/\\\x60])(?:\.?tmp|暫存區|test-results|playwright-report|docs[/\\]exec-plans)(?=[/\\'"\x60])""", re.I)
BAD_TEMP_PARENT = re.compile(
    r"\b(?:mkdtemp|TemporaryDirectory|NamedTemporaryFile)\s*\([^)]*\bdir\s*=\s*"
    r"(?:(?:ROOT|PROJECT_ROOT|REPO_ROOT)\b|Path\(__file__\))", re.S)
# Inputs are deliberately pinned. Do not exempt whole test modules.
INPUTS = {
    "scripts/backup-omi-sqlite.py": {
        'for folder in (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp", "."):'
    },
    "scripts/diagnostics/quote_quality_acceptance.py": {'SAVED = ROOT / "docs/exec-plans/active"'},
    "backend/tests/test_us_trade_lifecycle.py": {'/ "docs/exec-plans/active/us-stop-quote-evidence-20261204/REGULAR.json"'},
    "backend/tests/test_r1c_backup_supervisor.py": {
        f'ROOT / ".tmp/g5a-preflight-20261009/backup/configured-canonical-20261009.sqlite3.partial{suffix}",'
        for suffix in ("", "-journal")
    },
    "backend/tests/test_cold_rollout.py": {'assert not (tmp_path / "tmp").exists()'},
}


def source_files(root: Path):
    yield from (p for p in (root / "frontend").glob("playwright*") if CONFIG.fullmatch(p.name) and not linked(p))
    folders = [root / relative for relative in SOURCES]
    folders.extend(p / "tests" for p in root.glob("execution*") if p.name not in SOURCES)
    for folder in folders:
        if not folder.is_dir() or linked(folder) or linked(folder.parent):
            continue
        for parent, names, files in os.walk(folder):
            names[:] = [n for n in names if not n.startswith(".") and n not in
                        {"node_modules", "__pycache__", "temp", "tmp"} and not linked(Path(parent, n))]
            for name in files:
                path = Path(parent, name)
                if path.suffix in EXTENSIONS and not linked(path):
                    yield path


def linked(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_source(relative: str, text: str) -> list[str]:
    errors = []
    if CONFIG.fullmatch(Path(relative).name):
        if not re.search(r"""from\s+['"]\./scripts/test-workspace\.cjs['"]""", text) or not re.search(
                r"\bconst\s+paths\s*=\s*playwrightPaths\(", text):
            errors.append("use playwrightPaths from scripts/test-workspace.cjs")
        for option, member in (("outputDir", "outputDir"), ("outputFolder", "reportDir"), ("outputFile", "jsonFile")):
            values = re.findall(rf"\b{option}\s*:\s*([^,}}\n]+)", text)
            if (option == "outputDir" and not values) or any(v.strip() != f"paths.{member}" for v in values):
                errors.append(f"{option} must use paths.{member}")
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if line.startswith(("#", "//", "*")) or line in INPUTS.get(relative, set()):
            continue
        # Windows child environments use the literal TMP key. File suffixes do not name directories.
        line = re.sub(r"""['"]TMP['"]""", "", line)
        line = re.sub(r"""(?:with_suffix\(|suffix=|\+\s*|\.part["'],\s*)['"]\.tmp['"]""", "", line)
        if LEGACY.search(line):
            errors.append(f"line {line_number} uses a shared output path")
    if relative.endswith(".py") and BAD_TEMP_PARENT.search(text):
        errors.append("use the scoped temporary directory, not a checkout path")
    return [f"{relative}: {error}" for error in errors]


def main() -> int:
    count = configs = 0
    issues = []
    for path in source_files(ROOT):
        relative = path.relative_to(ROOT).as_posix()
        # Both files embed forbidden snippets to define or test this policy.
        if relative in ("scripts/check-test-output.py", "backend/tests/architecture/test_validation_outputs.py"):
            continue
        count += 1
        if CONFIG.fullmatch(path.name):
            configs += 1
        issues.extend(check_source(relative, path.read_text(encoding="utf-8-sig")))
    if not configs:
        issues.append("missing frontend Playwright configs")
    for issue in issues:
        print(issue, file=sys.stderr)
    print(f"Test output policy: {count} sources, {configs} Playwright configs, {len(issues)} issues")
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(main())
