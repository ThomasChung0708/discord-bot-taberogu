"""Wave 2A-1 offline tests: schema foundation, visit_status, coordinates, patrol ordering, and sheets sync."""

from contextlib import ExitStack
import importlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from db import (
    RestaurantDB,
    VALID_TABELOG_STATUSES,
    VALID_VISIT_STATUSES,
    normalize_tabelog_status,
    normalize_visit_status,
)
import sheets_sync


class Wave2SchemaAndVisitStatusTests(unittest.TestCase):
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
                    "ADMIN_PASSWORD": "w2-test-password",
                    "SESSION_SECRET": "w2-test-secret-" * 8,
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
        self.db = RestaurantDB(str(self.path / "w2.sqlite3"))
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
        self.admin.login_attempts.clear()
        self.client = TestClient(self.admin.app)
        self.addCleanup(self.client.close)

    def login(self):
        response = self.client.post(
            "/api/admin/login",
            json={"password": self.admin.ADMIN_PASSWORD},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def add_shop(self, **overrides):
        values = dict(
            name="測試拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13000001/",
            google_maps_url="https://maps.google.com/?q=ramen",
            comments="好喝",
            keywords=["濃厚"],
            source_channel_id=101,
            source_message_id=202,
            created_by="tester",
            recommended_by="友人A",
        )
        values.update(overrides)
        return self.db.add_restaurant(**values)

    def test_legacy_sqlite_migration_adds_six_wave2_columns(self):
        legacy_path = self.path / "legacy.sqlite3"
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                """
                CREATE TABLE restaurants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    area TEXT,
                    tabelog_url TEXT,
                    google_maps_url TEXT,
                    image_url TEXT,
                    comments TEXT NOT NULL,
                    keywords_json TEXT NOT NULL,
                    source_channel_id INTEGER NOT NULL,
                    source_message_id INTEGER,
                    created_by TEXT NOT NULL,
                    recommended_by TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    lunch_budget_text TEXT,
                    lunch_budget_min INTEGER,
                    lunch_budget_max INTEGER,
                    dinner_budget_text TEXT,
                    dinner_budget_min INTEGER,
                    dinner_budget_max INTEGER,
                    price_updated_at TEXT,
                    business_hours_text TEXT,
                    business_hours_updated_at TEXT,
                    UNIQUE(name, tabelog_url)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO restaurants (
                    name, category, area, tabelog_url, google_maps_url, comments,
                    keywords_json, source_channel_id, source_message_id, created_by
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("舊資料庫餐廳", "拉麵", "渋谷", "https://tabelog.com/old", None, "舊筆記", '["拉麵"]', 1, 2, "old-user"),
            )
            conn.commit()
        finally:
            conn.close()

        migrated = RestaurantDB(str(legacy_path))
        with migrated.session() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(restaurants)").fetchall()}
        for expected in (
            "visit_status",
            "latitude",
            "longitude",
            "business_hours_json",
            "tabelog_status",
            "tabelog_status_checked_at",
        ):
            self.assertIn(expected, columns)

        rows = migrated.all()
        self.assertEqual(len(rows), 1)
        shop = rows[0]
        self.assertEqual(shop.name, "舊資料庫餐廳")
        self.assertEqual(shop.visit_status, "wishlist")
        self.assertIsNone(shop.latitude)
        self.assertIsNone(shop.longitude)
        self.assertIsNone(shop.business_hours_json)
        self.assertEqual(shop.tabelog_status, "open")
        self.assertIsNone(shop.tabelog_status_checked_at)

    def test_normalizers_and_duplicate_merge_upgrade_and_preservation(self):
        self.assertEqual(VALID_VISIT_STATUSES, ("wishlist", "visited"))
        self.assertEqual(VALID_TABELOG_STATUSES, ("open", "closed", "relocated", "paused", "unknown"))

        for raw in ("wishlist", "WISHLIST", "想去", "口袋名單", "行きたい", "", None, "unexpected"):
            self.assertEqual(normalize_visit_status(raw), "wishlist")
        for raw in ("visited", "VISITED", "已吃過", "踩點", "訪問済"):
            self.assertEqual(normalize_visit_status(raw), "visited")

        for raw in ("open", "OPEN", "", None, "bogus"):
            self.assertEqual(normalize_tabelog_status(raw), "open")
        for raw in ("closed", "relocated", "paused", "unknown"):
            self.assertEqual(normalize_tabelog_status(raw), raw)

        # Initial save as wishlist with coordinates and hours json
        rid = self.add_shop(
            name="牛カツ京都勝牛",
            tabelog_url="https://tabelog.com/tokyo/gyukatsu/",
            visit_status="想去",
            latitude=35.6895,
            longitude=139.6917,
            business_hours_json='{"mon":[["11:00","22:00"]]}',
        )
        saved = self.db.get(rid)
        self.assertEqual(saved.visit_status, "wishlist")
        self.assertEqual(saved.latitude, 35.6895)
        self.assertEqual(saved.longitude, 139.6917)
        self.assertEqual(saved.business_hours_json, '{"mon":[["11:00","22:00"]]}')

        # Duplicate merge upgrades wishlist -> visited and preserves non-null coords/hours_json when incoming is None
        rid2 = self.add_shop(
            name="牛カツ京都勝牛",
            tabelog_url="https://tabelog.com/tokyo/gyukatsu/",
            visit_status="已吃過",
            latitude=None,
            longitude=None,
            business_hours_json=None,
        )
        self.assertEqual(rid2, rid)
        upgraded = self.db.get(rid)
        self.assertEqual(upgraded.visit_status, "visited")
        self.assertEqual(upgraded.latitude, 35.6895)
        self.assertEqual(upgraded.longitude, 139.6917)
        self.assertEqual(upgraded.business_hours_json, '{"mon":[["11:00","22:00"]]}')

        # Subsequent duplicate merge with wishlist must NOT downgrade visited -> wishlist
        self.add_shop(
            name="牛カツ京都勝牛",
            tabelog_url="https://tabelog.com/tokyo/gyukatsu/",
            visit_status="wishlist",
        )
        still_visited = self.db.get(rid)
        self.assertEqual(still_visited.visit_status, "visited")

        # Duplicate merge fills coords/hours_json if existing was None
        rid3 = self.add_shop(name="新店無座標", tabelog_url="https://tabelog.com/tokyo/nocoord/")
        self.assertIsNone(self.db.get(rid3).latitude)
        self.add_shop(
            name="新店無座標",
            tabelog_url="https://tabelog.com/tokyo/nocoord/",
            latitude=35.6580,
            longitude=139.7016,
            business_hours_json='{"tue":[["12:00","21:00"]]}',
        )
        filled = self.db.get(rid3)
        self.assertEqual(filled.latitude, 35.6580)
        self.assertEqual(filled.longitude, 139.7016)
        self.assertEqual(filled.business_hours_json, '{"tue":[["12:00","21:00"]]}')

    def test_search_and_api_visit_status_filtering_and_html_controls(self):
        id_wish = self.add_shop(
            name="牛カツ想去店",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/wish/",
            visit_status="wishlist",
        )
        id_visited = self.add_shop(
            name="牛カツ踩點店",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/visited/",
            visit_status="visited",
        )

        # DB search with SQL LIKE and Japanese normalized fallback (牛かつ -> 牛カツ)
        self.assertEqual([r.id for r in self.db.search("牛かつ", visit_status="wishlist")], [id_wish])
        self.assertEqual([r.id for r in self.db.search("牛かつ", visit_status="visited")], [id_visited])
        self.assertEqual([r.id for r in self.db.search("牛カツ", visit_status="已吃過")], [id_visited])
        self.assertEqual(len(self.db.search("牛かつ")), 2)

        # Public API filtering
        wish_resp = self.client.get("/api/restaurants", params={"visit_status": "wishlist"})
        self.assertEqual(wish_resp.status_code, 200)
        self.assertEqual([r["id"] for r in wish_resp.json()["restaurants"]], [id_wish])

        visited_resp = self.client.get("/api/restaurants", params={"visit_status": "visited", "keyword": "牛かつ"})
        self.assertEqual(visited_resp.status_code, 200)
        self.assertEqual([r["id"] for r in visited_resp.json()["restaurants"]], [id_visited])

        bad_public = self.client.get("/api/restaurants", params={"visit_status": "maybe"})
        self.assertEqual(bad_public.status_code, 400)

        # Admin API filtering
        self.login()
        admin_visited = self.client.get("/api/admin/restaurants", params={"visit_status": "visited"})
        self.assertEqual(admin_visited.status_code, 200)
        self.assertEqual([r["id"] for r in admin_visited.json()["restaurants"]], [id_visited])

        bad_admin = self.client.get("/api/admin/restaurants", params={"visit_status": "invalid"})
        self.assertEqual(bad_admin.status_code, 400)

        # HTML controls exist on public and admin pages
        public_html = self.client.get("/").text
        self.assertIn('id="visitStatus"', public_html)
        admin_html = self.client.get("/admin").text
        for control_id in (
            'id="visitStatusFilter"',
            'id="visitStatusInput"',
            'id="tabelogStatusInput"',
            'id="latitudeInput"',
            'id="longitudeInput"',
        ):
            self.assertIn(control_id, admin_html)

    def test_put_validation_coordinates_clearing_and_omission_preservation(self):
        rid = self.add_shop(
            name="座標測試店",
            visit_status="visited",
            latitude=35.6812,
            longitude=139.7671,
            business_hours_json='{"wed":[["11:30","20:00"]]}',
            tabelog_status="relocated",
            tabelog_status_checked_at="2026-04-01T00:00:00Z",
        )
        legacy_comments = "  原始筆記\n保留空白  "
        with self.db.session() as conn:
            conn.execute("UPDATE restaurants SET comments = ? WHERE id = ?", (legacy_comments, rid))

        self.login()

        # Legacy PUT omitting all Wave 2 fields & comments preserves all existing values byte-exact
        resp = self.client.put(
            f"/api/restaurants/{rid}",
            json={"name": "座標測試店改名", "category": "拉麵", "area": "東京駅"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["name"], "座標測試店改名")
        self.assertEqual(data["comments"], legacy_comments)
        self.assertEqual(data["visit_status"], "visited")
        self.assertEqual(data["latitude"], 35.6812)
        self.assertEqual(data["longitude"], 139.7671)
        self.assertEqual(data["business_hours_json"], '{"wed":[["11:30","20:00"]]}')
        self.assertEqual(data["tabelog_status"], "relocated")
        self.assertEqual(data["tabelog_status_checked_at"], "2026-04-01T00:00:00Z")

        # Invalid visit_status / tabelog_status -> 400
        self.assertEqual(
            self.client.put(
                f"/api/restaurants/{rid}",
                json={"name": "X", "category": "拉麵", "visit_status": "bogus"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                f"/api/restaurants/{rid}",
                json={"name": "X", "category": "拉麵", "tabelog_status": "deleted"},
            ).status_code,
            400,
        )

        # Unpaired or out-of-range coordinates -> 400
        for bad_coords in (
            {"latitude": 35.68},
            {"longitude": 139.76},
            {"latitude": 35.68, "longitude": None},
            {"latitude": None, "longitude": 139.76},
            {"latitude": None},
            {"latitude": 90.001, "longitude": 139.76},
            {"latitude": -91.0, "longitude": 139.76},
            {"latitude": 35.68, "longitude": 180.1},
            {"latitude": 35.68, "longitude": -180.1},
        ):
            with self.subTest(bad_coords=bad_coords):
                bad_resp = self.client.put(
                    f"/api/restaurants/{rid}",
                    json={"name": "X", "category": "拉麵", **bad_coords},
                )
                self.assertEqual(bad_resp.status_code, 400, bad_resp.text)

        # Boundary coordinates (0, 0) and (-90, 180) succeed
        zero_resp = self.client.put(
            f"/api/restaurants/{rid}",
            json={"name": "零座標", "category": "拉麵", "latitude": 0, "longitude": 0},
        )
        self.assertEqual(zero_resp.status_code, 200, zero_resp.text)
        self.assertEqual(zero_resp.json()["latitude"], 0.0)
        self.assertEqual(zero_resp.json()["longitude"], 0.0)

        # Explicit latitude=None, longitude=None clears coordinates
        clear_resp = self.client.put(
            f"/api/restaurants/{rid}",
            json={
                "name": "清空座標",
                "category": "拉麵",
                "latitude": None,
                "longitude": None,
                "visit_status": "wishlist",
                "tabelog_status": "closed",
            },
        )
        self.assertEqual(clear_resp.status_code, 200, clear_resp.text)
        cleared = clear_resp.json()
        self.assertIsNone(cleared["latitude"])
        self.assertIsNone(cleared["longitude"])
        self.assertEqual(cleared["visit_status"], "wishlist")
        self.assertEqual(cleared["tabelog_status"], "closed")

        # Direct DB coordinate validation raises ValueError on bad input
        with self.assertRaises(ValueError):
            self.db.update_restaurant(
                restaurant_id=rid,
                name="Bad",
                category="拉麵",
                area=None,
                tabelog_url=None,
                google_maps_url=None,
                comments=None,
                keywords=[],
                latitude=35.0,
            )

    def test_restaurants_for_tabelog_patrol_ordering(self):
        id_no_url = self.add_shop(name="無網址", tabelog_url=None)
        id_checked_new = self.add_shop(
            name="剛檢查",
            tabelog_url="https://tabelog.com/tokyo/new/",
            tabelog_status_checked_at="2026-05-01T12:00:00Z",
        )
        id_never_1 = self.add_shop(
            name="未檢查1",
            tabelog_url="https://tabelog.com/tokyo/never1/",
            tabelog_status_checked_at=None,
        )
        id_checked_old = self.add_shop(
            name="舊檢查",
            tabelog_url="https://tabelog.com/tokyo/old/",
            tabelog_status_checked_at="2026-01-01T00:00:00Z",
        )
        id_never_2 = self.add_shop(
            name="未檢查2",
            tabelog_url="https://tabelog.com/tokyo/never2/",
            tabelog_status_checked_at=None,
        )

        patrol = self.db.restaurants_for_tabelog_patrol(limit=10)
        patrol_ids = [row.id for row in patrol]
        self.assertNotIn(id_no_url, patrol_ids)
        self.assertEqual(patrol_ids, [id_never_1, id_never_2, id_checked_old, id_checked_new])

        limited = self.db.restaurants_for_tabelog_patrol(limit=2)
        self.assertEqual([row.id for row in limited], [id_never_1, id_never_2])

    def test_sheets_sync_17_column_roundtrip_and_legacy_13_column_fallback(self):
        self.assertEqual(len(sheets_sync.SHEET_HEADERS), 17)
        self.assertEqual(
            sheets_sync.SHEET_HEADERS[-4:],
            ["visit_status", "latitude", "longitude", "tabelog_status"],
        )

        id1 = self.add_shop(
            name="完整同步店",
            area="銀座",
            tabelog_url="https://tabelog.com/tokyo/full/",
            visit_status="visited",
            latitude=35.6721,
            longitude=139.7636,
            tabelog_status="paused",
        )
        id2 = self.add_shop(
            name="零座標同步店",
            area="渋谷",
            tabelog_url="https://tabelog.com/tokyo/zero/",
            visit_status="wishlist",
            latitude=0.0,
            longitude=0.0,
            tabelog_status="open",
        )

        captured_writes = {}

        def fake_build(api, version, credentials=None):
            service = MagicMock()
            spreadsheets = service.spreadsheets.return_value
            spreadsheets.get.return_value.execute.return_value = {
                "sheets": [{"properties": {"title": "restaurants", "sheetId": 42}}]
            }

            def record_update(spreadsheetId, range, valueInputOption, body):
                captured_writes["range"] = range
                captured_writes["values"] = body["values"]
                return MagicMock()

            spreadsheets.values.return_value.update.side_effect = record_update
            spreadsheets.values.return_value.get.side_effect = lambda spreadsheetId, range: MagicMock(
                execute=MagicMock(return_value={"values": captured_writes.get("values", [])})
            )
            return service

        with patch.object(sheets_sync.Credentials, "from_service_account_file", return_value=object()), \
             patch.object(sheets_sync, "build", side_effect=fake_build):
            result = sheets_sync.sync_restaurants_to_sheet(
                restaurants=self.db.all(),
                spreadsheet_id="sheet-123",
                credentials_path=Path(__file__),
                worksheet_name="restaurants",
            )
            self.assertEqual(result.count, 2)
            self.assertEqual(result.verified_count, 2)
            self.assertEqual(captured_writes["values"][0], sheets_sync.SHEET_HEADERS)
            self.assertEqual(len(captured_writes["values"][1]), 17)

            # Read back the 17-column sheet
            rows_17 = sheets_sync.read_restaurants_from_sheet(
                spreadsheet_id="sheet-123",
                credentials_path=Path(__file__),
                worksheet_name="restaurants",
            )

        self.assertEqual(len(rows_17), 2)
        self.assertEqual(rows_17[0]["visit_status"], "visited")
        self.assertEqual(rows_17[0]["latitude"], "35.6721")
        self.assertEqual(rows_17[0]["longitude"], "139.7636")
        self.assertEqual(rows_17[0]["tabelog_status"], "paused")
        self.assertEqual(rows_17[1]["latitude"], "0.0")
        self.assertEqual(rows_17[1]["longitude"], "0.0")

        # Round-trip import into a fresh DB via /api/import-sheet
        fresh_db = RestaurantDB(str(self.path / "fresh.sqlite3"))
        self.login()
        with patch.object(self.admin, "db", fresh_db), \
             patch.object(self.admin, "GOOGLE_SHEETS_ID", "sheet-123"), \
             patch.object(self.admin, "GOOGLE_SERVICE_ACCOUNT_FILE", Path(__file__)), \
             patch.object(self.admin, "read_restaurants_from_sheet", return_value=rows_17):
            import_resp = self.client.post("/api/import-sheet")
        self.assertEqual(import_resp.status_code, 200, import_resp.text)
        self.assertEqual(import_resp.json()["imported"], 2)

        imported_1 = fresh_db.get(id1)
        self.assertEqual(imported_1.visit_status, "visited")
        self.assertEqual(imported_1.latitude, 35.6721)
        self.assertEqual(imported_1.longitude, 139.7636)
        self.assertEqual(imported_1.tabelog_status, "paused")
        imported_2 = fresh_db.get(id2)
        self.assertEqual(imported_2.latitude, 0.0)
        self.assertEqual(imported_2.longitude, 0.0)

        # Legacy 13-column sheet fallback: read_restaurants_from_sheet + /api/import-sheet
        legacy_headers = sheets_sync.SHEET_HEADERS[:13]
        legacy_values = [
            legacy_headers,
            [str(id1), "完整同步店", "拉麵", "銀座", "", "", "https://tabelog.com/tokyo/full/", "更新備註", "", "", "拉麵", "", ""],
            ["", "舊格式新店", "咖哩", "神保町", "", "", "", "新備註", "", "", "咖哩", "", ""],
        ]

        def fake_legacy_build(api, version, credentials=None):
            service = MagicMock()
            spreadsheets = service.spreadsheets.return_value
            spreadsheets.get.return_value.execute.return_value = {
                "sheets": [{"properties": {"title": "restaurants", "sheetId": 42}}]
            }
            spreadsheets.values.return_value.get.return_value.execute.return_value = {
                "values": legacy_values
            }
            return service

        with patch.object(sheets_sync.Credentials, "from_service_account_file", return_value=object()), \
             patch.object(sheets_sync, "build", side_effect=fake_legacy_build):
            legacy_rows = sheets_sync.read_restaurants_from_sheet(
                spreadsheet_id="sheet-123",
                credentials_path=Path(__file__),
                worksheet_name="restaurants",
            )

        self.assertEqual(len(legacy_rows), 2)
        self.assertNotIn("visit_status", legacy_rows[0])

        with patch.object(self.admin, "db", fresh_db), \
             patch.object(self.admin, "GOOGLE_SHEETS_ID", "sheet-123"), \
             patch.object(self.admin, "GOOGLE_SERVICE_ACCOUNT_FILE", Path(__file__)), \
             patch.object(self.admin, "read_restaurants_from_sheet", return_value=legacy_rows):
            legacy_import = self.client.post("/api/import-sheet")
        self.assertEqual(legacy_import.status_code, 200, legacy_import.text)
        self.assertEqual(legacy_import.json()["imported"], 2)

        # Existing row preserves Wave 2 fields when legacy 13-col sheet omits them
        preserved = fresh_db.get(id1)
        self.assertEqual(preserved.comments, "更新備註")
        self.assertEqual(preserved.visit_status, "visited")
        self.assertEqual(preserved.latitude, 35.6721)
        self.assertEqual(preserved.longitude, 139.7636)
        self.assertEqual(preserved.tabelog_status, "paused")

        # Newly inserted row from legacy 13-col sheet gets safe defaults
        new_legacy = fresh_db.search("舊格式新店")[0]
        self.assertEqual(new_legacy.visit_status, "wishlist")
        self.assertIsNone(new_legacy.latitude)
        self.assertIsNone(new_legacy.longitude)
        self.assertEqual(new_legacy.tabelog_status, "open")


if __name__ == "__main__":
    unittest.main()
