"""Offline Wave 9 behavioral tests for Partner Restaurant Ingestion REST API and anti-double-save."""

from __future__ import annotations

import ast
import asyncio
from contextlib import ExitStack
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib import error as urllib_error

from fastapi.testclient import TestClient

from db import RestaurantDB
import extractor
import ingest_service

try:
    from tests.test_round4_docs import deployment_issues
except ImportError:
    from test_round4_docs import deployment_issues


ROOT = Path(__file__).resolve().parents[1]
IG_POST_1_RAW = "https://instagram.com/naichen.ramen/p/DhAcncwjz4M?igsh=abc123&utm_source=ig_web"
IG_POST_1_CANON = "https://www.instagram.com/p/DhAcncwjz4M/"
IG_POST_2_CANON = "https://www.instagram.com/reel/SecondVisit99/"
PLACE_ID_GOTANDA = "ChIJU_vi2Wv1GGARCLKhgOQhHkM"
GCS_IMAGE_URL = "https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg"
JPEG_BYTES = b"\xff\xd8\xff\xe0w9-valid-jpeg"


def fake_binary_response(
    chunks: list[bytes],
    *,
    headers: dict[str, str] | None = None,
    url: str | None = None,
) -> SimpleNamespace:
    def iter_content(chunk_size: int = 65536):
        yield from chunks

    return SimpleNamespace(
        headers=headers or {},
        url=url,
        raise_for_status=lambda: None,
        iter_content=iter_content,
        close=lambda: None,
    )


class _FakeUrllibResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> _FakeUrllibResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class PartnerIngestApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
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
                    "ADMIN_PASSWORD": "w9-admin-password",
                    "SESSION_SECRET": "w9-session-secret-" * 6,
                    "GOOGLE_MY_MAPS_URL": "",
                    "GOOGLE_MAPS_SERVER_API_KEY": "",
                    "INGEST_API_KEYS": "",
                },
            )
        )
        cls.stack.enter_context(patch("dotenv.load_dotenv"))
        previous = sys.modules.pop("admin_app", None)

        def restore_module() -> None:
            sys.modules.pop("admin_app", None)
            if previous is not None:
                sys.modules["admin_app"] = previous

        cls.stack.callback(restore_module)
        cls.admin = importlib.import_module("admin_app")

    def setUp(self) -> None:
        self.case_dir = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.case_dir.cleanup)
        self.path = Path(self.case_dir.name)
        self.db = RestaurantDB(str(self.path / "w9.sqlite3"))
        self.upload_dir = self.path / "uploads"
        self.images = self.upload_dir / "restaurants"
        self.images.mkdir(parents=True)
        for name, value in {
            "db": self.db,
            "DB_PATH": self.db.path,
            "UPLOAD_DIR": self.upload_dir,
            "RESTAURANT_IMAGE_DIR": self.images,
            "BACKUP_DIR": self.path / "backups",
            "GOOGLE_MAPS_SERVER_API_KEY": "",
        }.items():
            patched = patch.object(self.admin, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.admin.login_attempts.clear()
        self.admin.ingest_rate_limiter.clear()
        self.client = TestClient(self.admin.app)
        self.addCleanup(self.client.close)

    def _env_patch(self, **overrides: str):
        base = {
            "UPLOAD_DIR": str(self.upload_dir),
            "INGEST_API_KEYS": "奶辰吃拉麵:tok_naichen_secret,iOS捷徑:tok_ios_secret",
            "INGEST_RATE_LIMIT_PER_MINUTE": "30",
            "PUBLIC_BASE_URL": "https://discord-bottaberogudb.org/",
            "GOOGLE_MAPS_SERVER_API_KEY": "",
            "DISCORD_TOKEN": "",
            "INGEST_NOTIFY_CHANNEL_ID": "",
            "ALLOWED_TEXT_CHANNEL_IDS": "",
            "ALLOWED_CHANNEL_IDS": "",
            "PATROL_NOTIFY_CHANNEL_ID": "",
        }
        base.update(overrides)
        return patch.dict(os.environ, base, clear=False)

    def test_module_hygiene_and_docs_security(self) -> None:
        tree = ast.parse((ROOT / "ingest_service.py").read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("openai", imported)
        self.assertNotIn("bot", imported)
        self.assertNotIn("dotenv", imported)

        partner_doc = (ROOT / "docs/PARTNER_INGEST_API.md").read_text(encoding="utf-8")
        self.assertEqual(deployment_issues(partner_doc), [])
        for token in (
            "POST https://discord-bottaberogudb.org/api/v1/ingest/restaurants",
            "Authorization: Bearer",
            "notify_discord",
            "INGEST_API_KEYS",
            "INGEST_API_SKIP_BOT_IDS",
            "google_place_id",
            "instagram_url",
            "curl",
            "requests.post",
            "fetch(",
        ):
            self.assertIn(token, partner_doc)

    def test_auth_503_when_unset_401_on_invalid_token_cookie_isolation_and_429_rate_limit(self) -> None:
        # 1. 503 when INGEST_API_KEYS is unset/empty, even if admin session cookie is logged in.
        login_res = self.client.post("/api/admin/login", json={"password": self.admin.ADMIN_PASSWORD})
        self.assertEqual(login_res.status_code, 200)

        with self._env_patch(INGEST_API_KEYS="   "):
            res = self.client.post("/api/v1/ingest/restaurants", json={"name": "測試拉麵"})
            self.assertEqual(res.status_code, 503)

        # 2. 401 on missing / wrong Bearer token; admin cookie does not bypass Bearer auth.
        with self._env_patch():
            for headers in (
                {},
                {"Authorization": "Basic dXNlcjpwYXNz"},
                {"Authorization": "Bearer "},
                {"Authorization": "Bearer wrong-token"},
            ):
                with self.subTest(headers=headers):
                    res = self.client.post("/api/v1/ingest/restaurants", json={"name": "測試拉麵"}, headers=headers)
                    self.assertEqual(res.status_code, 401)
                    self.assertEqual(res.headers.get("www-authenticate"), "Bearer")

            # Bearer token does not grant access to /api/admin/restaurants.
            self.client.post("/api/admin/logout")
            admin_res = self.client.get(
                "/api/admin/restaurants",
                headers={"Authorization": "Bearer tok_naichen_secret"},
            )
            self.assertEqual(admin_res.status_code, 401)

        # 3. Single token entry without ':' defaults partner name to 'API'.
        with self._env_patch(INGEST_API_KEYS="solo_secret_token"):
            res = self.client.post(
                "/api/v1/ingest/restaurants",
                json={"name": "單純金鑰店"},
                headers={"Authorization": "Bearer solo_secret_token"},
            )
            self.assertEqual(res.status_code, 201, res.text)
            self.assertEqual(res.json()["restaurant"]["recommended_by"], "API")

        # 4. 429 rate limit exceeded with Retry-After header.
        self.admin.ingest_rate_limiter.clear()
        with self._env_patch(INGEST_RATE_LIMIT_PER_MINUTE="2"):
            headers = {"Authorization": "Bearer tok_naichen_secret"}
            r1 = self.client.post("/api/v1/ingest/restaurants", json={"name": "限流測試1"}, headers=headers)
            r2 = self.client.post("/api/v1/ingest/restaurants", json={"name": "限流測試2"}, headers=headers)
            r3 = self.client.post("/api/v1/ingest/restaurants", json={"name": "限流測試3"}, headers=headers)
            self.assertEqual(r1.status_code, 201)
            self.assertEqual(r2.status_code, 201)
            self.assertEqual(r3.status_code, 429)
            self.assertTrue(int(r3.headers.get("retry-after", "0")) >= 1)

    def test_boundary_validation_rejects_invalid_payloads_with_400_and_422(self) -> None:
        headers = {"Authorization": "Bearer tok_naichen_secret"}
        with self._env_patch():
            bad_json = self.client.post(
                "/api/v1/ingest/restaurants",
                content="{not-valid-json",
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(bad_json.status_code, 400)

            invalid_payloads = [
                {"name": "   "},
                {"name": "A" * 201},
                {"name": "店", "visit_status": "maybe"},
                {"name": "店", "visited_at": "2026-02-31"},
                {"name": "店", "price_jpy": True},
                {"name": "店", "price_jpy": -100},
                {"name": "店", "price_jpy": "abc"},
                {"name": "店", "latitude": 35.68},
                {"name": "店", "latitude": True, "longitude": 139.7},
                {"name": "店", "latitude": 95.0, "longitude": 139.7},
                {"name": "店", "instagram_url": "http://www.instagram.com/p/DhAcncwjz4M/"},
                {"name": "店", "instagram_url": "https://www.instagram.com/naichen.ramen/"},
                {"name": "店", "tabelog_url": "http://tabelog.com/tokyo/A1316/A131603/13000001/"},
                {"name": "店", "tabelog_url": "https://tabelog.com/rstLst/ramen/"},
                {"name": "店", "google_place_id": "../etc/passwd"},
                {"name": "店", "google_maps_url": "https://evil.example/maps/place/foo"},
                {"name": "店", "image_url": "http://storage.googleapis.com/bucket/a.jpg"},
                {"name": "店", "image_url": "/uploads/restaurants/local.jpg"},
                {"name": "店", "discord_channel_id": "not-a-number"},
                {"name": "店", "discord_channel_id": True},
            ]
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    res = self.client.post("/api/v1/ingest/restaurants", json=payload, headers=headers)
                    self.assertEqual(res.status_code, 422, f"Expected 422 for {payload}, got {res.status_code}: {res.text}")
        self.assertEqual(self.db.all(), [])

    def test_201_happy_path_enrichment_station_area_image_cache_sanitization_and_zero_openai_discord(self) -> None:
        headers = {"Authorization": "Bearer tok_naichen_secret"}
        place_details = extractor.GooglePlaceDetails(
            latitude=35.626412,
            longitude=139.723411,
            google_maps_url=None,
            business_hours_text="月曜日: 11:00～22:00\n日曜日: 11:00～21:00",
            business_status="open",
            price_text="￥1,000～￥1,999",
            price_min=1000,
            price_max=1999,
        )

        with (
            self._env_patch(GOOGLE_MAPS_SERVER_API_KEY="places-test-key", DISCORD_TOKEN="bot-tok", INGEST_NOTIFY_CHANNEL_ID="111"),
            patch.object(extractor, "fetch_google_place_details_by_id", return_value=place_details) as by_id_mock,
            patch.object(extractor, "fetch_google_place_details", side_effect=AssertionError("must use by_id first")),
            patch.object(
                extractor.requests,
                "get",
                return_value=fake_binary_response([JPEG_BYTES], headers={"Content-Length": str(len(JPEG_BYTES))}, url=GCS_IMAGE_URL),
            ),
            patch.object(
                ingest_service.urllib_request,
                "urlopen",
                side_effect=AssertionError("notify_discord defaults to False: zero Discord HTTP calls allowed"),
            ),
            patch("openai.OpenAI", side_effect=AssertionError("zero OpenAI calls allowed")),
        ):
            res = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "  平太周 味庵  ",
                    "area": "五反田駅徒歩4分",
                    "category": "拉麵",
                    "visited_at": "2026.10.01",
                    "dish": "こってり 特別套餐",
                    "price_jpy": "¥1630",
                    "comment": "背脂爆量但意外順口",
                    "instagram_url": IG_POST_1_RAW,
                    "google_place_id": PLACE_ID_GOTANDA,
                    "image_url": GCS_IMAGE_URL,
                    "tags": ["背脂", "濃厚"],
                },
            )

        self.assertEqual(res.status_code, 201, res.text)
        by_id_mock.assert_called_once_with(PLACE_ID_GOTANDA, api_key="places-test-key")

        body = res.json()
        rid = body["restaurant_id"]
        self.assertTrue(body["ok"])
        self.assertEqual(body["action"], "created")
        self.assertEqual(body["detail_url"], f"https://discord-bottaberogudb.org/?shop={rid}")
        self.assertEqual(body["map_url"], f"https://discord-bottaberogudb.org/map?shop={rid}")
        self.assertFalse(body["discord_notified"])
        self.assertEqual(body["warnings"], [])

        pub = body["restaurant"]
        self.assertEqual(pub["name"], "平太周 味庵")
        self.assertEqual(pub["area"], "五反田")
        self.assertEqual(pub["category"], "ラーメン")
        self.assertEqual(pub["visit_status"], "visited")
        self.assertEqual(pub["recommended_by"], "奶辰吃拉麵")
        self.assertEqual((pub["latitude"], pub["longitude"]), (35.626412, 139.723411))
        self.assertEqual(pub["dinner_budget_text"], "￥1,000～￥1,999")
        self.assertIn("月曜日: 11:00～22:00", pub["business_hours_text"])
        self.assertTrue(pub["is_open_sunday"])
        # Synthesized standard query_place_id URL because Places returned google_maps_url=None
        self.assertIn(f"query_place_id={PLACE_ID_GOTANDA}", pub["google_maps_url"])
        self.assertTrue(pub["google_maps_url"].startswith("https://www.google.com/maps/search/?"))
        # Image cached locally
        self.assertTrue(pub["image_url"].startswith("/uploads/restaurants/"))
        saved_file = self.images / pub["image_url"].rsplit("/", 1)[-1]
        self.assertEqual(saved_file.read_bytes(), JPEG_BYTES)
        # Comment structured cleanly with canonical IG URL
        self.assertIn("造訪日期：2026-10-01", pub["comments"])
        self.assertIn("品項：こってり 特別套餐（¥1,630）", pub["comments"])
        self.assertIn("背脂爆量但意外順口", pub["comments"])
        self.assertIn(f"Instagram: {IG_POST_1_CANON}", pub["comments"])
        # Private fields stripped
        for private_key in ("source_channel_id", "source_message_id", "created_by"):
            self.assertNotIn(private_key, pub)
            for item in pub["comment_items"]:
                self.assertNotIn(private_key, item)

    def test_caller_values_override_places_and_failed_image_still_succeeds_with_warning(self) -> None:
        headers = {"Authorization": "Bearer tok_ios_secret"}
        place_details = extractor.GooglePlaceDetails(
            latitude=35.0,
            longitude=139.0,
            google_maps_url="https://maps.google.com/?cid=12345",
            business_hours_text="火曜日: 12:00～20:00",
            price_text="￥2,000～￥2,999",
            price_min=2000,
            price_max=2999,
        )
        with (
            self._env_patch(GOOGLE_MAPS_SERVER_API_KEY="places-test-key", PUBLIC_BASE_URL="", PUBLIC_WEB_URL=""),
            patch.object(extractor, "fetch_google_place_details", return_value=place_details),
        ):
            res = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "明填覆蓋測試店",
                    "nearest_station": "池尻大橋駅南口から徒歩6分",
                    "latitude": 35.650241,
                    "longitude": 139.684512,
                    "dinner_budget_text": "￥1,000～￥1,500",
                    "visited_at": "2026-10-01",
                    "dish": "鹽味拉麵",
                    "price_jpy": 1200,
                    "comment": "2026-10-01 點了鹽味拉麵 ¥1200，湯很清甜",
                    "image_url": "https://untrusted-domain.example.com/photo.jpg",
                },
            )

        self.assertEqual(res.status_code, 201, res.text)
        body = res.json()
        self.assertEqual(body["detail_url"], f"http://testserver/?shop={body['restaurant_id']}")
        self.assertEqual(body["map_url"], f"http://testserver/map?shop={body['restaurant_id']}")
        self.assertEqual(len(body["warnings"]), 1)
        self.assertIn("圖片", body["warnings"][0])
        pub = body["restaurant"]
        self.assertEqual(pub["area"], "池尻大橋")
        self.assertEqual(pub["category"], "未分類")
        self.assertEqual(pub["recommended_by"], "iOS捷徑")
        # Caller-supplied coords & budget win over Places fallback; missing hours & maps URL filled from Places.
        self.assertEqual((pub["latitude"], pub["longitude"]), (35.650241, 139.684512))
        self.assertEqual(pub["dinner_budget_text"], "￥1,000～￥1,500")
        self.assertEqual(pub["google_maps_url"], "https://maps.google.com/?cid=12345")
        self.assertIn("火曜日: 12:00～20:00", pub["business_hours_text"])
        self.assertIsNone(pub["image_url"])
        # No duplication of dish/price/date already present in comment
        self.assertEqual(pub["comments"], "2026-10-01 點了鹽味拉麵 ¥1200，湯很清甜")

    def test_exact_idempotency_and_multi_key_second_visit_convergence(self) -> None:
        headers = {"Authorization": "Bearer tok_naichen_secret"}
        with self._env_patch():
            # 1. Create via google_place_id + IG post 1 (tabelog_url=None)
            base_payload = {
                "name": "中華そば 千乃鶏",
                "station": "池尻大橋駅徒歩5分",
                "category": "拉麵",
                "visit_status": "wishlist",
                "comment": "看起來超好吃先筆記",
                "instagram_url": IG_POST_1_RAW,
                "google_place_id": PLACE_ID_GOTANDA,
                "google_maps_url": "https://maps.google.com/?cid=5534634866898940424",
                "tags": ["醬油"],
            }
            first = self.client.post("/api/v1/ingest/restaurants", headers=headers, json=base_payload)
            self.assertEqual(first.status_code, 201, first.text)
            rid = first.json()["restaurant_id"]
            self.assertEqual(len(self.db.all()), 1)
            self.assertEqual(len(self.db.comments_for(rid)), 1)

            # 2. Exact retry with canonicalized IG URL -> 200 unchanged, zero duplicate comments
            retry_payload = dict(base_payload, instagram_url=IG_POST_1_CANON)
            second = self.client.post("/api/v1/ingest/restaurants", headers=headers, json=retry_payload)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.json()["action"], "unchanged")
            self.assertEqual(second.json()["restaurant_id"], rid)
            self.assertEqual(len(self.db.all()), 1)
            self.assertEqual(len(self.db.comments_for(rid)), 1)

            # 3. Same IG URL with newly supplied coords + visited upgrade -> 200 updated, still 1 comment
            backfill_payload = dict(
                retry_payload,
                visit_status="visited",
                latitude=35.650241,
                longitude=139.684512,
            )
            third = self.client.post("/api/v1/ingest/restaurants", headers=headers, json=backfill_payload)
            self.assertEqual(third.status_code, 200, third.text)
            self.assertEqual(third.json()["action"], "updated")
            self.assertEqual(third.json()["restaurant"]["visit_status"], "visited")
            self.assertEqual(
                (third.json()["restaurant"]["latitude"], third.json()["restaurant"]["longitude"]),
                (35.650241, 139.684512),
            )
            self.assertEqual(len(self.db.all()), 1)
            self.assertEqual(len(self.db.comments_for(rid)), 1)

            # 4. Second visit matching by google_place_id (even with different spelling & cid-only maps URL)
            second_visit = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "千乃鶏 池尻大橋本店",
                    "area": "池尻大橋",
                    "visited_at": "2026-10-15",
                    "dish": "特製塩中華そば",
                    "price_jpy": 1450,
                    "comment": "二訪鹽味更驚豔",
                    "instagram_url": IG_POST_2_CANON,
                    "google_place_id": PLACE_ID_GOTANDA,
                    "tags": ["鹽味"],
                },
            )
            self.assertEqual(second_visit.status_code, 200, second_visit.text)
            self.assertEqual(second_visit.json()["action"], "updated")
            self.assertEqual(second_visit.json()["restaurant_id"], rid)
            self.assertEqual(len(self.db.all()), 1)
            self.assertEqual(len(self.db.comments_for(rid)), 2)
            self.assertIn("鹽味", second_visit.json()["restaurant"]["tags"])
            self.assertIn("醬油", second_visit.json()["restaurant"]["tags"])
            # Repeating second visit again is idempotent (unchanged, still 2 comments)
            repeat_second_visit = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "千乃鶏 池尻大橋本店",
                    "area": "池尻大橋",
                    "visited_at": "2026-10-15",
                    "dish": "特製塩中華そば",
                    "price_jpy": 1450,
                    "comment": "二訪鹽味更驚豔",
                    "instagram_url": IG_POST_2_CANON,
                    "google_place_id": PLACE_ID_GOTANDA,
                    "tags": ["鹽味"],
                },
            )
            self.assertEqual(repeat_second_visit.status_code, 200)
            self.assertEqual(repeat_second_visit.json()["action"], "unchanged")
            self.assertEqual(len(self.db.comments_for(rid)), 2)

            # 5. Normalized (name, area) dedup with tabelog_url=None and no IG URL
            no_ig_1 = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={"name": "麵屋 零網址", "area": "五反田駅徒歩3分", "comment": "初訪豚骨拉麵"},
            )
            self.assertEqual(no_ig_1.status_code, 201)
            no_ig_id = no_ig_1.json()["restaurant_id"]

            no_ig_dup = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={"name": "麵屋零網址", "area": "五反田", "comment": "初訪豚骨拉麵"},
            )
            self.assertEqual(no_ig_dup.status_code, 200)
            self.assertEqual(no_ig_dup.json()["action"], "unchanged")
            self.assertEqual(no_ig_dup.json()["restaurant_id"], no_ig_id)
            self.assertEqual(len(self.db.comments_for(no_ig_id)), 1)

            no_ig_visit2 = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "麵屋 零網址",
                    "area": "五反田",
                    "comment": "二訪改點沾麵超濃",
                    "tabelog_url": "https://s.tabelog.com/tokyo/A1316/A131603/13099999/?lid=top",
                },
            )
            self.assertEqual(no_ig_visit2.status_code, 200)
            self.assertEqual(no_ig_visit2.json()["action"], "updated")
            self.assertEqual(no_ig_visit2.json()["restaurant_id"], no_ig_id)
            self.assertEqual(
                no_ig_visit2.json()["restaurant"]["tabelog_url"],
                "https://tabelog.com/tokyo/A1316/A131603/13099999/",
            )
            self.assertEqual(len(self.db.comments_for(no_ig_id)), 2)
            self.assertEqual(len(self.db.all()), 2)

            # 6. Canonical tabelog_url priority match across different name spelling
            tabelog_match = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "麵屋 零網址 五反田店",
                    "tabelog_url": "https://tabelog.com/tokyo/A1316/A131603/13099999/dtlrvwlst/",
                    "comment": "三訪補完",
                },
            )
            self.assertEqual(tabelog_match.status_code, 200)
            self.assertEqual(tabelog_match.json()["restaurant_id"], no_ig_id)
            self.assertEqual(len(self.db.comments_for(no_ig_id)), 3)
            self.assertEqual(len(self.db.all()), 2)

    def test_optional_discord_notification_allowlist_zero_mentions_and_graceful_failure(self) -> None:
        headers = {"Authorization": "Bearer tok_naichen_secret"}
        captured_requests: list[tuple[str, dict, dict]] = []

        def fake_urlopen(req, timeout=10):
            captured_requests.append(
                (req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8")))
            )
            return _FakeUrllibResponse(200)

        with (
            self._env_patch(
                DISCORD_TOKEN="bot-secret-token",
                ALLOWED_TEXT_CHANNEL_IDS="111222333,444555666",
                INGEST_NOTIFY_CHANNEL_ID="111222333",
            ),
            patch.object(ingest_service.urllib_request, "urlopen", side_effect=fake_urlopen),
        ):
            # 1. Refuses non-allowed discord_channel_id with 403 and zero DB write / HTTP call
            forbidden = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "未授權頻道測試",
                    "notify_discord": True,
                    "discord_channel_id": "999888777",
                },
            )
            self.assertEqual(forbidden.status_code, 403, forbidden.text)
            self.assertEqual(captured_requests, [])
            self.assertEqual(self.db.all(), [])

            # 2. Allowed channel posts zero-mention embed with sanitized mentions and deep links
            ok = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "通知測試拉麵 @everyone",
                    "area": "新宿",
                    "category": "拉麵",
                    "visited_at": "2026-10-20",
                    "comment": "推 <@12345> @here 湯頭超讚",
                    "notify_discord": True,
                    "discord_channel_id": 444555666,
                },
            )
            self.assertEqual(ok.status_code, 201, ok.text)
            body = ok.json()
            self.assertTrue(body["discord_notified"])
            self.assertEqual(body["warnings"], [])
            self.assertEqual(len(captured_requests), 1)
            url, req_headers, payload = captured_requests[0]
            self.assertEqual(url, "https://discord.com/api/v10/channels/444555666/messages")
            self.assertEqual(req_headers.get("Authorization"), "Bot bot-secret-token")
            self.assertEqual(payload["allowed_mentions"], {"parse": []})
            embed = payload["embeds"][0]
            self.assertNotIn("@everyone", embed["title"])
            self.assertNotIn("<@12345>", embed["description"])
            self.assertNotIn("@here", embed["description"])
            links_field = next(f["value"] for f in embed["fields"] if f["name"] == "連結")
            self.assertIn(body["detail_url"], links_field)
            self.assertIn(body["map_url"], links_field)

            # 3. Retry of exact same payload is unchanged and does NOT spam Discord again
            retry = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={
                    "name": "通知測試拉麵 @everyone",
                    "area": "新宿",
                    "category": "拉麵",
                    "visited_at": "2026-10-20",
                    "comment": "推 <@12345> @here 湯頭超讚",
                    "notify_discord": True,
                    "discord_channel_id": 444555666,
                },
            )
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json()["action"], "unchanged")
            self.assertFalse(retry.json()["discord_notified"])
            self.assertEqual(len(captured_requests), 1)

        # 4. Discord REST failure or missing DISCORD_TOKEN keeps DB save intact and reports warning
        with (
            self._env_patch(
                DISCORD_TOKEN="bot-secret-token",
                ALLOWED_CHANNEL_IDS="111222333",
            ),
            patch.object(
                ingest_service.urllib_request,
                "urlopen",
                side_effect=urllib_error.HTTPError(
                    url="https://discord.com/api/v10/channels/111222333/messages",
                    code=500,
                    msg="Server Error",
                    hdrs=None,
                    fp=None,
                ),
            ),
        ):
            failed_notify = self.client.post(
                "/api/v1/ingest/restaurants",
                headers=headers,
                json={"name": "通知失敗照樣存", "notify_discord": True},
            )
            self.assertEqual(failed_notify.status_code, 201)
            self.assertFalse(failed_notify.json()["discord_notified"])
            self.assertTrue(any("HTTP 500" in w for w in failed_notify.json()["warnings"]))
            self.assertIsNotNone(self.db.get(failed_notify.json()["restaurant_id"]))


class BotAntiDoubleSaveTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.root = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DB_PATH": str(cls.root / "startup.sqlite3"),
                    "DISCORD_TOKEN": "offline-w9-token",
                    "OPENAI_API_KEY": "offline-w9-key",
                },
            )
        )
        cls.stack.enter_context(patch("dotenv.load_dotenv"))
        cls.stack.enter_context(patch("openai.OpenAI"))
        previous = sys.modules.pop("bot", None)

        def restore() -> None:
            sys.modules.pop("bot", None)
            if previous is not None:
                sys.modules["bot"] = previous

        cls.stack.callback(restore)
        cls.bot = importlib.import_module("bot")
        cls.stack.callback(lambda: asyncio.run(cls.bot.client.close()))

    def setUp(self) -> None:
        case = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(case.cleanup)
        self.case_path = Path(case.name)
        self.db = RestaurantDB(str(self.case_path / "bot_w9.sqlite3"))
        self.case_stack = ExitStack()
        self.addCleanup(self.case_stack.close)
        self.case_stack.enter_context(patch.object(self.bot, "db", self.db))
        self.case_stack.enter_context(patch.object(self.bot, "AUTO_SAVE_RESTAURANT_LINKS", True))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_NAMES", {"食べログ"}))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_IDS", set()))
        self.bot_user = SimpleNamespace(id=999, bot=True, display_name="食べログBOT")
        self.case_stack.enter_context(
            patch.object(self.bot.client, "_connection", SimpleNamespace(user=self.bot_user))
        )

    def _make_partner_bot_message(self, *, author_id: int = 4242) -> SimpleNamespace:
        embed = SimpleNamespace(
            title="平太周 味庵",
            url=f"https://www.google.com/maps/search/?api=1&query=%E5%B9%B3%E5%A4%AA%E5%91%A8&query_place_id={PLACE_ID_GOTANDA}",
            description="五反田背脂拉麵",
            fields=[SimpleNamespace(name="地區", value="五反田")],
            image=SimpleNamespace(url=None, proxy_url=None),
            thumbnail=SimpleNamespace(url=None, proxy_url=None),
        )
        return SimpleNamespace(
            id=8001,
            content=IG_POST_1_RAW,
            author=SimpleNamespace(id=author_id, display_name="奶辰吃拉麵", bot=True),
            channel=SimpleNamespace(id=111, name="食べログ"),
            guild=SimpleNamespace(id=222),
            embeds=[embed],
            attachments=[],
            mentions=[],
            reference=None,
            reply=AsyncMock(),
        )

    async def test_skip_bot_ids_blocks_auto_save_but_preserves_manual_context_menu_save(self) -> None:
        msg = self._make_partner_bot_message(author_id=4242)
        extracted = extractor.ExtractionResult(
            name="平太周 味庵",
            category="拉麵",
            area="五反田",
            tabelog_url=None,
            google_maps_url=msg.embeds[0].url,
            image_url=None,
            comments=f"五反田背脂拉麵\nInstagram: {IG_POST_1_CANON}",
            keywords=["背脂"],
            reason="單一拉麵店",
            post_kind="single_restaurant",
            visit_status="visited",
        )

        with (
            patch.object(self.bot, "INGEST_API_SKIP_BOT_IDS", {4242}),
            patch.object(
                self.bot,
                "extract_restaurant",
                side_effect=AssertionError("auto-save must skip INGEST_API_SKIP_BOT_IDS without calling extractor"),
            ),
        ):
            await self.bot.on_message(msg)

        msg.reply.assert_not_awaited()
        self.assertEqual(self.db.all(), [])

        # Human right-click "保存餐廳資訊" on the same bot message still works.
        interaction = SimpleNamespace(
            channel=SimpleNamespace(id=111, name="食べログ"),
            channel_id=111,
            user=SimpleNamespace(id=77, display_name="Thomas"),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=9901))),
        )
        with (
            patch.object(self.bot, "INGEST_API_SKIP_BOT_IDS", {4242}),
            patch.object(self.bot, "extract_restaurant", return_value=extracted),
        ):
            await self.bot.save_restaurant_from_message.callback(interaction, msg)

        interaction.followup.send.assert_awaited_once()
        self.assertEqual(len(self.db.all()), 1)
        self.assertEqual(self.db.all()[0].name, "平太周 味庵")

    async def test_dual_run_bot_auto_save_deduplicates_against_partner_api_ingested_post(self) -> None:
        # Step 1: Partner API ingests the IG post first.
        payload = ingest_service.PartnerIngestPayload.model_validate(
            {
                "name": "平太周 味庵",
                "area": "五反田駅徒歩4分",
                "category": "拉麵",
                "visited_at": "2026-10-01",
                "dish": "こってり 特別套餐",
                "price_jpy": 1630,
                "comment": "背脂爆量超香",
                "instagram_url": IG_POST_1_CANON,
                "google_place_id": PLACE_ID_GOTANDA,
            }
        )
        outcome = ingest_service.ingest_partner_restaurant(
            db=self.db,
            payload=payload,
            partner_name="奶辰吃拉麵",
            public_base_url="https://discord-bottaberogudb.org",
            env={},
            serialize_public_restaurant=lambda r: {"id": r.id, "name": r.name},
        )
        self.assertEqual(outcome.status_code, 201)
        api_id = outcome.body["restaurant_id"]
        self.assertEqual(len(self.db.all()), 1)
        self.assertEqual(len(self.db.comments_for(api_id)), 1)

        # Step 2: Before adding bot ID to INGEST_API_SKIP_BOT_IDS, external bot posts card in #食べログ.
        msg = self._make_partner_bot_message(author_id=4242)
        extracted = extractor.ExtractionResult(
            name="平太周 味庵 五反田",
            category="拉麵",
            area="五反田",
            tabelog_url="https://tabelog.com/tokyo/A1316/A131603/13012345/",
            google_maps_url=msg.embeds[0].url,
            image_url=None,
            comments=f"機器人貼文重複摘要\nInstagram: {IG_POST_1_RAW}",
            keywords=["拉麵"],
            reason="ok",
            post_kind="single_restaurant",
            visit_status="visited",
        )
        with (
            patch.object(self.bot, "INGEST_API_SKIP_BOT_IDS", set()),
            patch.object(self.bot, "extract_restaurant", return_value=extracted),
        ):
            await self.bot.on_message(msg)

        # Must converge onto the same single row and NOT duplicate the already-ingested IG post comment.
        all_rows = self.db.all()
        self.assertEqual(len(all_rows), 1)
        self.assertEqual(all_rows[0].id, api_id)
        self.assertEqual(all_rows[0].tabelog_url, "https://tabelog.com/tokyo/A1316/A131603/13012345/")
        self.assertEqual(len(self.db.comments_for(api_id)), 1)


if __name__ == "__main__":
    unittest.main()
