"""Local release binding. No passwords in dotenv, process arguments or Docker Config."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID

from sqlalchemy import URL


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows user profile required")
    buffer = ctypes.create_string_buffer(data)
    src = _Blob(len(data), ctypes.addressof(buffer))
    dst = _Blob()
    api = ctypes.windll.crypt32
    operation = api.CryptProtectData if protect else api.CryptUnprotectData
    try:
        if not operation(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
            raise RuntimeError("Local database profile inaccessible")
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(buffer, 0, len(data))
        if dst.data:
            ctypes.memset(dst.data, 0, dst.size)
            ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def seal(profile: dict) -> bytes:
    return _dpapi(json.dumps(profile).encode(), protect=True)


def local_port(container: str) -> int:
    if not re.fullmatch("[a-f0-9]{64}", container) or os.environ.get("DOCKER_HOST"):
        raise RuntimeError("Local Docker Desktop required")
    def docker(*args):
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=12,
                              check=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
    if not docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").startswith("npipe://"):
        raise RuntimeError("Local Docker Desktop required")
    binding = docker("port", container, "5432/tcp")
    match = re.fullmatch(r"127\.0\.0\.1:(\d+)", binding)
    if not match or not 0 < int(match[1]) <= 65535:
        raise RuntimeError("PostgreSQL local binding unavailable")
    return int(match[1])


def load_profile(path: Path):
    try:
        profile = json.loads(_dpapi(path.read_bytes(), protect=False))
        publication = UUID(profile["publication"])
        port = local_port(profile["container"])
        def url(key):
            login = profile[key]
            return URL.create("postgresql+psycopg", username=login["user"], password=login["password"],
                              host="127.0.0.1", port=port, database=profile["database"],
                              query={"connect_timeout": "8", "hostaddr": "127.0.0.1"}).render_as_string(
                                  hide_password=False)
        return publication, url("writer"), url("maintenance")
    except Exception:
        raise RuntimeError("POSTGRESQL_LOCAL_PROFILE_UNAVAILABLE") from None
