"""Wave 2B-1 offline tests: DB hours auto-serialization, open filters, enrich-hours, and Tabelog patrol."""

from contextlib import ExitStack
from datetime import datetime
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from db import RestaurantDB
from extractor import BusinessHoursInfo, TabelogStatusResult
from hours_parser import TOKYO_TZ, serialize_business_hours


class Wave2BWebHoursAndPatrolTests(unittest.TestCase):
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
                    "ADMIN_PASSWORD": "w2b-test-password",
                    "SESSION_SECRET": "w2b-test-secret-" * 8,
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
        self.db = RestaurantDB(str(self.path / "w2b.sqlite3"))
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
            name="營業時間測試店",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13010001/",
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

    def test_db_auto_serializes_hours_on_add_import_update_and_init_backfill(self):
        # add_restaurant auto-serializes when business_hours_json is None
        rid = self.add_shop(
            name="自動解析拉麵",
            business_hours_text="月・火・水・木・金 11:00 - 22:00\n定休日：日曜",
        )
        added = self.db.get(rid)
        self.assertEqual(
            added.business_hours_json,
            serialize_business_hours("月・火・水・木・金 11:00 - 22:00\n定休日：日曜"),
        )
        parsed = json.loads(added.business_hours_json)
        self.assertEqual(parsed["weekdays"]["0"], [[660, 1320]])
        self.assertEqual(parsed["closed_weekdays"], [6])

        # update_restaurant recomputes when business_hours_json is omitted (_UNSET)
        updated = self.db.update_restaurant(
            restaurant_id=rid,
            name=added.name,
            category=added.category,
            area=added.area,
            tabelog_url=added.tabelog_url,
            google_maps_url=added.google_maps_url,
            comments=None,
            keywords=added.keywords,
            business_hours_text="毎日 18:00 - 翌02:00",
        )
        self.assertEqual(
            updated.business_hours_json,
            serialize_business_hours("毎日 18:00 - 翌02:00"),
        )

        # update_restaurant clears business_hours_json when clearing business_hours_text
        cleared = self.db.update_restaurant(
            restaurant_id=rid,
            name=added.name,
            category=added.category,
            area=added.area,
            tabelog_url=added.tabelog_url,
            google_maps_url=added.google_maps_url,
            comments=None,
            keywords=added.keywords,
            business_hours_text=None,
        )
        self.assertIsNone(cleared.business_hours_text)
        self.assertIsNone(cleared.business_hours_json)

        # update_restaurant respects explicit business_hours_json
        explicit_json = '{"schema_version":1,"has_hours":true,"weekdays":{"0":[[600,900]],"1":[],"2":[],"3":[],"4":[],"5":[],"6":[]},"closed_weekdays":[],"irregular_holiday":false,"sunday_open_hint":false}'
        explicit = self.db.update_restaurant(
            restaurant_id=rid,
            name=added.name,
            category=added.category,
            area=added.area,
            tabelog_url=added.tabelog_url,
            google_maps_url=added.google_maps_url,
            comments=None,
            keywords=added.keywords,
            business_hours_text="11:00 - 22:00",
            business_hours_json=explicit_json,
        )
        self.assertEqual(explicit.business_hours_json, explicit_json)

        # update_business_hours persists business_hours_json
        enriched = self.db.update_business_hours(
            restaurant_id=rid,
            business_hours_text="11:30 - 15:00 / 17:30 - 21:00",
            business_hours_updated_at="2026-06-01T00:00:00Z",
        )
        self.assertEqual(
            enriched.business_hours_json,
            serialize_business_hours("11:30 - 15:00 / 17:30 - 21:00"),
        )

        # import_restaurant auto-serializes on insert and update
        imp_id = self.db.import_restaurant(
            restaurant_id=None,
            name="匯入拉麵",
            category="拉麵",
            area="渋谷",
            tabelog_url="https://tabelog.com/tokyo/import-1/",
            google_maps_url=None,
            comments="從表格匯入",
            keywords=["拉麵"],
            business_hours_text="11:00 - 20:00",
            business_hours_updated_at="google-sheet",
        )
        self.assertEqual(
            self.db.get(imp_id).business_hours_json,
            serialize_business_hours("11:00 - 20:00"),
        )
        self.db.import_restaurant(
            restaurant_id=imp_id,
            name="匯入拉麵",
            category="拉麵",
            area="渋谷",
            tabelog_url="https://tabelog.com/tokyo/import-1/",
            google_maps_url=None,
            comments="更新時間",
            keywords=["拉麵"],
            business_hours_text="12:00 - 23:00",
            business_hours_updated_at="google-sheet",
        )
        self.assertEqual(
            self.db.get(imp_id).business_hours_json,
            serialize_business_hours("12:00 - 23:00"),
        )

        # _init() backfills legacy rows where business_hours_text exists and business_hours_json is NULL
        legacy_path = self.path / "legacy_hours.sqlite3"
        legacy_db = RestaurantDB(str(legacy_path))
        legacy_id = legacy_db.add_restaurant(
            name="舊資料有營業時間",
            category="居酒屋",
            area="池袋",
            tabelog_url="https://tabelog.com/tokyo/legacy-hours/",
            google_maps_url=None,
            comments="舊資料",
            keywords=["居酒屋"],
            source_channel_id=1,
            source_message_id=2,
            created_by="tester",
            business_hours_text="17:00 - 23:30",
        )
        unparseable_id = legacy_db.add_restaurant(
            name="舊資料無法解析",
            category="居酒屋",
            area="池袋",
            tabelog_url="https://tabelog.com/tokyo/legacy-unparseable/",
            google_maps_url=None,
            comments="舊資料",
            keywords=["居酒屋"],
            source_channel_id=1,
            source_message_id=3,
            created_by="tester",
            business_hours_text="詳見官網公告",
        )
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute("UPDATE restaurants SET business_hours_json = NULL")
            conn.commit()
        finally:
            conn.close()

        reopened = RestaurantDB(str(legacy_path))
        self.assertEqual(
            reopened.get(legacy_id).business_hours_json,
            serialize_business_hours("17:00 - 23:30"),
        )
        self.assertIsNone(reopened.get(unparseable_id).business_hours_json)

    def test_open_now_and_open_sunday_api_filters_overnight_and_closed_override(self):
        # 2026-06-07 is Sunday (weekday=6), 01:00 JST -> Saturday overnight spillover!
        id_overnight = self.add_shop(
            name="深夜拉麵",
            tabelog_url="https://tabelog.com/tokyo/overnight/",
            business_hours_text="土 20:00 - 翌02:00\n定休日：日曜",
        )
        id_sunday_day = self.add_shop(
            name="週日午間咖哩",
            tabelog_url="https://tabelog.com/tokyo/sunday-day/",
            business_hours_text="毎日 11:00 - 20:00",
        )
        id_closed_shop = self.add_shop(
            name="已閉店名店",
            tabelog_url="https://tabelog.com/tokyo/closed-shop/",
            business_hours_text="24時間営業",
            tabelog_status="closed",
        )
        id_no_hours = self.add_shop(
            name="無營業時間",
            tabelog_url="https://tabelog.com/tokyo/no-hours/",
            business_hours_text=None,
        )

        # Sunday 01:00 JST: overnight is open now (spillover from Sat), closed on Sunday;
        # sunday_day is closed now (opens 11:00), open on Sunday;
        # closed_shop is forced to is_open_now=False & is_open_sunday=False even with 24h hours;
        # no_hours has None for both.
        sunday_1am = datetime(2026, 6, 7, 1, 0, tzinfo=TOKYO_TZ)
        with patch.object(self.admin, "current_tokyo_now", return_value=sunday_1am):
            all_resp = self.client.get("/api/restaurants")
            self.assertEqual(all_resp.status_code, 200)
            by_id = {item["id"]: item for item in all_resp.json()["restaurants"]}

            self.assertIs(by_id[id_overnight]["is_open_now"], True)
            self.assertIs(by_id[id_overnight]["is_open_sunday"], False)
            self.assertIs(by_id[id_sunday_day]["is_open_now"], False)
            self.assertIs(by_id[id_sunday_day]["is_open_sunday"], True)
            self.assertIs(by_id[id_closed_shop]["is_open_now"], False)
            self.assertIs(by_id[id_closed_shop]["is_open_sunday"], False)
            self.assertIsNone(by_id[id_no_hours]["is_open_now"])
            self.assertIsNone(by_id[id_no_hours]["is_open_sunday"])

            open_now_resp = self.client.get("/api/restaurants", params={"open_now": "1"})
            self.assertEqual([r["id"] for r in open_now_resp.json()["restaurants"]], [id_overnight])

            open_sun_resp = self.client.get("/api/restaurants", params={"open_sunday": "1"})
            self.assertEqual([r["id"] for r in open_sun_resp.json()["restaurants"]], [id_sunday_day])

            both_empty = self.client.get("/api/restaurants", params={"open_now": "1", "open_sunday": "1"})
            self.assertEqual(both_empty.json()["restaurants"], [])

        # Sunday 12:30 JST: sunday_day matches both open_now and open_sunday (public & admin)
        sunday_noon = datetime(2026, 6, 7, 12, 30, tzinfo=TOKYO_TZ)
        self.login()
        with patch.object(self.admin, "current_tokyo_now", return_value=sunday_noon):
            pub_both = self.client.get("/api/restaurants", params={"open_now": "1", "open_sunday": "1"})
            self.assertEqual([r["id"] for r in pub_both.json()["restaurants"]], [id_sunday_day])

            adm_both = self.client.get("/api/admin/restaurants", params={"open_now": "1", "open_sunday": "1"})
            self.assertEqual([r["id"] for r in adm_both.json()["restaurants"]], [id_sunday_day])

        # Verify HTML controls on / and /admin
        public_html = self.client.get("/").text
        self.assertIn('id="openNow"', public_html)
        self.assertIn('id="openSunday"', public_html)
        admin_html = self.client.get("/admin").text
        self.assertIn('id="patrolTabelog"', admin_html)

    def test_patrol_tabelog_requires_auth_updates_statuses_advances_queue_and_backfills_coords(self):
        # Unauthenticated request rejected
        unauth = self.client.post("/api/patrol-tabelog", json={"limit": 5})
        self.assertEqual(unauth.status_code, 401)

        id_closed = self.add_shop(
            name="閉店拉麵",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13020001/",
            google_maps_url="https://www.google.com/maps/place/Test/@35.6895,139.6917,17z",
            business_hours_text="11:00 - 22:00",
        )
        legacy_comments = "  原始留言\n保留空格  "
        with self.db.session() as conn:
            conn.execute("UPDATE restaurants SET comments = ? WHERE id = ?", (legacy_comments, id_closed))

        id_relocated = self.add_shop(
            name="搬遷壽司",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13020002/",
            google_maps_url="https://maps.google.com/?q=sushi",
        )
        id_paused = self.add_shop(
            name="暫停燒肉",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13020003/",
            google_maps_url=None,
            latitude=35.6700,
            longitude=139.7600,
        )
        id_unknown = self.add_shop(
            name="連線失敗名店",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13020004/",
            google_maps_url=None,
            tabelog_status="paused",
        )
        id_next_batch = self.add_shop(
            name="下一批店家",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13020005/",
            google_maps_url=None,
        )

        status_by_url = {
            "https://tabelog.com/tokyo/A1304/A130401/13020001/": TabelogStatusResult(status="closed", badge_text="閉店"),
            "https://tabelog.com/tokyo/A1304/A130401/13020002/": TabelogStatusResult(
                status="relocated",
                badge_text="移転",
                relocated_url="https://tabelog.com/tokyo/A1304/A130401/13999999/",
            ),
            "https://tabelog.com/tokyo/A1304/A130401/13020003/": TabelogStatusResult(status="paused", badge_text="掲載保留"),
            "https://tabelog.com/tokyo/A1304/A130401/13020004/": TabelogStatusResult(status="unknown", badge_text="Timeout"),
            "https://tabelog.com/tokyo/A1304/A130401/13020005/": TabelogStatusResult(status="open"),
        }
        tabelog_coords_calls: list[str | None] = []

        def fake_fetch_coords(url: str | None):
            tabelog_coords_calls.append(url)
            if url == "https://tabelog.com/tokyo/A1304/A130401/13020002/":
                return (35.6580, 139.7016)
            return None

        self.login()
        with patch.object(self.admin, "check_tabelog_status", side_effect=lambda u: status_by_url[u]), \
             patch.object(self.admin, "fetch_tabelog_coordinates", side_effect=fake_fetch_coords):
            resp = self.client.post("/api/patrol-tabelog", json={"limit": 4})

        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["checked"], 4)
        self.assertEqual(body["changed"], 3)
        self.assertEqual(body["coords_updated"], 2)
        self.assertEqual(
            body["closed"],
            [{"id": id_closed, "name": "閉店拉麵", "tabelog_status": "closed", "relocated_url": None}],
        )
        self.assertEqual(
            body["relocated"],
            [{
                "id": id_relocated,
                "name": "搬遷壽司",
                "tabelog_status": "relocated",
                "relocated_url": "https://tabelog.com/tokyo/A1304/A130401/13999999/",
            }],
        )
        self.assertEqual(
            body["paused"],
            [{"id": id_paused, "name": "暫停燒肉", "tabelog_status": "paused", "relocated_url": None}],
        )

        # Verify DB state: comments preserved verbatim, coords backfilled, unknown preserved previous status
        closed_shop = self.db.get(id_closed)
        self.assertEqual(closed_shop.tabelog_status, "closed")
        self.assertEqual(closed_shop.comments, legacy_comments)
        self.assertEqual(closed_shop.latitude, 35.6895)
        self.assertEqual(closed_shop.longitude, 139.6917)
        self.assertIsNotNone(closed_shop.tabelog_status_checked_at)
        self.assertEqual(closed_shop.business_hours_json, serialize_business_hours("11:00 - 22:00"))

        relocated_shop = self.db.get(id_relocated)
        self.assertEqual(relocated_shop.tabelog_status, "relocated")
        self.assertEqual(relocated_shop.latitude, 35.6580)
        self.assertEqual(relocated_shop.longitude, 139.7016)
        self.assertIsNotNone(relocated_shop.tabelog_status_checked_at)

        paused_shop = self.db.get(id_paused)
        self.assertEqual(paused_shop.tabelog_status, "paused")
        self.assertEqual(paused_shop.latitude, 35.6700)
        self.assertEqual(paused_shop.longitude, 139.7600)
        self.assertNotIn(paused_shop.tabelog_url, tabelog_coords_calls)

        # Transient unknown preserved previous status ('paused') AND updated checked_at so queue advances
        unknown_shop = self.db.get(id_unknown)
        self.assertEqual(unknown_shop.tabelog_status, "paused")
        self.assertIsNotNone(unknown_shop.tabelog_status_checked_at)

        # Next patrol batch starts with the previously unchecked shop (id_next_batch)
        next_queue = self.db.restaurants_for_tabelog_patrol(limit=1)
        self.assertEqual([shop.id for shop in next_queue], [id_next_batch])

    def test_enrich_hours_persists_business_hours_json_and_backfills_coordinates(self):
        id_gmaps = self.add_shop(
            name="補時間含地圖座標",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13030001/",
            google_maps_url="https://www.google.com/maps/place/Shop/@35.6901,139.7002,17z",
        )
        id_tabelog = self.add_shop(
            name="補時間含Tabelog座標",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13030002/",
            google_maps_url="https://maps.google.com/?q=shop2",
        )
        id_coords_err = self.add_shop(
            name="座標抓取失敗不影響時間",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13030003/",
            google_maps_url=None,
        )

        def fake_hours(url: str | None) -> BusinessHoursInfo:
            return BusinessHoursInfo(
                business_hours_text="11:00 - 21:00\n定休日：水曜",
                business_hours_updated_at="2026-06-07T00:00:00Z",
            )

        def fake_coords(url: str | None):
            if url == "https://tabelog.com/tokyo/A1304/A130401/13030002/":
                return (35.6612, 139.7123)
            if url == "https://tabelog.com/tokyo/A1304/A130401/13030003/":
                raise RuntimeError("transient scrape failure")
            return None

        self.login()
        with patch.object(self.admin, "fetch_tabelog_business_hours", side_effect=fake_hours), \
             patch.object(self.admin, "fetch_tabelog_coordinates", side_effect=fake_coords):
            resp = self.client.post("/api/enrich-hours", json={"limit": 5})

        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["checked"], 3)
        self.assertEqual(body["updated"], 3)
        self.assertEqual(body["coords_updated"], 2)

        expected_json = serialize_business_hours("11:00 - 21:00\n定休日：水曜")
        shop_gmaps = self.db.get(id_gmaps)
        self.assertEqual(shop_gmaps.business_hours_json, expected_json)
        self.assertEqual((shop_gmaps.latitude, shop_gmaps.longitude), (35.6901, 139.7002))

        shop_tabelog = self.db.get(id_tabelog)
        self.assertEqual(shop_tabelog.business_hours_json, expected_json)
        self.assertEqual((shop_tabelog.latitude, shop_tabelog.longitude), (35.6612, 139.7123))

        shop_err = self.db.get(id_coords_err)
        self.assertEqual(shop_err.business_hours_json, expected_json)
        self.assertIsNone(shop_err.latitude)
        self.assertIsNone(shop_err.longitude)


if __name__ == "__main__":
    unittest.main()
