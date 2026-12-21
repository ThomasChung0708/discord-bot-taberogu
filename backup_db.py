from __future__ import annotations

"""Create timestamped SQLite and uploads backups with optional offsite copies.

This script is intended for systemd timers on the VM. It reuses the admin web
app's SQLite backup logic, archives UPLOAD_DIR when files exist, optionally
replicates rotated backups into BACKUP_OFFSITE_DIR, and optionally streams
rotated backups to Google Cloud Storage.
"""

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from urllib.parse import quote

import admin_app
from admin_app import create_database_backup


DATABASE_BACKUP_GLOB = "restaurants_*.sqlite3"
UPLOADS_ARCHIVE_GLOB = "uploads_*.tar.gz"
DATABASE_BACKUP_PREFIX = "restaurants_"
DATABASE_BACKUP_SUFFIX = ".sqlite3"
UPLOADS_ARCHIVE_PREFIX = "uploads_"
UPLOADS_ARCHIVE_SUFFIX = ".tar.gz"

GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
GCS_DEFAULT_PREFIX = "tabelog-backups"
GCS_DEFAULT_KEEP = 30
GCS_READ_WRITE_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
GCS_UPLOAD_API_BASE = "https://storage.googleapis.com/upload/storage/v1/b"
GCS_JSON_API_BASE = "https://storage.googleapis.com/storage/v1/b"
GCS_SQLITE_CONTENT_TYPE = "application/vnd.sqlite3"
GCS_GZIP_CONTENT_TYPE = "application/gzip"
GCS_UPLOAD_TIMEOUT = (10, 120)
GCS_API_TIMEOUT = (10, 30)


@dataclass(frozen=True)
class BackupResult:
    database_backup: Path
    uploads_archive: Path | None = None
    offsite_database_backup: Path | None = None
    offsite_uploads_archive: Path | None = None
    gcs_database_uri: str | None = None
    gcs_uploads_uri: str | None = None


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


def resolve_gcs_bucket(value: str | None = None) -> str | None:
    if value is None:
        raw = os.getenv("BACKUP_GCS_BUCKET", "").strip()
    else:
        raw = str(value).strip()
    if not raw:
        return None
    normalized = raw.removeprefix("gs://").rstrip("/")
    if not GCS_BUCKET_RE.fullmatch(normalized):
        raise ValueError("Invalid BACKUP_GCS_BUCKET name.")
    return normalized


def resolve_gcs_prefix(value: str | None = None) -> str:
    raw = os.getenv("BACKUP_GCS_PREFIX", "") if value is None else str(value)
    cleaned = raw.strip().strip("/")
    return cleaned or GCS_DEFAULT_PREFIX


def resolve_gcs_keep(value: int | str | None = None) -> int:
    if value is None:
        raw: str = os.getenv("BACKUP_GCS_KEEP", "").strip()
    elif isinstance(value, bool):
        return GCS_DEFAULT_KEEP
    elif isinstance(value, int):
        return max(1, value)
    else:
        raw = str(value).strip()
    if not raw:
        return GCS_DEFAULT_KEEP
    try:
        parsed = int(raw)
    except ValueError:
        return GCS_DEFAULT_KEEP
    return max(1, parsed)


def resolve_gcs_credentials_file(value: str | Path | None = None) -> Path | None:
    raw = (
        os.getenv("BACKUP_GCS_CREDENTIALS_FILE", "").strip()
        if value is None
        else str(value).strip()
    )
    if not raw:
        raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = admin_app.BASE_DIR / path
    return path


def create_gcs_session(credentials_file: str | Path | None = None):
    cred_path = resolve_gcs_credentials_file(credentials_file)
    if cred_path is None:
        raise RuntimeError(
            "GCS credentials file is not configured "
            "(set BACKUP_GCS_CREDENTIALS_FILE or GOOGLE_SERVICE_ACCOUNT_FILE)."
        )
    if not cred_path.is_file():
        raise FileNotFoundError(f"GCS credentials file not found: {cred_path.name}")

    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    credentials = Credentials.from_service_account_file(
        str(cred_path),
        scopes=[GCS_READ_WRITE_SCOPE],
    )
    return AuthorizedSession(credentials)


def upload_file_to_gcs(
    source: Path,
    *,
    bucket: str,
    object_name: str,
    content_type: str,
    session=None,
    credentials_file: str | Path | None = None,
) -> str:
    normalized_bucket = resolve_gcs_bucket(bucket)
    if normalized_bucket is None:
        raise ValueError("GCS bucket name is required.")
    clean_object = object_name.lstrip("/")
    if not clean_object:
        raise ValueError("GCS object name is required.")

    active_session = session if session is not None else create_gcs_session(credentials_file)
    url = (
        f"{GCS_UPLOAD_API_BASE}/{quote(normalized_bucket, safe='')}/o"
        f"?uploadType=media&name={quote(clean_object, safe='')}"
    )
    with source.open("rb") as fh:
        response = active_session.post(
            url,
            data=fh,
            headers={"Content-Type": content_type},
            timeout=GCS_UPLOAD_TIMEOUT,
        )
    status_code = getattr(response, "status_code", 0)
    if status_code >= 400:
        raise RuntimeError(f"GCS upload failed with HTTP {status_code}")
    return f"gs://{normalized_bucket}/{clean_object}"


def rotate_gcs_objects(
    *,
    bucket: str,
    prefix: str,
    filename_prefix: str,
    suffix: str,
    keep: int,
    session,
) -> list[str]:
    normalized_bucket = resolve_gcs_bucket(bucket)
    if normalized_bucket is None:
        raise ValueError("GCS bucket name is required.")

    clean_prefix = prefix.strip().strip("/")
    dir_prefix = f"{clean_prefix}/" if clean_prefix else ""
    query_prefix = f"{dir_prefix}{filename_prefix}"
    retain = max(1, int(keep))

    list_url = f"{GCS_JSON_API_BASE}/{quote(normalized_bucket, safe='')}/o"
    matched: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    page_token: str | None = None
    seen_tokens: set[str] = set()

    while True:
        params: dict[str, str] = {"prefix": query_prefix}
        if page_token:
            params["pageToken"] = page_token
        response = session.get(list_url, params=params, timeout=GCS_API_TIMEOUT)
        status_code = getattr(response, "status_code", 0)
        if status_code >= 400:
            raise RuntimeError(f"GCS list failed with HTTP {status_code}")

        payload = response.json() or {}
        for item in payload.get("items") or []:
            obj_name = item.get("name")
            if not isinstance(obj_name, str) or obj_name in seen_names:
                continue
            if dir_prefix:
                if not obj_name.startswith(dir_prefix):
                    continue
                basename = obj_name[len(dir_prefix):]
            else:
                basename = obj_name
            if "/" in basename:
                continue
            if not (basename.startswith(filename_prefix) and basename.endswith(suffix)):
                continue
            seen_names.add(obj_name)
            matched.append((basename, obj_name))

        next_token = payload.get("nextPageToken")
        if not next_token or next_token in seen_tokens:
            break
        seen_tokens.add(next_token)
        page_token = next_token

    matched.sort(key=lambda pair: pair[0], reverse=True)
    deleted: list[str] = []
    for _, obj_name in matched[retain:]:
        delete_url = (
            f"{GCS_JSON_API_BASE}/{quote(normalized_bucket, safe='')}/o/"
            f"{quote(obj_name, safe='')}"
        )
        del_response = session.delete(delete_url, timeout=GCS_API_TIMEOUT)
        del_status = getattr(del_response, "status_code", 0)
        if del_status == 404:
            deleted.append(obj_name)
            continue
        if del_status >= 400:
            raise RuntimeError(f"GCS delete failed with HTTP {del_status}")
        deleted.append(obj_name)
    return deleted


def run_backup(
    *,
    upload_dir: Path | None = None,
    backup_dir: Path | None = None,
    keep: int | None = None,
    offsite_dir: str | Path | None = None,
    gcs_bucket: str | None = None,
    gcs_prefix: str | None = None,
    gcs_keep: int | str | None = None,
    gcs_credentials_file: str | Path | None = None,
    gcs_session=None,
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

    resolved_gcs_bucket = resolve_gcs_bucket(gcs_bucket)
    gcs_database_uri: str | None = None
    gcs_uploads_uri: str | None = None
    if resolved_gcs_bucket is not None:
        resolved_gcs_prefix = resolve_gcs_prefix(gcs_prefix)
        resolved_gcs_keep = resolve_gcs_keep(gcs_keep)
        active_gcs_session = (
            gcs_session
            if gcs_session is not None
            else create_gcs_session(gcs_credentials_file)
        )
        gcs_database_uri = upload_file_to_gcs(
            database_backup,
            bucket=resolved_gcs_bucket,
            object_name=f"{resolved_gcs_prefix}/{database_backup.name}",
            content_type=GCS_SQLITE_CONTENT_TYPE,
            session=active_gcs_session,
        )
        rotate_gcs_objects(
            bucket=resolved_gcs_bucket,
            prefix=resolved_gcs_prefix,
            filename_prefix=DATABASE_BACKUP_PREFIX,
            suffix=DATABASE_BACKUP_SUFFIX,
            keep=resolved_gcs_keep,
            session=active_gcs_session,
        )
        if uploads_archive is not None:
            gcs_uploads_uri = upload_file_to_gcs(
                uploads_archive,
                bucket=resolved_gcs_bucket,
                object_name=f"{resolved_gcs_prefix}/{uploads_archive.name}",
                content_type=GCS_GZIP_CONTENT_TYPE,
                session=active_gcs_session,
            )
            rotate_gcs_objects(
                bucket=resolved_gcs_bucket,
                prefix=resolved_gcs_prefix,
                filename_prefix=UPLOADS_ARCHIVE_PREFIX,
                suffix=UPLOADS_ARCHIVE_SUFFIX,
                keep=resolved_gcs_keep,
                session=active_gcs_session,
            )

    return BackupResult(
        database_backup=database_backup,
        uploads_archive=uploads_archive,
        offsite_database_backup=offsite_database_backup,
        offsite_uploads_archive=offsite_uploads_archive,
        gcs_database_uri=gcs_database_uri,
        gcs_uploads_uri=gcs_uploads_uri,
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
    if result.gcs_database_uri is not None:
        print(f"Uploaded backup to GCS: {result.gcs_database_uri}")
    if result.gcs_uploads_uri is not None:
        print(f"Uploaded uploads archive to GCS: {result.gcs_uploads_uri}")
    return result


if __name__ == "__main__":
    main()
