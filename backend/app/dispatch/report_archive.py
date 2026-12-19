"""Archive sealed local delivery evidence. The live SSD ledger still owns retry decisions."""

from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import UUID


def digest(file):
    with file.open("rb") as stream:
        return sha256(stream.read()).hexdigest()


def inventory(folder):
    """Accept exactly the attempted snapshot and its content-addressed attachments."""
    if folder.resolve(strict=True) != folder:
        raise ValueError("Redirected report directory")
    files = {}
    for f in folder.rglob("*"):
        if f.resolve(strict=True) != f:
            raise ValueError("Redirected delivery file")
        if f.is_file():
            files[f.relative_to(folder).as_posix()] = digest(f)
    receipt = json.loads((folder / "receipt.json").read_bytes())
    attempt = json.loads((folder / "attempt.json").read_bytes())
    snapshot = json.loads((folder / "snapshot.json").read_bytes())
    if (
        receipt["status"] != "sent"
        or receipt["delivery_id"] != folder.name
        or any(
            attempt[k] != receipt[k]
            for k in (
                "delivery_id",
                "report_date",
                "phase",
                "snapshot_sha256",
                "content_sha256",
            )
        )
        or files["snapshot.json"] != receipt["snapshot_sha256"]
        or sha256(snapshot["content"].encode()).hexdigest() != receipt["content_sha256"]
    ):
        raise ValueError("Delivery evidence mismatch")
    expected = {"receipt.json", "attempt.json", "snapshot.json"}
    for name, hash_value in snapshot["attachments"].items():
        if Path(name).name != name or files["attachments/" + name] != hash_value:
            raise ValueError("Attachment digest mismatch")
        expected.add("attachments/" + name)
    if set(files) != expected:
        raise ValueError("Unexpected report files")
    return files


def archive_reports(source, reports, before):
    root = reports.resolve(strict=True) / "deliveries"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve(strict=True) != root:
        raise ValueError("Redirected report archive")
    stats = dict(copied=0, reused=0, skipped=0, files=0, bytes=0)
    for folder in source.iterdir():
        if not folder.is_dir() or not (folder / "receipt.json").is_file():
            stats["skipped"] += 1
            continue
        if (
            str(UUID(folder.name)) != folder.name
            or folder.resolve(strict=True) != folder
        ):
            raise ValueError("Unexpected delivery path")
        receipt = json.loads((folder / "receipt.json").read_bytes())
        day = date.fromisoformat(receipt["report_date"])
        if receipt.get("status") != "sent" or day >= before:
            stats["skipped"] += 1
            continue
        files = inventory(folder)
        dest = root / day.isoformat() / folder.name
        dest.parent.mkdir(exist_ok=True)
        if dest.parent.resolve(strict=True) != dest.parent:
            raise ValueError("Redirected report date")
        if not dest.exists():
            with TemporaryDirectory(dir=dest.parent) as tmp:
                stage = Path(tmp) / folder.name
                stage.mkdir()
                for name in files:
                    target = stage / name
                    target.parent.mkdir(exist_ok=True)
                    with (folder / name).open("rb") as src, target.open("xb") as out:
                        shutil.copyfileobj(src, out)
                        out.flush()
                        os.fsync(out.fileno())
                if inventory(stage) != files:
                    raise ValueError("Report readback failed")
                stage.rename(dest)
            stats["copied"] += 1
        else:
            stats["reused"] += 1
        if inventory(dest) != files:
            raise ValueError("Published delivery conflict")
        stats["files"] += len(files)
        stats["bytes"] += sum((dest / name).stat().st_size for name in files)
    return stats
