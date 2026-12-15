from __future__ import annotations

"""Create timestamped SQLite and uploads backups with optional offsite copies.

This script is intended for systemd timers on the VM. It reuses the admin web
app's SQLite backup logic, archives UPLOAD_DIR when files exist, and optionally
replicates rotated backups into BACKUP_OFFSITE_DIR.
"""

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import shutil
import tarfile
import tempfile

import admin_app
from admin_app import create_database_backup


DATABASE_BACKUP_GLOB = "restaurants_*.sqlite3"
UPLOADS_ARCHIVE_GLOB = "uploads_*.tar.gz"


@dataclass(frozen=True)
class BackupResult:
    database_backup: Path
    uploads_archive: Path | None = None
    offsite_database_backup: Path | None = None
    offsite_uploads_archive: Path | None = None


def rotate_matching_files(directory: Path, pattern: str, keep: int) -> None:
    if not directory.exists():
        return
    matches = sorted(
        directory.glob(pattern),
        key=lambda path: (path.stat().st_mtime, path.name),
        reverse=True,
    )
    for old_file in matches[max(0, keep):]:
        old_file.unlink(missing_ok=True)


def create_uploads_archive(
    upload_dir: Path | None = None,
    backup_dir: Path | None = None,
    keep: int | None = None,
    timestamp: str | None = None,
) -> Path | None:
    source_dir = upload_dir if upload_dir is not None else admin_app.UPLOAD_DIR
    target_dir = backup_dir if backup_dir is not None else admin_app.BACKUP_DIR
    retain = admin_app.BACKUP_KEEP if keep is None else keep

    if not source_dir.exists() or not source_dir.is_dir():
        return None

    resolved_target = target_dir.resolve()
    files = sorted(
        path
        for path in source_dir.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and not path.resolve().is_relative_to(resolved_target)
    )
    if not files:
        return None

    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = target_dir / f"uploads_{stamp}.tar.gz"

    fd, tmp_name = tempfile.mkstemp(prefix=".uploads_", suffix=".tar.gz.tmp", dir=target_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, "w:gz") as archive:
            for file_path in files:
                archive.add(file_path, arcname=file_path.relative_to(source_dir).as_posix())
        os.replace(tmp_path, archive_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    rotate_matching_files(target_dir, UPLOADS_ARCHIVE_GLOB, retain)
    return archive_path


def resolve_offsite_dir(value: str | Path | None = None) -> Path | None:
    if value is None:
        raw = os.getenv("BACKUP_OFFSITE_DIR", "").strip()
    else:
        raw = str(value).strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = admin_app.BASE_DIR / path
    return path


def copy_to_offsite(source: Path, offsite_dir: Path, pattern: str, keep: int) -> Path:
    offsite_dir.mkdir(parents=True, exist_ok=True)
    destination = offsite_dir / source.name

    fd, tmp_name = tempfile.mkstemp(prefix=f".{source.name}.", suffix=".tmp", dir=offsite_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(source, tmp_path)
        os.replace(tmp_path, destination)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    rotate_matching_files(offsite_dir, pattern, keep)
    return destination


def run_backup(
    *,
    upload_dir: Path | None = None,
    backup_dir: Path | None = None,
    keep: int | None = None,
    offsite_dir: str | Path | None = None,
) -> BackupResult:
    database_backup = create_database_backup()
    target_dir = backup_dir if backup_dir is not None else database_backup.parent
    retain = admin_app.BACKUP_KEEP if keep is None else keep

    stem = database_backup.stem
    timestamp = stem.removeprefix("restaurants_") if stem.startswith("restaurants_") else None

    uploads_archive = create_uploads_archive(
        upload_dir=upload_dir,
        backup_dir=target_dir,
        keep=retain,
        timestamp=timestamp,
    )

    resolved_offsite = resolve_offsite_dir(offsite_dir)
    offsite_database_backup: Path | None = None
    offsite_uploads_archive: Path | None = None
    if resolved_offsite is not None and resolved_offsite.resolve() != target_dir.resolve():
        offsite_database_backup = copy_to_offsite(
            database_backup,
            resolved_offsite,
            DATABASE_BACKUP_GLOB,
            retain,
        )
        if uploads_archive is not None:
            offsite_uploads_archive = copy_to_offsite(
                uploads_archive,
                resolved_offsite,
                UPLOADS_ARCHIVE_GLOB,
                retain,
            )

    return BackupResult(
        database_backup=database_backup,
        uploads_archive=uploads_archive,
        offsite_database_backup=offsite_database_backup,
        offsite_uploads_archive=offsite_uploads_archive,
    )


def main() -> BackupResult:
    result = run_backup()
    print(f"Created backup: {result.database_backup}")
    if result.uploads_archive is not None:
        print(f"Created uploads archive: {result.uploads_archive}")
    if result.offsite_database_backup is not None:
        print(f"Copied backup offsite: {result.offsite_database_backup}")
    if result.offsite_uploads_archive is not None:
        print(f"Copied uploads archive offsite: {result.offsite_uploads_archive}")
    return result


if __name__ == "__main__":
    main()
