"""Offline behavioral tests for Google Cloud Storage offsite backup and rotation."""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from datetime import datetime
import importlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

from db import RestaurantDB


@dataclass
class FakeResponse:
    status_code: int
    payload: dict | None = None
    text: str = ""
    headers: dict[str, str] | None = None

    def json(self) -> dict:
        return self.payload if self.payload is not None else {}


class FakeGCSSession:
    """In-memory stand-in for AuthorizedSession implementing GCS JSON API endpoints."""

    def __init__(
        self,
        *,
        initial_objects: dict[str, dict[str, bytes]] | None = None,
        page_size: int | None = None,
        fail_post_status: int | None = None,
        fail_post_text: str = "",
        delete_404_objects: set[str] | None = None,
        fail_delete_status: int | None = None,
        fail_list_status: int | None = None,
    ) -> None:
        self.buckets: dict[str, dict[str, bytes]] = {
            bucket: dict(items) for bucket, items in (initial_objects or {}).items()
        }
        self.page_size = page_size
        self.fail_post_status = fail_post_status
        self.fail_post_text = fail_post_text
        self.delete_404_objects = set(delete_404_objects or ())
        self.fail_delete_status = fail_delete_status
        self.fail_list_status = fail_list_status

        self.posts: list[dict] = []
        self.gets: list[dict] = []
        self.deletes: list[dict] = []

    def post(self, url: str, *, data=None, headers=None, timeout=None) -> FakeResponse:
        is_stream = hasattr(data, "read") and callable(data.read)
        body_bytes = data.read() if is_stream else bytes(data or b"")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        parts = parsed.path.split("/")
        bucket = unquote(parts[parts.index("b") + 1])
        object_name = query.get("name", [""])[0]

        self.posts.append(
            {
                "url": url,
                "bucket": bucket,
                "object_name": object_name,
                "upload_type": query.get("uploadType", [""])[0],
                "headers": dict(headers or {}),
                "timeout": timeout,
                "is_stream": is_stream,
                "size": len(body_bytes),
                "body": body_bytes,
            }
        )

        if self.fail_post_status is not None:
            return FakeResponse(
                status_code=self.fail_post_status,
                text=self.fail_post_text,
                headers={"Authorization": "Bearer super-secret-token-value"},
            )

        self.buckets.setdefault(bucket, {})[object_name] = body_bytes
        return FakeResponse(status_code=200, payload={"bucket": bucket, "name": object_name})

    def get(self, url: str, *, params=None, timeout=None) -> FakeResponse:
        parsed = urlparse(url)
        parts = parsed.path.split("/")
        bucket = unquote(parts[parts.index("b") + 1])
        params_dict = dict(params or {})
        self.gets.append({"url": url, "bucket": bucket, "params": params_dict, "timeout": timeout})

        if self.fail_list_status is not None:
            return FakeResponse(
                status_code=self.fail_list_status,
                text="Bearer leaked-list-token",
            )

        prefix = params_dict.get("prefix", "")
        names = sorted(
            name for name in self.buckets.get(bucket, {}) if name.startswith(prefix)
        )
        offset = int(params_dict.get("pageToken", "0") or "0")
        if self.page_size is not None and self.page_size > 0:
            chunk = names[offset : offset + self.page_size]
            next_offset = offset + self.page_size
            next_token = str(next_offset) if next_offset < len(names) else None
        else:
            chunk = names[offset:]
            next_token = None

        payload: dict = {"items": [{"name": name} for name in chunk]}
        if next_token is not None:
            payload["nextPageToken"] = next_token
        return FakeResponse(status_code=200, payload=payload)

    def delete(self, url: str, *, timeout=None) -> FakeResponse:
        parsed = urlparse(url)
        parts = parsed.path.split("/")
        b_idx = parts.index("b")
        bucket = unquote(parts[b_idx + 1])
        object_name = unquote(parts[b_idx + 3])
        self.deletes.append(
            {"url": url, "bucket": bucket, "object_name": object_name, "timeout": timeout}
        )

        if self.fail_delete_status is not None:
            return FakeResponse(
                status_code=self.fail_delete_status,
                text="Bearer leaked-delete-token",
            )
        if object_name in self.delete_404_objects:
            self.buckets.get(bucket, {}).pop(object_name, None)
            return FakeResponse(status_code=404, text="Not Found")

        removed = self.buckets.get(bucket, {}).pop(object_name, None)
        if removed is None:
            return FakeResponse(status_code=404, text="Not Found")
        return FakeResponse(status_code=204)


class Wave8GCSBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.env = patch.dict(
            os.environ,
            {
                "DB_PATH": str(cls.root / "startup.sqlite3"),
                "UPLOAD_DIR": str(cls.root / "uploads"),
                "BACKUP_DIR": str(cls.root / "backups"),
                "BACKUP_KEEP": "14",
                "BACKUP_OFFSITE_DIR": "",
                "BACKUP_GCS_BUCKET": "",
                "BACKUP_GCS_PREFIX": "tabelog-backups",
                "BACKUP_GCS_KEEP": "30",
                "BACKUP_GCS_CREDENTIALS_FILE": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
                "ADMIN_PASSWORD": "test-password",
                "SESSION_SECRET": "test-secret-" * 8,
            },
        )
        cls.env.start()
        cls.dotenv = patch("dotenv.load_dotenv")
        cls.dotenv.start()
        cls.previous_modules = {
            name: sys.modules.pop(name, None) for name in ("backup_db", "admin_app")
        }
        cls.admin = importlib.import_module("admin_app")
        cls.backup_db = importlib.import_module("backup_db")

    @classmethod
    def tearDownClass(cls):
        for name, module in cls.previous_modules.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module
        cls.env.stop()
        cls.dotenv.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.case_dir = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.case_dir.cleanup)
        self.path = Path(self.case_dir.name)
        self.db_path = self.path / "restaurants.sqlite3"
        self.db = RestaurantDB(str(self.db_path))
        self.db.add_restaurant(
            name="GCS測試壽司",
            category="壽司",
            area="銀座",
            tabelog_url="https://tabelog.com/example-gcs",
            google_maps_url="https://maps.google.com/",
            comments="鮮美",
            keywords=["板前"],
            source_channel_id=10,
            source_message_id=20,
            created_by="tester",
            recommended_by="tester",
        )
        self.upload_dir = self.path / "uploads"
        self.backup_dir = self.path / "backups"
        self.offsite_dir = self.path / "offsite"

        for name, value in (
            ("db", self.db),
            ("DB_PATH", self.db_path),
            ("UPLOAD_DIR", self.upload_dir),
            ("BACKUP_DIR", self.backup_dir),
            ("BACKUP_KEEP", 14),
            ("BASE_DIR", self.path),
        ):
            mocked = patch.object(self.admin, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

        env_patch = patch.dict(
            os.environ,
            {
                "BACKUP_OFFSITE_DIR": "",
                "BACKUP_GCS_BUCKET": "",
                "BACKUP_GCS_PREFIX": "tabelog-backups",
                "BACKUP_GCS_KEEP": "30",
                "BACKUP_GCS_CREDENTIALS_FILE": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _seed_upload_file(self, rel_path: str = "restaurants/sushi.png", content: bytes = b"\x89PNG\r\n\x1a\nsushi") -> None:
        target = self.upload_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def test_streaming_upload_sqlite_and_uploads_archive_with_expected_uris_and_content_types(self):
        self._seed_upload_file()
        session = FakeGCSSession()

        result = self.backup_db.run_backup(
            gcs_bucket="my-private-backups",
            gcs_prefix="tabelog-backups",
            gcs_keep=10,
            gcs_session=session,
        )

        self.assertIsNotNone(result.uploads_archive)
        assert result.uploads_archive is not None
        expected_db_object = f"tabelog-backups/{result.database_backup.name}"
        expected_uploads_object = f"tabelog-backups/{result.uploads_archive.name}"
        self.assertEqual(result.gcs_database_uri, f"gs://my-private-backups/{expected_db_object}")
        self.assertEqual(result.gcs_uploads_uri, f"gs://my-private-backups/{expected_uploads_object}")

        self.assertEqual(len(session.posts), 2)
        db_post, uploads_post = session.posts
        self.assertTrue(db_post["is_stream"])
        self.assertEqual(db_post["upload_type"], "media")
        self.assertEqual(db_post["headers"]["Content-Type"], "application/vnd.sqlite3")
        self.assertEqual(db_post["timeout"], (10, 120))
        self.assertEqual(db_post["body"], result.database_backup.read_bytes())

        self.assertTrue(uploads_post["is_stream"])
        self.assertEqual(uploads_post["upload_type"], "media")
        self.assertEqual(uploads_post["headers"]["Content-Type"], "application/gzip")
        self.assertEqual(uploads_post["timeout"], (10, 120))
        self.assertEqual(uploads_post["body"], result.uploads_archive.read_bytes())

        # Verify the streamed sqlite payload is a valid readable database and tar payload unpacks cleanly.
        restored_db = self.path / "restored.sqlite3"
        restored_db.write_bytes(session.buckets["my-private-backups"][expected_db_object])
        conn = sqlite3.connect(restored_db)
        try:
            names = [row[0] for row in conn.execute("SELECT name FROM restaurants").fetchall()]
        finally:
            conn.close()
        self.assertEqual(names, ["GCS測試壽司"])

        with tarfile.open(
            fileobj=io.BytesIO(session.buckets["my-private-backups"][expected_uploads_object]),
            mode="r:gz",
        ) as tar:
            extracted = tar.extractfile("restaurants/sushi.png")
            assert extracted is not None
            self.assertEqual(extracted.read(), b"\x89PNG\r\n\x1a\nsushi")

    def test_bucket_normalization_prefix_trimming_invalid_bucket_and_keep_bounds(self):
        self.assertEqual(self.backup_db.resolve_gcs_bucket("  gs://my-bucket/  "), "my-bucket")
        self.assertEqual(self.backup_db.resolve_gcs_bucket("gs://my.bucket_01///"), "my.bucket_01")
        self.assertIsNone(self.backup_db.resolve_gcs_bucket(""))
        self.assertIsNone(self.backup_db.resolve_gcs_bucket("   "))

        for bad_bucket in (
            "gs://",
            "My-Upper-Bucket",
            "-starts-with-dash",
            "ends-with-dash-",
            "a",
            "ab",
            "bucket/with/path",
            "bucket with spaces",
            "a" * 223,
        ):
            with self.subTest(bad_bucket=bad_bucket):
                with self.assertRaises(ValueError):
                    self.backup_db.resolve_gcs_bucket(bad_bucket)

        self.assertEqual(self.backup_db.resolve_gcs_prefix(" /prod/tabelog/ "), "prod/tabelog")
        self.assertEqual(self.backup_db.resolve_gcs_prefix("///"), "tabelog-backups")
        self.assertEqual(self.backup_db.resolve_gcs_prefix(""), "tabelog-backups")

        self.assertEqual(self.backup_db.resolve_gcs_keep(""), 30)
        self.assertEqual(self.backup_db.resolve_gcs_keep("not-an-int"), 30)
        self.assertEqual(self.backup_db.resolve_gcs_keep("0"), 1)
        self.assertEqual(self.backup_db.resolve_gcs_keep("-12"), 1)
        self.assertEqual(self.backup_db.resolve_gcs_keep(0), 1)
        self.assertEqual(self.backup_db.resolve_gcs_keep(-5), 1)
        self.assertEqual(self.backup_db.resolve_gcs_keep("45"), 45)

        session = FakeGCSSession()
        with patch.dict(
            os.environ,
            {
                "BACKUP_GCS_BUCKET": "gs://normalized-bucket/",
                "BACKUP_GCS_PREFIX": "/custom/prefix/",
                "BACKUP_GCS_KEEP": "invalid",
            },
        ):
            result = self.backup_db.run_backup(gcs_session=session)
        self.assertEqual(
            result.gcs_database_uri,
            f"gs://normalized-bucket/custom/prefix/{result.database_backup.name}",
        )
        self.assertIsNone(result.gcs_uploads_uri)
        self.assertEqual(len(session.posts), 1)

    def test_independent_rotation_across_pagination_ignores_unrelated_objects_and_handles_404(self):
        prefix = "tabelog-backups"
        seeded_objects = {
            f"{prefix}/restaurants_20260101_043000.sqlite3": b"db1",
            f"{prefix}/restaurants_20260102_043000.sqlite3": b"db2",
            f"{prefix}/restaurants_20260103_043000.sqlite3": b"db3",
            f"{prefix}/restaurants_20260104_043000.sqlite3": b"db4",
            # Unrelated / nested objects under the same query prefix must be untouched.
            f"{prefix}/restaurants_nested/restaurants_20250101_000000.sqlite3": b"nested-db",
            f"{prefix}/restaurants_readme.txt": b"note",
            f"{prefix}/other_20250101_000000.sqlite3": b"other",
            # Uploads series rotated independently.
            f"{prefix}/uploads_20260101_043000.tar.gz": b"up1",
            f"{prefix}/uploads_20260102_043000.tar.gz": b"up2",
            f"{prefix}/uploads_20260103_043000.tar.gz": b"up3",
            f"{prefix}/uploads_nested/uploads_20250101_000000.tar.gz": b"nested-up",
            f"{prefix}/uploads_manifest.json": b"{}",
        }
        already_gone = f"{prefix}/restaurants_20260101_043000.sqlite3"
        session = FakeGCSSession(
            initial_objects={"prod-bucket": seeded_objects},
            page_size=2,
            delete_404_objects={already_gone},
        )
        self._seed_upload_file()

        class FixedDateTime:
            @classmethod
            def now(cls):
                return datetime(2026, 1, 5, 4, 30, 0)

        with patch.object(self.admin, "datetime", FixedDateTime):
            result = self.backup_db.run_backup(
                gcs_bucket="prod-bucket",
                gcs_prefix=prefix,
                gcs_keep=2,
                gcs_session=session,
            )

        self.assertEqual(
            result.gcs_database_uri,
            f"gs://prod-bucket/{prefix}/restaurants_20260105_043000.sqlite3",
        )
        self.assertEqual(
            result.gcs_uploads_uri,
            f"gs://prod-bucket/{prefix}/uploads_20260105_043000.tar.gz",
        )

        # Confirm pagination actually issued multiple GET pages for both series.
        db_gets = [g for g in session.gets if g["params"].get("prefix") == f"{prefix}/restaurants_"]
        up_gets = [g for g in session.gets if g["params"].get("prefix") == f"{prefix}/uploads_"]
        self.assertGreater(len(db_gets), 1)
        self.assertTrue(any("pageToken" in g["params"] for g in db_gets))
        self.assertGreater(len(up_gets), 1)
        self.assertTrue(any("pageToken" in g["params"] for g in up_gets))

        remaining = set(session.buckets["prod-bucket"].keys())
        self.assertEqual(
            remaining,
            {
                # Keep newest 2 DB backups
                f"{prefix}/restaurants_20260104_043000.sqlite3",
                f"{prefix}/restaurants_20260105_043000.sqlite3",
                # Keep newest 2 upload archives
                f"{prefix}/uploads_20260103_043000.tar.gz",
                f"{prefix}/uploads_20260105_043000.tar.gz",
                # Unrelated / nested objects preserved
                f"{prefix}/restaurants_nested/restaurants_20250101_000000.sqlite3",
                f"{prefix}/restaurants_readme.txt",
                f"{prefix}/other_20250101_000000.sqlite3",
                f"{prefix}/uploads_nested/uploads_20250101_000000.tar.gz",
                f"{prefix}/uploads_manifest.json",
            },
        )
        deleted_names = {entry["object_name"] for entry in session.deletes}
        self.assertIn(already_gone, deleted_names)

    def test_empty_gcs_bucket_is_complete_noop_with_no_google_imports(self):
        real_import = builtins.__import__
        imported_google: list[str] = []

        def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "google" or name.startswith("google."):
                imported_google.append(name)
                raise AssertionError(f"Unexpected google import when GCS is disabled: {name}")
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(builtins, "__import__", side_effect=guarded_import):
            result = self.backup_db.run_backup(gcs_bucket="")

        self.assertIsNone(result.gcs_database_uri)
        self.assertIsNone(result.gcs_uploads_uri)
        self.assertEqual(imported_google, [])

    def test_missing_credentials_and_http_error_raise_without_leaking_secrets(self):
        # Missing credentials file via fallback GOOGLE_SERVICE_ACCOUNT_FILE
        with patch.dict(
            os.environ,
            {
                "BACKUP_GCS_BUCKET": "my-private-bucket",
                "BACKUP_GCS_CREDENTIALS_FILE": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "nonexistent-sa.json",
            },
        ):
            with self.assertRaises(FileNotFoundError) as missing_ctx:
                self.backup_db.run_backup()
        self.assertNotIn("Bearer", str(missing_ctx.exception))
        self.assertNotIn("private_key", str(missing_ctx.exception))

        # No credentials configured at all
        with patch.dict(
            os.environ,
            {
                "BACKUP_GCS_BUCKET": "my-private-bucket",
                "BACKUP_GCS_CREDENTIALS_FILE": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
            },
        ):
            with self.assertRaises(RuntimeError) as unconfigured_ctx:
                self.backup_db.run_backup()
        self.assertNotIn("Bearer", str(unconfigured_ctx.exception))

        # HTTP >= 400 upload error must raise RuntimeError with status code and never leak tokens
        failing_session = FakeGCSSession(
            fail_post_status=403,
            fail_post_text='{"error": "Authorization: Bearer super-secret-token-value"}',
        )
        with self.assertRaises(RuntimeError) as upload_err:
            self.backup_db.run_backup(
                gcs_bucket="my-private-bucket",
                gcs_session=failing_session,
            )
        err_msg = str(upload_err.exception)
        self.assertIn("403", err_msg)
        self.assertNotIn("super-secret-token-value", err_msg)
        self.assertNotIn("Bearer", err_msg)
        self.assertNotIn("Authorization", err_msg)

        # HTTP >= 400 on list and non-404 delete raise RuntimeError with status code only
        list_fail_session = FakeGCSSession(fail_list_status=500)
        with self.assertRaises(RuntimeError) as list_err:
            self.backup_db.rotate_gcs_objects(
                bucket="my-private-bucket",
                prefix="tabelog-backups",
                filename_prefix="restaurants_",
                suffix=".sqlite3",
                keep=1,
                session=list_fail_session,
            )
        self.assertIn("500", str(list_err.exception))
        self.assertNotIn("leaked-list-token", str(list_err.exception))

        delete_fail_session = FakeGCSSession(
            initial_objects={
                "my-private-bucket": {
                    "tabelog-backups/restaurants_20260101_000001.sqlite3": b"a",
                    "tabelog-backups/restaurants_20260102_000001.sqlite3": b"b",
                }
            },
            fail_delete_status=503,
        )
        with self.assertRaises(RuntimeError) as del_err:
            self.backup_db.rotate_gcs_objects(
                bucket="my-private-bucket",
                prefix="tabelog-backups",
                filename_prefix="restaurants_",
                suffix=".sqlite3",
                keep=1,
                session=delete_fail_session,
            )
        self.assertIn("503", str(del_err.exception))
        self.assertNotIn("leaked-delete-token", str(del_err.exception))

    def test_create_gcs_session_resolves_relative_credentials_and_requests_rw_scope(self):
        sa_file = self.path / "service-account.json"
        sa_file.write_text('{"type": "service_account"}', encoding="utf-8")
        captured: dict = {}

        class FakeCredentials:
            @classmethod
            def from_service_account_file(cls, filename, scopes=None):
                captured["filename"] = filename
                captured["scopes"] = list(scopes or [])
                return ("creds", filename)

        def fake_authorized_session(creds):
            captured["session_creds"] = creds
            return "fake-authorized-session"

        with (
            patch.dict(
                os.environ,
                {
                    "BACKUP_GCS_CREDENTIALS_FILE": "",
                    "GOOGLE_SERVICE_ACCOUNT_FILE": "service-account.json",
                },
            ),
            patch("google.oauth2.service_account.Credentials", FakeCredentials),
            patch("google.auth.transport.requests.AuthorizedSession", side_effect=fake_authorized_session),
        ):
            session = self.backup_db.create_gcs_session()

        self.assertEqual(session, "fake-authorized-session")
        self.assertEqual(Path(captured["filename"]), sa_file)
        self.assertEqual(
            captured["scopes"],
            ["https://www.googleapis.com/auth/devstorage.read_write"],
        )

    def test_coexistence_with_offsite_dir_and_main_output(self):
        self._seed_upload_file()
        session = FakeGCSSession()

        result = self.backup_db.run_backup(
            offsite_dir=self.offsite_dir,
            gcs_bucket="coexist-bucket",
            gcs_prefix="tabelog-backups",
            gcs_keep=5,
            gcs_session=session,
        )

        self.assertTrue(result.database_backup.is_file())
        self.assertIsNotNone(result.uploads_archive)
        self.assertIsNotNone(result.offsite_database_backup)
        self.assertIsNotNone(result.offsite_uploads_archive)
        assert result.offsite_database_backup is not None
        assert result.offsite_uploads_archive is not None
        self.assertTrue(result.offsite_database_backup.is_file())
        self.assertTrue(result.offsite_uploads_archive.is_file())
        self.assertEqual(
            result.gcs_database_uri,
            f"gs://coexist-bucket/tabelog-backups/{result.database_backup.name}",
        )
        self.assertEqual(
            result.gcs_uploads_uri,
            f"gs://coexist-bucket/tabelog-backups/{result.uploads_archive.name}",
        )

        stdout = io.StringIO()
        with (
            patch.object(self.backup_db, "run_backup", return_value=result),
            patch("sys.stdout", stdout),
        ):
            self.backup_db.main()
        output = stdout.getvalue()
        self.assertIn(result.gcs_database_uri, output)
        self.assertIn(result.gcs_uploads_uri, output)


if __name__ == "__main__":
    unittest.main()
