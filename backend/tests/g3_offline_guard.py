"""Process-local guard for G3 evidence runs; never changes application settings."""

import sys
import re
from urllib.parse import parse_qs, unquote, urlsplit
from pathlib import Path


def install():
    from unittest.mock import patch
    from pydantic_settings.sources import DotEnvSettingsSource
    # Suppress implicit Settings dotenv reads before importing any app module.
    patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}).start()
    install_io_guard()


def install_io_guard():
    """The backup fixture denies dotenv opens itself and uses stdlib only."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts.validation.workspace import project_run
    run = project_run()

    def audit(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise RuntimeError(f"G3 offline guard denied {event}")
        if event == "sqlite3.connect":
            value = str(args[0])
            if value == ":memory:":
                return
            name, _, query = value.partition("?")
            if re.fullmatch(r"file:omi_[a-z_]+_[0-9a-f]{32}", name) and parse_qs(query).get("mode") == ["memory"]:
                return
            if value.startswith("file:"):
                uri = urlsplit(value)
                if uri.netloc or uri.fragment:
                    raise RuntimeError("G3 offline guard requires a local SQLite URI")
                value = unquote(uri.path)
                if sys.platform == "win32" and re.match(r"^/[A-Za-z]:/", value):
                    value = value[1:]
            path = Path(value)
            if run not in path.parents or ".." in path.parts or path.resolve() != path:
                raise RuntimeError("G3 offline guard requires a disposable database path")
            if "data" in path.parts or path.name.startswith("open_market_intelligence"):
                raise RuntimeError("G3 offline guard denied persistent database")

    sys.addaudithook(audit)


if __name__ == "__main__":
    install()
    import pytest

    raise SystemExit(pytest.main(sys.argv[1:]))
