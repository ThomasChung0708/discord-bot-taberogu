"""Behavior and query-count tests for batched tag and comment loading."""

from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import db as db_module
from db import RestaurantDB


PRIVATE_KEYS = {"created_by", "source_channel_id", "source_message_id"}


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@contextmanager
def count_sqlite_activity(database: RestaurantDB):
    stats = {"connections": 0, "selects": [], "all_sql": []}
    original_connect = database.connect

    def tracked_connect():
        stats["connections"] += 1
        conn = original_connect()

        def on_sql(statement: str) -> None:
            stats["all_sql"].append(statement)
            if statement.lstrip().upper().startswith("SELECT"):
                stats["selects"].append(statement)

        conn.set_trace_callback(on_sql)
        return conn

    with patch.object(database, "connect", side_effect=tracked_connect):
        yield stats


class BatchQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.env = patch.dict(os.environ, {
            "DB_PATH": str(cls.root / "startup.sqlite3"),
            "UPLOAD_DIR": str(cls.root / "uploads"),
            "BACKUP_DIR": str(cls.root / "backups"),
            "ADMIN_PASSWORD": "p3-batch-test-password",
            "SESSION_SECRET": "p3-secret-" * 8,
        })
        cls.env.start()
        cls.dotenv = patch("dotenv.load_dotenv")
        cls.dotenv.start()
        cls.previous_admin = sys.modules.pop("admin_app", None)
        cls.admin = importlib.import_module("admin_app")

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("admin_app", None)
        if cls.previous_admin is not None:
            sys.modules["admin_app"] = cls.previous_admin
        cls.env.stop()
        cls.dotenv.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.case_dir = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.case_dir.cleanup)
        self.path = Path(self.case_dir.name)
        self.db = RestaurantDB(str(self.path / "batch.sqlite3"))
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

    def seed_restaurants(self, count: int) -> list[int]:
        ids: list[int] = []
        areas = ["新宿", "渋谷", "池袋", "銀座", "秋葉原"]
        categories = ["ラーメン", "日本料理", "イタリアン", "カレー", "カフェ・スイーツ"]
        for i in range(count):
            name = f"牛カツ名店{i:03d}" if i % 15 == 0 else f"測試餐廳{i:03d}"
            comments = "" if i % 4 == 0 else f"初始心得 {i}"
            keywords = [] if i % 5 == 0 else [f"標籤{i % 7}", f"特色{i}", "排隊名店"]
            rid = self.db.add_restaurant(
                name=name,
                category=categories[i % len(categories)],
                area=areas[i % len(areas)],
                tabelog_url=f"https://tabelog.com/tokyo/shop-{i:03d}/",
                google_maps_url=f"https://maps.google.com/?q=shop-{i:03d}",
                comments=comments,
                keywords=keywords,
                source_channel_id=1000 + i,
                source_message_id=2000 + i,
                created_by=f"secret-creator-{i}",
                recommended_by=f"友人{i % 3}",
                lunch_budget_text="￥1,000～￥1,999" if i % 2 == 0 else None,
                price_updated_at="2026-01-01" if i % 2 == 0 else None,
                business_hours_text="11:00-22:00" if i % 3 == 0 else None,
                business_hours_updated_at="2026-01-01" if i % 3 == 0 else None,
            )
            if i % 3 == 1:
                self.db.append_comment(
                    restaurant_id=rid,
                    comment=f"第一則追加評論 {i}",
                    created_by=f"secret-author-{i}-a",
                    source_message_id=3000 + i,
                )
            elif i % 3 == 2:
                self.db.append_comment(
                    restaurant_id=rid,
                    comment=f"第一則追加評論 {i}",
                    created_by=f"secret-author-{i}-a",
                    source_message_id=3000 + i,
                )
                self.db.append_comment(
                    restaurant_id=rid,
                    comment=f"第二則追加評論 {i}",
                    created_by=f"secret-author-{i}-b",
                    source_message_id=4000 + i,
                )
            ids.append(rid)
        return ids

    def test_db_batch_tag_loading_is_o1_and_matches_single_get(self):
        ids = self.seed_restaurants(55)

        with count_sqlite_activity(self.db) as stats:
            all_rows = self.db.all()
        self.assertEqual(len(all_rows), 55)
        self.assertEqual(stats["connections"], 1)
        self.assertEqual(len(stats["selects"]), 2)
        for restaurant in all_rows:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        with count_sqlite_activity(self.db) as stats:
            missing_prices = self.db.restaurants_missing_prices(limit=60)
        self.assertGreater(len(missing_prices), 20)
        self.assertEqual(stats["connections"], 1)
        self.assertEqual(len(stats["selects"]), 2)
        for restaurant in missing_prices:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        with count_sqlite_activity(self.db) as stats:
            missing_hours = self.db.restaurants_missing_business_hours(limit=60)
        self.assertGreater(len(missing_hours), 30)
        self.assertEqual(stats["connections"], 1)
        self.assertEqual(len(stats["selects"]), 2)
        for restaurant in missing_hours:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        with count_sqlite_activity(self.db) as stats:
            like_hits = self.db.search("測試餐廳", limit=25)
        self.assertEqual(len(like_hits), 25)
        self.assertEqual(stats["connections"], 1)
        self.assertEqual(len(stats["selects"]), 2)
        for restaurant in like_hits:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        with count_sqlite_activity(self.db) as stats:
            normalized_hits = self.db.search("牛かつ", limit=200)
        self.assertEqual(len(normalized_hits), 4)
        self.assertEqual(stats["connections"], 1)
        self.assertLessEqual(len(stats["selects"]), 5)
        for restaurant in normalized_hits:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        with self.db.session() as conn:
            raw_row = conn.execute("SELECT * FROM restaurants WHERE id = ?", (ids[0],)).fetchone()
        self.assertEqual(self.db._row_to_restaurant(raw_row), self.db.get(ids[0]))

    def test_comments_for_many_ordering_edge_cases_and_chunking(self):
        ids = self.seed_restaurants(30)

        with count_sqlite_activity(self.db) as empty_stats:
            self.assertEqual(self.db.comments_for_many([]), {})
        self.assertEqual(empty_stats["connections"], 0)
        self.assertEqual(empty_stats["selects"], [])

        target_id = ids[0]
        with self.db.session() as conn:
            conn.execute("DELETE FROM restaurant_comments WHERE restaurant_id = ?", (target_id,))
            conn.execute(
                """
                INSERT INTO restaurant_comments (restaurant_id, comment, created_by, created_at, source_message_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_id, "later-time", "u1", "2026-02-01 10:00:00", 11),
            )
            conn.execute(
                """
                INSERT INTO restaurant_comments (restaurant_id, comment, created_by, created_at, source_message_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_id, "early-first", "u2", "2026-01-01 10:00:00", 12),
            )
            conn.execute(
                """
                INSERT INTO restaurant_comments (restaurant_id, comment, created_by, created_at, source_message_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_id, "early-second", "u3", "2026-01-01 10:00:00", 13),
            )

        with count_sqlite_activity(self.db) as stats:
            batched = self.db.comments_for_many(rid for rid in [*ids, ids[0], ids[1]])
        self.assertEqual(stats["connections"], 1)
        self.assertEqual(len(stats["selects"]), 1)
        self.assertEqual(set(batched.keys()), set(ids))
        self.assertEqual(
            [item.comment for item in batched[target_id]],
            ["early-first", "early-second", "later-time"],
        )
        for rid in ids:
            self.assertEqual(batched[rid], self.db.comments_for(rid))

        with patch.object(db_module, "_SQLITE_IN_CHUNK_SIZE", 7):
            chunked_comments = self.db.comments_for_many(ids)
            chunked_restaurants = self.db.all()
        for rid in ids:
            self.assertEqual(chunked_comments[rid], self.db.comments_for(rid))
        for restaurant in chunked_restaurants:
            self.assertEqual(restaurant, self.db.get(restaurant.id))

        many_ids = [*ids, *range(10_000, 11_050)]
        large_batch = self.db.comments_for_many(many_ids)
        self.assertEqual(len(large_batch), len(many_ids))
        self.assertEqual(large_batch[target_id], self.db.comments_for(target_id))
        self.assertEqual(large_batch[10_500], [])

    def test_public_and_admin_list_o1_queries_and_byte_identical_json(self):
        small_db = RestaurantDB(str(self.path / "small.sqlite3"))
        with patch.object(self.admin, "db", small_db):
            for i in range(5):
                small_db.add_restaurant(
                    name=f"小量測試{i}",
                    category="ラーメン",
                    area="新宿",
                    tabelog_url=f"https://tabelog.com/tokyo/small-{i}/",
                    google_maps_url=None,
                    comments="好吃",
                    keywords=["濃厚"],
                    source_channel_id=1,
                    source_message_id=i,
                    created_by="creator",
                )
            with count_sqlite_activity(small_db) as small_stats:
                small_resp = self.client.get("/api/restaurants")
            self.assertEqual(small_resp.status_code, 200)
            self.assertEqual(len(small_resp.json()["restaurants"]), 5)

        self.seed_restaurants(55)

        with count_sqlite_activity(self.db) as public_stats:
            public_list_resp = self.client.get("/api/restaurants")
        self.assertEqual(public_list_resp.status_code, 200)
        public_payload = public_list_resp.json()
        self.assertEqual(len(public_payload["restaurants"]), 55)
        self.assertEqual(public_stats["connections"], small_stats["connections"])
        self.assertEqual(len(public_stats["selects"]), len(small_stats["selects"]))
        self.assertEqual(public_stats["connections"], 5)
        self.assertEqual(len(public_stats["selects"]), 6)

        for item in public_payload["restaurants"]:
            single_resp = self.client.get(f"/api/restaurants/{item['id']}")
            self.assertEqual(single_resp.status_code, 200)
            self.assertEqual(canonical_json_bytes(item), canonical_json_bytes(single_resp.json()))
            self.assertFalse(PRIVATE_KEYS.intersection(item))
            self.assertNotIn("secret-author-", item["comments"])
            self.assertNotIn("secret-creator-", item["comments"])
            for comment_item in item["comment_items"]:
                self.assertFalse(PRIVATE_KEYS.intersection(comment_item))

        appended_public = [
            item for item in public_payload["restaurants"] if "追加評論：" in item["comments"]
        ]
        self.assertGreater(len(appended_public), 30)

        self.login()
        with count_sqlite_activity(self.db) as admin_stats:
            admin_list_resp = self.client.get("/api/admin/restaurants")
        self.assertEqual(admin_list_resp.status_code, 200)
        admin_payload = admin_list_resp.json()
        self.assertEqual(len(admin_payload["restaurants"]), 55)
        self.assertEqual(admin_stats["connections"], 5)
        self.assertEqual(len(admin_stats["selects"]), 6)

        for item in admin_payload["restaurants"]:
            single_resp = self.client.get(f"/api/admin/restaurants/{item['id']}")
            self.assertEqual(single_resp.status_code, 200)
            self.assertEqual(canonical_json_bytes(item), canonical_json_bytes(single_resp.json()))
            self.assertTrue(PRIVATE_KEYS.issubset(item))
            for comment_item in item["comment_items"]:
                self.assertIn("created_by", comment_item)
                self.assertIn("source_message_id", comment_item)

        appended_admin = [
            item for item in admin_payload["restaurants"] if "追加評論（secret-author-" in item["comments"]
        ]
        self.assertEqual(len(appended_admin), len(appended_public))

        with count_sqlite_activity(self.db) as search_stats:
            search_resp = self.client.get("/api/restaurants", params={"keyword": "牛かつ"})
        self.assertEqual(search_resp.status_code, 200)
        search_items = search_resp.json()["restaurants"]
        self.assertEqual(len(search_items), 4)
        self.assertEqual(search_stats["connections"], 5)
        self.assertLessEqual(len(search_stats["selects"]), 9)
        for item in search_items:
            single_resp = self.client.get(f"/api/restaurants/{item['id']}")
            self.assertEqual(canonical_json_bytes(item), canonical_json_bytes(single_resp.json()))

        with count_sqlite_activity(self.db) as empty_filter_stats:
            empty_resp = self.client.get("/api/restaurants", params={"area": "不存在地區"})
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(empty_resp.json()["restaurants"], [])
        self.assertEqual(empty_filter_stats["connections"], 4)

    def test_restaurant_to_dict_preloaded_empty_list_skips_db_query(self):
        ids = self.seed_restaurants(1)
        restaurant = self.db.get(ids[0])
        with count_sqlite_activity(self.db) as stats:
            serialized = self.admin.restaurant_to_dict(restaurant, preloaded_comments=[])
        self.assertEqual(stats["connections"], 0)
        self.assertEqual(serialized["comment_items"], [])


if __name__ == "__main__":
    unittest.main()
