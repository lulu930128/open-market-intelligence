"""Atomic archive metadata and the host filesystem's process-lifetime maintenance lock."""

from contextlib import contextmanager
from hashlib import file_digest
import json
import os
from uuid import uuid4


def atomic_json(path, data):
    temp = path.with_name("." + path.name + "." + uuid4().hex + ".tmp")
    with temp.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def file_hash(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


@contextmanager
def publication_lock(root):
    import msvcrt

    with (root / ".market-history.lock").open("a+b") as f:
        if f.tell() == 0:
            f.write(b"1")
            f.flush()
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
