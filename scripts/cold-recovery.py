"""Create or restore a private, checksummed cold-store image. Never replace an existing file."""

from pathlib import Path
from hashlib import sha256, file_digest
import argparse
import json
import os
import time
from uuid import uuid4


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def scan(root):
    for path in sorted(root.rglob("*")):
        if path.resolve(strict=True) != path:
            raise ValueError("Redirected path")
        if path.is_file() and not path.name.endswith(
            (".lock", ".partial", ".part", ".tmp")
        ):
            yield path.relative_to(root)


def transfer(source, target, expected=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve(strict=True) != source or target.resolve() != target:
        raise ValueError("Redirected file")
    st = source.stat()
    if expected and (
        expected["bytes"] != st.st_size or st.st_mtime_ns != expected["mtime_ns"]
    ):
        raise ValueError("Source changed")
    h = sha256()
    if target.exists():
        hvalue = digest(source)
    else:
        tmp = target.parent / (uuid4().hex + ".partial")
        with source.open("rb") as f, tmp.open("xb") as out:
            while data := f.read(4 * 1024 * 1024):
                h.update(data)
                out.write(data)
            out.flush()
            os.fsync(out.fileno())
        hvalue = h.hexdigest()
        if expected and hvalue != expected["sha256"]:
            raise ValueError("Damaged source")
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.link(tmp, target)
        tmp.unlink()
    result = dict(bytes=st.st_size, mtime_ns=st.st_mtime_ns, sha256=hvalue)
    if (
        (expected and result != expected)
        or target.stat().st_mtime_ns != st.st_mtime_ns
        or digest(target) != hvalue
    ):
        raise ValueError(f"Recovery mismatch {source.name}")
    if (
        source.stat().st_mtime_ns != st.st_mtime_ns
        or source.stat().st_size != st.st_size
    ):
        raise ValueError("Concurrent source modification")
    return result


def image(source, dest, restore_sha=None, *, base=None, base_sha=None):
    if (
        source.resolve(strict=True) != source
        or dest.resolve() != dest
        or source.is_relative_to(dest)
        or dest.is_relative_to(source)
    ):
        raise ValueError("Untrusted root")
    if not restore_sha and source.stat().st_dev == Path(dest.anchor).stat().st_dev:
        raise ValueError("Independent backup volume required")
    dest.mkdir(mode=0o700, exist_ok=True)
    manifest = dest / "image.json"
    if manifest.exists():
        raise ValueError("Sealed image")
    previous = {}
    if base is not None:
        if (
            base.resolve(strict=True) != base
            or base == dest
            or base == source
            or base.stat().st_dev != dest.stat().st_dev
            or digest(base / "image.json") != base_sha
        ):
            raise ValueError("Unverified previous generation")
        old = json.loads((base / "image.json").read_bytes())
        if bool(old["parent"]) != bool(restore_sha):
            raise ValueError("Do not link backup to restoration")
        previous = old["files"]
    expected = {}
    if restore_sha:
        receipt = source / "image.json"
        if digest(receipt) != restore_sha:
            raise ValueError("Unexpected image")
        expected = json.loads(receipt.read_bytes())["files"]
        if not expected:
            raise ValueError("Empty image")
        source = source / "store"
    inventory = list(scan(source))
    if expected and set(expected) != {p.as_posix() for p in inventory}:
        raise ValueError("Incomplete image")
    records = {}
    total = 0
    reused = 0
    for path in inventory:
        k = path.as_posix()
        old = previous.get(k)
        stat = (source / path).stat()
        target = dest / "store" / path
        if (
            old
            and (stat.st_size, stat.st_mtime_ns) == (old["bytes"], old["mtime_ns"])
            and (not expected or expected[k] == old)
            and not target.exists()
        ):
            original = base / "store" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if (
                original.resolve(strict=True) != original
                or target.resolve() != target
                or original.stat().st_mtime_ns != old["mtime_ns"]
                or digest(original) != old["sha256"]
            ):
                raise ValueError("Previous image damaged")
            # Reuse only immutable files with the same recorded size and mtime.
            # Mutable metadata is also compared by digest on the live volume.
            if (
                not restore_sha
                and path.suffix not in (".parquet", ".zip", ".dump")
                and digest(source / path) != old["sha256"]
            ):
                raise ValueError("Metadata changed without a timestamp change")
            os.link(original, target)
            item = old
            reused += 1
        else:
            item = transfer(source / path, target, expected.get(k))
        records[k] = item
        total += item["bytes"]
        if len(records) % 100 == 0 or item["bytes"] > 2**30:
            print(len(records), total, flush=True)
    if list(scan(dest / "store")) != inventory or inventory != list(scan(source)):
        raise ValueError("File set changed")
    for k, v in records.items():
        st = (source / k).stat()
        if (st.st_size, st.st_mtime_ns) != (v["bytes"], v["mtime_ns"]):
            raise ValueError("File changed during copy")
    receipt = dict(
        created=time.time(),
        bytes=total,
        count=len(records),
        parent=restore_sha,
        reused=reused,
        base=base_sha,
    )
    temp = manifest.with_suffix(".tmp")
    with temp.open("x", encoding="utf8") as f:
        json.dump(dict(receipt, files=records), f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.link(temp, manifest)
    temp.unlink()
    print(json.dumps(dict(receipt, sha256=digest(manifest))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--restore-sha")
    parser.add_argument("--base", type=Path)
    parser.add_argument("--base-sha")
    args = parser.parse_args()
    image(
        args.source,
        args.destination,
        args.restore_sha,
        base=args.base,
        base_sha=args.base_sha,
    )
