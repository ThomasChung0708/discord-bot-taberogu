"""Tests for uploads archiving, offsite backup replication, and GitHub Actions CI."""

from datetime import datetime
import importlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

from db import RestaurantDB


ROOT = Path(__file__).resolve().parents[1]


class BackupAndCITests(unittest.TestCase):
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
            name="測試拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/example",
            google_maps_url="https://maps.google.com/",
            comments="好吃",
            keywords=["濃厚"],
            source_channel_id=1,
            source_message_id=2,
            created_by="tester",
            recommended_by="tester",
        )
        self.upload_dir = self.path / "uploads"
        self.backup_dir = self.path / "backups"
        self.offsite_dir = self.path / "offsite" / "nested"

        for name, value in (
            ("db", self.db),
            ("DB_PATH", self.db_path),
            ("UPLOAD_DIR", self.upload_dir),
            ("BACKUP_DIR", self.backup_dir),
            ("BACKUP_KEEP", 14),
        ):
            mocked = patch.object(self.admin, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

        env_patch = patch.dict(os.environ, {"BACKUP_OFFSITE_DIR": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _read_restaurant_names(self, sqlite_path: Path) -> list[str]:
        conn = sqlite3.connect(sqlite_path)
        try:
            rows = conn.execute("SELECT name FROM restaurants").fetchall()
            return [row[0] for row in rows]
        finally:
            conn.close()

    def _read_tar_contents(self, archive_path: Path) -> dict[str, bytes]:
        with tarfile.open(archive_path, "r:gz") as archive:
            contents: dict[str, bytes] = {}
            for member in archive.getmembers():
                if member.isfile():
                    extracted = archive.extractfile(member)
                    assert extracted is not None
                    contents[member.name] = extracted.read()
            return contents

    def test_run_backup_archives_uploads_and_creates_consistent_db_backup(self):
        img_path = self.upload_dir / "restaurants" / "shop1.png"
        img_path.parent.mkdir(parents=True)
        img_bytes = b"\x89PNG\r\n\x1a\nfake-image"
        img_path.write_bytes(img_bytes)
        note_path = self.upload_dir / "readme.txt"
        note_path.write_bytes(b"upload note")

        result = self.backup_db.run_backup()

        self.assertTrue(result.database_backup.exists())
        self.assertEqual(result.database_backup.parent, self.backup_dir)
        self.assertEqual(self._read_restaurant_names(result.database_backup), ["測試拉麵"])

        self.assertIsNotNone(result.uploads_archive)
        assert result.uploads_archive is not None
        self.assertTrue(result.uploads_archive.exists())
        self.assertEqual(result.uploads_archive.parent, self.backup_dir)
        self.assertRegex(result.uploads_archive.name, r"^uploads_\d{8}_\d{6}\.tar\.gz$")
        self.assertEqual(
            self._read_tar_contents(result.uploads_archive),
            {
                "restaurants/shop1.png": img_bytes,
                "readme.txt": b"upload note",
            },
        )
        self.assertIsNone(result.offsite_database_backup)
        self.assertIsNone(result.offsite_uploads_archive)

    def test_empty_or_missing_uploads_skips_archive_creation(self):
        result_missing = self.backup_db.run_backup()
        self.assertTrue(result_missing.database_backup.exists())
        self.assertIsNone(result_missing.uploads_archive)
        self.assertEqual(list(self.backup_dir.glob("uploads_*.tar.gz")), [])

        (self.upload_dir / "restaurants").mkdir(parents=True)
        result_empty_subdirs = self.backup_db.run_backup()
        self.assertTrue(result_empty_subdirs.database_backup.exists())
        self.assertIsNone(result_empty_subdirs.uploads_archive)
        self.assertEqual(list(self.backup_dir.glob("uploads_*.tar.gz")), [])

    def test_uploads_archive_rotation_honors_backup_keep(self):
        (self.upload_dir / "restaurants").mkdir(parents=True)
        (self.upload_dir / "restaurants" / "a.jpg").write_bytes(b"\xff\xd8\xffdemo")
        self.backup_dir.mkdir(parents=True)

        seeded = [
            ("uploads_20260101_000001.tar.gz", 1700000001),
            ("uploads_20260101_000002.tar.gz", 1700000002),
            ("uploads_20260101_000003.tar.gz", 1700000003),
        ]
        for filename, mtime in seeded:
            path = self.backup_dir / filename
            path.write_bytes(b"old")
            os.utime(path, (mtime, mtime))

        with patch.object(self.admin, "BACKUP_KEEP", 2):
            created = self.backup_db.create_uploads_archive(timestamp="20260101_000004")

        self.assertIsNotNone(created)
        assert created is not None
        self.assertEqual(created.name, "uploads_20260101_000004.tar.gz")
        remaining = sorted(p.name for p in self.backup_dir.glob("uploads_*.tar.gz"))
        self.assertEqual(
            remaining,
            ["uploads_20260101_000003.tar.gz", "uploads_20260101_000004.tar.gz"],
        )
        self.assertEqual(list(self.backup_dir.glob("*.tmp")), [])

    def test_offsite_replication_creates_dir_copies_and_rotates(self):
        (self.upload_dir / "restaurants").mkdir(parents=True)
        (self.upload_dir / "restaurants" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n1")

        stamps = [
            datetime(2026, 1, 1, 4, 30, 1),
            datetime(2026, 1, 2, 4, 30, 2),
            datetime(2026, 1, 3, 4, 30, 3),
        ]

        class FixedDateTime:
            current = stamps[0]

            @classmethod
            def now(cls):
                return cls.current

        with (
            patch.object(self.admin, "BACKUP_KEEP", 2),
            patch.object(self.admin, "datetime", FixedDateTime),
            patch.dict(os.environ, {"BACKUP_OFFSITE_DIR": str(self.offsite_dir)}),
        ):
            results = []
            for index, stamp in enumerate(stamps):
                FixedDateTime.current = stamp
                result = self.backup_db.run_backup()
                mtime = 1700000100 + index * 10
                for artifact in (
                    result.database_backup,
                    result.uploads_archive,
                    result.offsite_database_backup,
                    result.offsite_uploads_archive,
                ):
                    assert artifact is not None
                    os.utime(artifact, (mtime, mtime))
                results.append(result)

        self.assertTrue(self.offsite_dir.is_dir())
        latest = results[-1]
        assert latest.offsite_database_backup is not None
        assert latest.offsite_uploads_archive is not None
        self.assertEqual(self._read_restaurant_names(latest.offsite_database_backup), ["測試拉麵"])
        self.assertEqual(
            self._read_tar_contents(latest.offsite_uploads_archive),
            {"restaurants/pic.png": b"\x89PNG\r\n\x1a\n1"},
        )

        expected_dbs = [
            "restaurants_20260102_043002.sqlite3",
            "restaurants_20260103_043003.sqlite3",
        ]
        expected_uploads = [
            "uploads_20260102_043002.tar.gz",
            "uploads_20260103_043003.tar.gz",
        ]
        self.assertEqual(sorted(p.name for p in self.backup_dir.glob("restaurants_*.sqlite3")), expected_dbs)
        self.assertEqual(sorted(p.name for p in self.backup_dir.glob("uploads_*.tar.gz")), expected_uploads)
        self.assertEqual(sorted(p.name for p in self.offsite_dir.glob("restaurants_*.sqlite3")), expected_dbs)
        self.assertEqual(sorted(p.name for p in self.offsite_dir.glob("uploads_*.tar.gz")), expected_uploads)

    def test_offsite_replication_with_empty_uploads_copies_db_only(self):
        (self.upload_dir / "restaurants").mkdir(parents=True)
        with patch.dict(os.environ, {"BACKUP_OFFSITE_DIR": str(self.offsite_dir)}):
            result = self.backup_db.run_backup()

        self.assertIsNotNone(result.offsite_database_backup)
        assert result.offsite_database_backup is not None
        self.assertTrue(result.offsite_database_backup.exists())
        self.assertIsNone(result.uploads_archive)
        self.assertIsNone(result.offsite_uploads_archive)
        self.assertEqual(list(self.offsite_dir.glob("uploads_*.tar.gz")), [])

    def test_cli_execution_creates_local_and_offsite_backups(self):
        (self.upload_dir / "restaurants").mkdir(parents=True)
        (self.upload_dir / "restaurants" / "cli.png").write_bytes(b"\x89PNG\r\n\x1a\ncli")
        env = os.environ.copy()
        env.update(
            {
                "DB_PATH": str(self.db_path),
                "UPLOAD_DIR": str(self.upload_dir),
                "BACKUP_DIR": str(self.backup_dir),
                "BACKUP_KEEP": "2",
                "BACKUP_OFFSITE_DIR": str(self.offsite_dir),
                "ADMIN_PASSWORD": "test-password",
                "SESSION_SECRET": "test-secret-" * 8,
            }
        )

        completed = subprocess.run(
            [sys.executable, str(ROOT / "backup_db.py")],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Created backup:", completed.stdout)
        self.assertIn("Created uploads archive:", completed.stdout)
        self.assertIn("Copied backup offsite:", completed.stdout)
        self.assertIn("Copied uploads archive offsite:", completed.stdout)
        self.assertEqual(len(list(self.backup_dir.glob("restaurants_*.sqlite3"))), 1)
        self.assertEqual(len(list(self.backup_dir.glob("uploads_*.tar.gz"))), 1)
        self.assertEqual(len(list(self.offsite_dir.glob("restaurants_*.sqlite3"))), 1)
        self.assertEqual(len(list(self.offsite_dir.glob("uploads_*.tar.gz"))), 1)

    def test_env_example_documents_offsite_backup_dir(self):
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertRegex(env_example, r"(?m)^BACKUP_OFFSITE_DIR=$")

    def test_github_actions_ci_workflow_is_valid_and_runs_all_tests(self):
        workflow_path = ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(workflow_path.is_file(), ".github/workflows/ci.yml must exist")
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        self.assertIsInstance(workflow, dict)

        triggers = workflow.get("on", workflow.get(True))
        if isinstance(triggers, list):
            trigger_names = set(triggers)
        elif isinstance(triggers, dict):
            trigger_names = set(triggers.keys())
        else:
            trigger_names = {triggers}
        self.assertIn("push", trigger_names)
        self.assertIn("pull_request", trigger_names)

        jobs = workflow.get("jobs", {})
        self.assertTrue(jobs, "CI workflow must define at least one job")
        all_steps = [
            step
            for job in jobs.values()
            if isinstance(job, dict)
            for step in job.get("steps", [])
            if isinstance(step, dict)
        ]

        python_versions = [
            str(step.get("with", {}).get("python-version", ""))
            for step in all_steps
            if str(step.get("uses", "")).startswith("actions/setup-python@")
        ]
        self.assertIn("3.11", python_versions)

        node_versions = [
            str(step.get("with", {}).get("node-version", ""))
            for step in all_steps
            if str(step.get("uses", "")).startswith("actions/setup-node@")
        ]
        self.assertIn("20", node_versions)

        run_commands = [str(step.get("run", "")) for step in all_steps if "run" in step]
        combined_runs = "\n".join(run_commands)
        self.assertIn("pip install -r requirements.txt httpx", combined_runs)
        self.assertIn('python -m unittest discover -s tests -p "test_*.py" -v', combined_runs)
        self.assertIn("node tests/test_round3_frontend.js", combined_runs)
        self.assertNotIn("pytest", combined_runs)


if __name__ == "__main__":
    unittest.main()
