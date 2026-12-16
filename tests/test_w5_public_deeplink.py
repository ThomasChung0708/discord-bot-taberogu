"""Wave 5 tests: public page URL deep-linking, share link UI contracts, and frontend JS suite."""

from contextlib import ExitStack
from datetime import datetime
import importlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from db import RestaurantDB
from hours_parser import TOKYO_TZ

ROOT = Path(__file__).resolve().parent.parent


class PublicDeepLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.root = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DB_PATH": str(cls.root / "startup.sqlite3"),
                    "UPLOAD_DIR": str(cls.root / "uploads"),
                    "BACKUP_DIR": str(cls.root / "backups"),
                    "ADMIN_PASSWORD": "w5-test-password",
                    "SESSION_SECRET": "w5-test-secret-" * 8,
                    "GOOGLE_MY_MAPS_URL": "",
                },
            )
        )
        cls.stack.enter_context(patch("dotenv.load_dotenv"))
        previous = sys.modules.pop("admin_app", None)

        def restore_module():
            sys.modules.pop("admin_app", None)
            if previous is not None:
                sys.modules["admin_app"] = previous

        cls.stack.callback(restore_module)
        cls.admin = importlib.import_module("admin_app")

    def setUp(self):
        self.case_dir = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.case_dir.cleanup)
        self.path = Path(self.case_dir.name)
        self.db = RestaurantDB(str(self.path / "w5.sqlite3"))
        self.images = self.path / "restaurants"
        self.images.mkdir()
        for name, value in {
            "db": self.db,
            "DB_PATH": self.db.path,
            "RESTAURANT_IMAGE_DIR": self.images,
            "BACKUP_DIR": self.path / "backups",
        }.items():
            patched = patch.object(self.admin, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.client = TestClient(self.admin.app)
        self.addCleanup(self.client.close)

    def test_public_page_serves_share_controls_with_deeplink_query_params(self):
        response = self.client.get(
            "/",
            params={
                "q": "拉麵",
                "area": "新宿",
                "category": "拉麵",
                "visit": "visited",
                "open_now": "1",
                "open_sunday": "1",
                "shop": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertIn('id="copyShareLink"', html)
        self.assertIn('data-zh="複製搜尋連結"', html)
        self.assertIn('data-ja="検索リンクをコピー"', html)
        self.assertIn('id="shareStatus"', html)
        self.assertIn('role="status"', html)
        self.assertIn('aria-live="polite"', html)
        for control_id in ("keyword", "area", "category", "visitStatus", "openNow", "openSunday", "shopDetail"):
            self.assertIn(f'id="{control_id}"', html)

    def test_public_static_assets_follow_notebook_style_and_deeplink_contracts(self):
        css_resp = self.client.get("/static/css/public.css")
        self.assertEqual(css_resp.status_code, 200)
        css = css_resp.text
        self.assertIn(".share-button", css)
        self.assertIn("min-height:44px", css)
        self.assertIn(".share-button.is-copied", css)
        self.assertIn(".share-status", css)
        self.assertIn("var(--accent)", css)
        self.assertNotIn("backdrop-filter", css)

        js_resp = self.client.get("/static/js/public.js")
        self.assertEqual(js_resp.status_code, 200)
        js = js_resp.text
        for token in (
            "popstate",
            "copyShareLink",
            "複製店家連結",
            "お店のリンクをコピー",
            "已複製連結",
            "コピーしました",
            "clipboard",
            "history.replaceState",
        ):
            self.assertIn(token, js)
        self.assertNotRegex(js, r"\.innerHTML\s*[+]?=")
        self.assertNotIn("insertAdjacentHTML", js)

    def test_api_supports_hydrated_public_filter_combination(self):
        match_id = self.db.add_restaurant(
            name="新宿濃厚拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13090001/",
            google_maps_url=None,
            comments="濃厚好喝",
            keywords=["拉麵", "濃厚"],
            source_channel_id=1,
            source_message_id=1,
            created_by="tester",
            visit_status="visited",
            business_hours_text="毎日 11:00 - 22:00",
        )
        self.db.add_restaurant(
            name="渋谷咖啡廳",
            category="咖啡廳",
            area="渋谷",
            tabelog_url="https://tabelog.com/tokyo/A1303/A130301/13090002/",
            google_maps_url=None,
            comments="手沖咖啡",
            keywords=["咖啡"],
            source_channel_id=1,
            source_message_id=2,
            created_by="tester",
            visit_status="wishlist",
            business_hours_text="月・火・水・木・金 09:00 - 18:00\n定休日：日曜",
        )
        sunday_noon = datetime(2026, 6, 7, 12, 30, tzinfo=TOKYO_TZ)
        with patch.object(self.admin, "current_tokyo_now", return_value=sunday_noon):
            resp = self.client.get(
                "/api/restaurants",
                params={
                    "keyword": "濃厚",
                    "area": "新宿",
                    "category": "ラーメン",
                    "visit_status": "visited",
                    "open_now": "1",
                    "open_sunday": "1",
                },
            )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual([shop["id"] for shop in payload["restaurants"]], [match_id])
        self.assertIn("新宿", payload["areas"])
        self.assertIn("ラーメン", payload["categories"])

        detail = self.client.get(f"/api/restaurants/{match_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["name"], "新宿濃厚拉麵")

    def test_frontend_js_contract_suite_passes(self):
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node runtime is required for frontend contract tests")
        result = subprocess.run(
            [node_bin, str(ROOT / "tests/test_round3_frontend.js")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        self.assertIn("PASS public deeplink & share:", result.stdout)


if __name__ == "__main__":
    unittest.main()
