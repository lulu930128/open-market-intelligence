"""Locations used by the 13F writer, its consumers and explicit migration verifier."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory

from app.config import DEFAULT_COLD_STORAGE_ROOT, settings
from app.us_market.sec_ownership.archive import file_sha256, verified_copy


COLD_LAYOUT = Path("fundamentals", "US", "SEC", "13F")


def check_cold_writer(db) -> None:
    if (settings.us_sec_13f_cold_enabled and DEFAULT_COLD_STORAGE_ROOT is not None
            and settings.omi_cold_storage_root == DEFAULT_COLD_STORAGE_ROOT):
        from app.db.session import engine
        if not settings.postgres_publication_id or db.get_bind() is not engine or engine.dialect.name != "postgresql":
            raise ValueError("Published OMI database required for production 13F storage")
        db.connection()  # The existing engine connect hook verifies the publication.


def cold_target(category: str, *parts: str) -> Path:
    root = settings.cold_category_path(category)
    if not root.is_dir():
        raise FileNotFoundError(f"Cold storage category unavailable: {root}")
    path = root.joinpath(*parts).resolve()
    if root.resolve().parent != root.parent.resolve() or not path.is_relative_to(root.resolve()):
        raise ValueError("Cold storage target escapes category")
    return path


def warehouse_relative(period: str, source_sha256: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", period) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("Invalid 13F period or release digest")
    return Path(f"period_key={period}", f"release={source_sha256}", "holdings.parquet")


def cold_warehouse() -> Path:
    return cold_target("fundamentals", "US", "SEC", "13F")


def archive_root(*, legacy: bool = False) -> Path:
    if settings.us_sec_13f_cold_enabled and not legacy:
        return cold_target("raw", "US", "SEC", "archives", "form-13f")
    return Path(settings.us_sec_ownership_cache_path) / "archives" / "form-13f"


def is_cold_native(partition) -> bool:
    stored = Path(partition.holdings_path)
    relative = warehouse_relative(partition.period_key, partition.source_sha256)
    return stored.is_absolute() and stored.parts[-7:] == (COLD_LAYOUT / relative).parts


def staged_holdings_path(partition) -> Path:
    relative = warehouse_relative(partition.period_key, partition.source_sha256)
    if not is_cold_native(partition):
        stored = Path(partition.holdings_path)
        if not stored.is_absolute() or stored.resolve() != (Path(settings.us_sec_13f_warehouse_path) / relative).resolve():
            raise ValueError("Stored path conflicts with warehouse release")
    return cold_target("fundamentals", "US", "SEC", "13F", *relative.parts)


def raw_release_path(root: Path, period: str, digest: str) -> Path:
    warehouse_relative(period, digest)
    version = root / period / f"release={digest}" / "form13f.zip"
    if version.exists():
        return version
    legacy = root / period / "form13f.zip"
    if legacy.is_file() and file_sha256(legacy) == digest:
        return legacy
    return version


def preserve_source_reference(period: str, digest: str, url: str) -> None:
    warehouse_relative(period, digest)
    directory = archive_root() / period / "sources"
    directory.mkdir(parents=True, exist_ok=True)
    content = json.dumps({"period": period, "sha256": digest, "source_url": url}, sort_keys=True).encode()
    ref_digest = sha256(content).hexdigest()
    dest = directory / f"{ref_digest}.json"
    if dest.is_file() and dest.read_bytes() == content:
        return
    with TemporaryDirectory(dir=directory) as temp:
        source = Path(temp) / "source.json"
        source.write_bytes(content)
        verified_copy(source, dest, ref_digest, True)


def _file_identity(path: Path, digest: str) -> dict:
    info = path.stat()
    return dict(sha256=digest, size=info.st_size, mtime_ns=info.st_mtime_ns,
                device=info.st_dev, inode=info.st_ino)


def mark_verified(path: Path, digest: str) -> None:
    """Maintenance calls this only after checking the file and its DB identity."""
    receipt = path.with_suffix(".verified.json")
    identity = _file_identity(path, digest)
    if file_sha256(path) != digest or _file_identity(path, digest) != identity:
        raise ValueError("Cold partition changed during verification")
    try:
        if json.loads(receipt.read_bytes()) == identity:
            return
    except (FileNotFoundError, ValueError):
        pass
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".part") as out:
        temp = Path(out.name)
        try:
            out.write(json.dumps(identity, sort_keys=True).encode("ascii"))
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(receipt)
    finally:
        temp.unlink(missing_ok=True)


def holdings_read_path(partition) -> Path:
    stored = Path(partition.holdings_path)
    native = is_cold_native(partition)
    if settings.us_sec_13f_cold_enabled or native:
        try:
            path = staged_holdings_path(partition) if settings.us_sec_13f_cold_enabled else stored
            receipt = json.loads(path.with_suffix(".verified.json").read_bytes())
            if receipt == _file_identity(path, partition.holdings_sha256) and receipt["size"] == partition.file_size_bytes:
                return path
        except (OSError, ValueError):
            pass
        if native:
            raise FileNotFoundError(f"Verified 13F partition unavailable: {partition.period_key}")
    return stored
