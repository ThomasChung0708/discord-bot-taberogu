"""Offline Wave 8 behavioral tests for Google Places Place-ID/hours/price enrichment, dual-track patrol, and visit-status inference."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import requests

from db import RestaurantDB
import extractor
from hours_parser import deserialize_business_hours
import patrol_runner


SENNOTORI_PLACE_ID = "ChIJU_vi2Wv1GGARCLKhgOQhHkM"
SENNOTORI_GMAPS_URL = (
    "https://www.google.com/maps/search/?api=1"
    "&query=%E4%B8%AD%E8%8F%AF%E3%81%9D%E3%81%B0+%E5%8D%83%E4%B9%83%E9%B6%8F"
    f"&query_place_id={SENNOTORI_PLACE_ID}"
)
SENNOTORI_CANONICAL_URI = "https://maps.google.com/?cid=5534634866898940424"
GCS_IMAGE_URL = "https://storage.googleapis.com/ramening-media-prod/sennotori-ikejiri.jpg"
JPEG_BYTES = b"\xff\xd8\xff\xe0wave8-jpeg-payload"

WEEKDAY_DESCRIPTIONS = [
    "月曜日: 定休日",
    "火曜日: 11時30分～15時00分, 18時00分～21時00分",
    "水曜日: 11時30分～15時00分, 18時00分～21時00分",
    "木曜日: 11時30分～15時00分, 18時00分～21時00分",
    "金曜日: 11時30分～15時00分, 18時00分～21時00分",
    "土曜日: 11時30分～15時00分, 18時00分～21時00分",
    "日曜日: 11時30分～15時00分",
]


def fake_llm_client(payload: dict) -> MagicMock:
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))
            )
        ]
    )
    return client


def fake_http_response(
    text: str = "",
    *,
    status_code: int = 200,
    url: str = "https://places.googleapis.com/v1/places/test",
    json_payload: object = None,
) -> SimpleNamespace:
    def raise_for_status() -> None:
        if status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}")

    def json_fn() -> object:
        if json_payload is not None:
            return json_payload
        return json.loads(text) if text else {}

    return SimpleNamespace(
        status_code=status_code,
        text=text,
        url=url,
        json=json_fn,
        raise_for_status=raise_for_status,
    )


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
    def __init__(self, status: int = 204) -> None:
        self.status = status

    def __enter__(self) -> _FakeUrllibResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class Wave8ExtractorPlacesAndVisitStatusTests(unittest.TestCase):
    def test_1_extract_google_place_id_and_sennotori_place_id_enrichment(self) -> None:
        self.assertEqual(extractor.extract_google_place_id(SENNOTORI_GMAPS_URL), SENNOTORI_PLACE_ID)
        self.assertEqual(
            extractor.extract_google_place_id(
                f"https://maps.google.co.jp/?place_id={SENNOTORI_PLACE_ID}"
            ),
            SENNOTORI_PLACE_ID,
        )
        for bad_url in (
            None,
            "",
            "https://www.google.com/maps/search/?api=1&query=ramen",
            "https://www.google.com/maps/search/?query_place_id=too_short",
            "https://www.google.com/maps/search/?query_place_id=../etc/passwd",
            f"https://www.google.com/maps/search/?query_place_id={'A' * 201}",
            f"https://evil.example.com/maps/search/?query_place_id={SENNOTORI_PLACE_ID}",
            f"javascript:alert(1)?query_place_id={SENNOTORI_PLACE_ID}",
        ):
            with self.subTest(bad_url=bad_url):
                self.assertIsNone(extractor.extract_google_place_id(bad_url))

        llm = fake_llm_client(
            {
                "post_kind": "single_restaurant",
                "name": "中華そば 千乃鶏",
                "category": "拉麵",
                "area": "池尻大橋",
                "address": None,
                "comments": "特製中華そば湯頭濃郁，雞肉叉燒很嫩",
                "keywords": ["拉麵", "中華そば"],
                "reason": "實吃紀錄",
            }
        )
        snippet = extractor.MessageSnippet(
            author="thomas",
            content=(
                "造訪日期：2026/11/10\n"
                "中華そば 千乃鶏\n"
                "點了特製中華そば ¥1370\n"
                f"{SENNOTORI_GMAPS_URL}"
            ),
            attachment_urls=[],
        )

        place_details_payload = {
            "location": {"latitude": 35.6502412, "longitude": 139.6845123},
            "googleMapsUri": SENNOTORI_CANONICAL_URI,
            "businessStatus": "OPERATIONAL",
            "regularOpeningHours": {"weekdayDescriptions": WEEKDAY_DESCRIPTIONS},
            "priceRange": {
                "startPrice": {"currencyCode": "JPY", "units": "1000"},
                "endPrice": {"currencyCode": "JPY", "units": "2000"},
            },
        }
        get_calls: list[tuple[str, dict]] = []

        def fake_get(url: str, **kwargs):
            get_calls.append((url, kwargs))
            if url == f"https://places.googleapis.com/v1/places/{SENNOTORI_PLACE_ID}":
                return fake_http_response(json_payload=place_details_payload, url=url)
            raise AssertionError(f"Unexpected GET {url}")

        with (
            patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "w8-server-key"}, clear=False),
            patch.object(extractor, "find_tabelog_url_by_search", return_value=None),
            patch.object(extractor.requests, "get", side_effect=fake_get),
            patch.object(
                extractor.requests,
                "post",
                side_effect=AssertionError("must use Place Details GET before searchText"),
            ),
        ):
            result = extractor.extract_restaurant(client=llm, model="test-model", messages=[snippet])

        self.assertEqual(len(get_calls), 1)
        called_url, called_kwargs = get_calls[0]
        self.assertEqual(called_url, f"https://places.googleapis.com/v1/places/{SENNOTORI_PLACE_ID}")
        self.assertEqual(called_kwargs["params"], {"languageCode": "ja", "regionCode": "JP"})
        self.assertEqual(
            called_kwargs["headers"]["X-Goog-FieldMask"],
            "location,googleMapsUri,businessStatus,regularOpeningHours.weekdayDescriptions,priceRange",
        )
        self.assertEqual(result.name, "中華そば 千乃鶏")
        self.assertEqual(result.google_maps_url, SENNOTORI_GMAPS_URL)
        self.assertEqual((result.latitude, result.longitude), (35.650241, 139.684512))
        self.assertEqual(result.dinner_budget_text, "￥1,000～￥2,000")
        self.assertEqual((result.dinner_budget_min, result.dinner_budget_max), (1000, 2000))
        self.assertIsNotNone(result.price_updated_at)
        self.assertIsNotNone(result.business_hours_text)
        assert result.business_hours_text is not None
        self.assertIn("火曜日: 11時30分～15時00分", result.business_hours_text)
        self.assertEqual(result.tabelog_status, "open")
        self.assertEqual(result.visit_status, "visited")

    def test_2_price_range_variants_and_business_status_from_places(self) -> None:
        end_only = extractor._parse_google_place_object(
            {
                "businessStatus": "CLOSED_PERMANENTLY",
                "priceRange": {"endPrice": {"currencyCode": "JPY", "units": "999"}},
            }
        )
        assert end_only is not None
        self.assertEqual(end_only.business_status, "closed")
        self.assertEqual(end_only.price_text, "～￥999")
        self.assertEqual((end_only.price_min, end_only.price_max), (0, 999))

        start_only = extractor._parse_google_place_object(
            {
                "businessStatus": "CLOSED_TEMPORARILY",
                "priceRange": {"startPrice": {"currencyCode": "JPY", "units": "3000"}},
            }
        )
        assert start_only is not None
        self.assertEqual(start_only.business_status, "paused")
        self.assertEqual(start_only.price_text, "￥3,000～")
        self.assertEqual((start_only.price_min, start_only.price_max), (3000, None))

        non_jpy = extractor._parse_google_place_object(
            {
                "location": {"latitude": 35.68, "longitude": 139.76},
                "priceRange": {
                    "startPrice": {"currencyCode": "USD", "units": "10"},
                    "endPrice": {"currencyCode": "USD", "units": "20"},
                },
            }
        )
        assert non_jpy is not None
        self.assertIsNone(non_jpy.price_text)
        self.assertIsNone(non_jpy.price_min)
        self.assertIsNone(non_jpy.price_max)

        # When tabelog_soup is None and inferred_title_status is None, CLOSED_PERMANENTLY sets closed
        llm = fake_llm_client(
            {
                "post_kind": "single_restaurant",
                "name": "閉店測試麵屋",
                "category": "拉麵",
                "area": "新宿",
                "address": None,
                "comments": "想去試試看",
                "keywords": ["拉麵"],
                "reason": "ok",
            }
        )
        snippet = extractor.MessageSnippet(
            author="alice",
            content="閉店測試麵屋 新宿",
            attachment_urls=[],
        )
        with (
            patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "w8-key"}, clear=False),
            patch.object(extractor, "find_tabelog_url_by_search", return_value=None),
            patch.object(
                extractor.requests,
                "post",
                return_value=fake_http_response(
                    json_payload={
                        "places": [
                            {
                                "location": {"latitude": 35.69, "longitude": 139.70},
                                "googleMapsUri": SENNOTORI_CANONICAL_URI,
                                "businessStatus": "CLOSED_PERMANENTLY",
                            }
                        ]
                    }
                ),
            ),
        ):
            res = extractor.extract_restaurant(client=llm, model="test-model", messages=[snippet])
        self.assertEqual(res.tabelog_status, "closed")
        self.assertEqual(res.visit_status, "wishlist")

    def test_3_infer_visit_status_from_text_positive_and_negative_cases(self) -> None:
        visited_samples = [
            "造訪日期：2026/05/01 中華そば 千乃鶏",
            "訪問日 2026-04-12 湯頭超讚",
            "到訪日期: 3/20",
            "用餐日期 2026.06.01",
            "今天二訪還是排很多人",
            "三訪必點鹽味拉麵",
            "下週想再訪一次",
            "已經回訪好多次了",
            "剛吃完超滿足",
            "這間吃過了，推！",
            "實吃心得：麵條很Q",
            "昨晚去吃了新宿分店",
            "點了特製中華そば ¥1370，叉燒超嫩",
            "點了招牌濃厚沾麵 ￥1,250",
        ]
        for sample in visited_samples:
            with self.subTest(visited=sample):
                self.assertEqual(extractor.infer_visit_status_from_text(sample), "visited")

        wishlist_samples = [
            None,
            "",
            "   ",
            "看起來超好吃，先收藏",
            "還沒吃，看別人二訪推薦先存起來",
            "尚未造訪，聽說點了特製拉麵 ¥1370 很值得",
            "想去但還沒去過，記錄一下",
            "預算大約 ¥1,000～¥1,999",
        ]
        for sample in wishlist_samples:
            with self.subTest(wishlist=sample):
                self.assertEqual(extractor.infer_visit_status_from_text(sample), "wishlist")

    def test_4_progressive_field_mask_fallback_search_text_and_place_id(self) -> None:
        search_masks: list[str] = []

        def fake_post(url: str, **kwargs):
            mask = kwargs["headers"]["X-Goog-FieldMask"]
            search_masks.append(mask)
            if "priceRange" in mask:
                return fake_http_response("Bad Request", status_code=400, url=url)
            if "regularOpeningHours" in mask:
                return fake_http_response("Forbidden", status_code=403, url=url)
            return fake_http_response(
                json_payload={
                    "places": [
                        {
                            "location": {"latitude": 35.650241, "longitude": 139.684512},
                            "googleMapsUri": SENNOTORI_CANONICAL_URI,
                        }
                    ]
                },
                status_code=200,
                url=url,
            )

        with (
            patch.object(extractor.requests, "post", side_effect=fake_post),
            patch.object(
                extractor.requests,
                "get",
                side_effect=AssertionError("must not call geocode when basic Places mask succeeds"),
            ),
        ):
            details = extractor.fetch_google_place_details("中華そば 千乃鶏 池尻大橋", api_key="w8-key")

        self.assertEqual(
            search_masks,
            [
                "places.location,places.googleMapsUri,places.businessStatus,places.regularOpeningHours.weekdayDescriptions,places.priceRange",
                "places.location,places.googleMapsUri,places.regularOpeningHours.weekdayDescriptions",
                "places.location,places.googleMapsUri",
            ],
        )
        assert details is not None
        self.assertEqual((details.latitude, details.longitude), (35.650241, 139.684512))
        self.assertEqual(details.google_maps_url, SENNOTORI_CANONICAL_URI)

        id_masks: list[str] = []

        def fake_get(url: str, **kwargs):
            mask = kwargs["headers"]["X-Goog-FieldMask"]
            id_masks.append(mask)
            if "priceRange" in mask:
                return fake_http_response("Forbidden", status_code=403, url=url)
            if "regularOpeningHours" in mask:
                return fake_http_response("Bad Request", status_code=400, url=url)
            return fake_http_response(
                json_payload={
                    "location": {"latitude": 35.650241, "longitude": 139.684512},
                    "googleMapsUri": SENNOTORI_CANONICAL_URI,
                },
                status_code=200,
                url=url,
            )

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            by_id = extractor.fetch_google_place_details_by_id(SENNOTORI_PLACE_ID, api_key="w8-key")

        self.assertEqual(
            id_masks,
            [
                "location,googleMapsUri,businessStatus,regularOpeningHours.weekdayDescriptions,priceRange",
                "location,googleMapsUri,regularOpeningHours.weekdayDescriptions",
                "location,googleMapsUri",
            ],
        )
        assert by_id is not None
        self.assertEqual((by_id.latitude, by_id.longitude), (35.650241, 139.684512))
        self.assertEqual(by_id.google_maps_url, SENNOTORI_CANONICAL_URI)


class Wave8DualTrackPatrolAndBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "w8_patrol.sqlite3"
        self.upload_dir = self.root / "uploads"
        self.image_dir = self.upload_dir / "restaurants"
        self.db = RestaurantDB(str(self.db_path))

    def _add_shop(self, name: str, **overrides):
        idx = len(self.db.all()) + 1
        values = dict(
            name=name,
            category="拉麵",
            area="新宿",
            tabelog_url=f"https://tabelog.com/tokyo/A1304/A130401/{18000000 + idx}/",
            google_maps_url=f"https://maps.google.com/?q={name}",
            comments="原始評論不能遺失",
            keywords=["濃厚"],
            source_channel_id=123456,
            source_message_id=900000 + idx,
            created_by="tester",
            recommended_by="推薦人",
            visit_status="wishlist",
        )
        values.update(overrides)
        rid = self.db.add_restaurant(**values)
        return self.db.get(rid)

    def test_5_patrol_preserves_existing_budgets_on_normal_updates(self) -> None:
        shop = self._add_shop(
            "預算保留店",
            lunch_budget_text="￥1,000～￥1,999",
            lunch_budget_min=1000,
            lunch_budget_max=1999,
            dinner_budget_text="￥3,000～￥3,999",
            dinner_budget_min=3000,
            dinner_budget_max=3999,
            price_updated_at="2026-10-01T00:00:00+00:00",
            latitude=35.6895,
            longitude=139.6917,
            business_hours_text="月・火・水・木・金 11:00-21:00",
        )
        orig_update = self.db.update_restaurant
        recorded_kwargs: list[dict] = []

        def spy_update(**kwargs):
            recorded_kwargs.append(kwargs)
            return orig_update(**kwargs)

        with (
            patch.object(self.db, "update_restaurant", side_effect=spy_update),
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=extractor.TabelogStatusResult(status="open"),
            ),
        ):
            patrol_runner.run_tabelog_patrol(
                self.db,
                limit=5,
                delay_seconds=0.0,
                no_notify=True,
                env={},
            )

        self.assertEqual(len(recorded_kwargs), 1)
        self.assertEqual(recorded_kwargs[0]["lunch_budget_text"], "￥1,000～￥1,999")
        self.assertEqual(recorded_kwargs[0]["lunch_budget_min"], 1000)
        self.assertEqual(recorded_kwargs[0]["lunch_budget_max"], 1999)
        self.assertEqual(recorded_kwargs[0]["dinner_budget_text"], "￥3,000～￥3,999")
        self.assertEqual(recorded_kwargs[0]["dinner_budget_min"], 3000)
        self.assertEqual(recorded_kwargs[0]["dinner_budget_max"], 3999)
        self.assertEqual(recorded_kwargs[0]["price_updated_at"], "2026-10-01T00:00:00+00:00")

        after = self.db.get(shop.id)
        assert after is not None
        self.assertEqual(after.lunch_budget_text, "￥1,000～￥1,999")
        self.assertEqual((after.lunch_budget_min, after.lunch_budget_max), (1000, 1999))
        self.assertEqual(after.dinner_budget_text, "￥3,000～￥3,999")
        self.assertEqual((after.dinner_budget_min, after.dinner_budget_max), (3000, 3999))
        self.assertEqual(after.price_updated_at, "2026-10-01T00:00:00+00:00")

    def test_6_dual_track_patrol_403_closed_alert_and_relocated_protection(self) -> None:
        closed_shop = self._add_shop(
            "歇業測試麵屋",
            area="池尻大橋",
            google_maps_url=SENNOTORI_GMAPS_URL,
            tabelog_status="open",
        )
        relocated_shop = self._add_shop(
            "搬家保護燒肉",
            area="渋谷",
            google_maps_url="https://maps.google.com/?q=Relocated+Yakiniku",
            tabelog_status="relocated",
        )
        paused_shop = self._add_shop(
            "暫停營業咖啡",
            area="銀座",
            google_maps_url="https://maps.google.com/?q=Paused+Cafe",
            tabelog_status="open",
        )

        def fake_by_id(place_id, *, api_key=None, timeout=8):
            if place_id == SENNOTORI_PLACE_ID:
                return extractor.GooglePlaceDetails(
                    latitude=35.650241,
                    longitude=139.684512,
                    google_maps_url=SENNOTORI_CANONICAL_URI,
                    business_status="closed",
                )
            return None

        def fake_by_query(query, *, api_key=None, timeout=8):
            if "Relocated" in query:
                return extractor.GooglePlaceDetails(
                    latitude=35.658,
                    longitude=139.701,
                    business_status="open",
                )
            if "Paused" in query:
                return extractor.GooglePlaceDetails(
                    latitude=35.671,
                    longitude=139.765,
                    business_status="paused",
                )
            return None

        captured_payloads: list[dict] = []

        def fake_urlopen(req, timeout=10):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeUrllibResponse(204)

        env = {
            "GOOGLE_MAPS_SERVER_API_KEY": "w8-patrol-key",
            "PATROL_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/111222333/token-abc",
            "PUBLIC_MAP_URL": "https://example.org/map",
        }
        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=extractor.TabelogStatusResult(status="unknown", badge_text="HTTP 403"),
            ),
            patch.object(patrol_runner, "fetch_google_place_details_by_id", side_effect=fake_by_id),
            patch.object(patrol_runner, "fetch_google_place_details", side_effect=fake_by_query),
            patch.object(patrol_runner.urllib_request, "urlopen", side_effect=fake_urlopen),
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=10,
                delay_seconds=0.0,
                env=env,
            )

        self.assertEqual(summary["checked"], 3)
        self.assertEqual(summary["changed"], 2)
        self.assertEqual(summary["unknown"], 0)
        self.assertTrue(summary["notified"])
        self.assertEqual(len(summary["closed"]), 1)
        self.assertEqual(summary["closed"][0]["badge_text"], "Google Maps: 永久歇業")
        self.assertEqual(len(summary["paused"]), 1)
        self.assertEqual(summary["paused"][0]["badge_text"], "Google Maps: 暫停營業")
        self.assertEqual(len(summary["newly_flagged"]), 2)
        self.assertEqual(len(captured_payloads), 1)

        alert_content = captured_payloads[0]["content"]
        self.assertIn("【閉店】歇業測試麵屋（池尻大橋）", alert_content)
        self.assertIn("Google Maps: 永久歇業", alert_content)
        self.assertIn("【掲載保留】暫停營業咖啡（銀座）", alert_content)
        self.assertIn("Google Maps: 暫停營業", alert_content)
        self.assertNotIn("搬家保護燒肉", alert_content)

        self.assertEqual(self.db.get(closed_shop.id).tabelog_status, "closed")
        self.assertEqual(self.db.get(paused_shop.id).tabelog_status, "paused")
        # Must NEVER overwrite relocated with open
        self.assertEqual(self.db.get(relocated_shop.id).tabelog_status, "relocated")

    def test_7_backfill_enriches_ig_only_and_tabelog_shops_and_respects_dry_run_and_limits(self) -> None:
        ig_shop = self._add_shop(
            "中華そば 千乃鶏",
            area="池尻大橋",
            tabelog_url=None,
            google_maps_url=SENNOTORI_GMAPS_URL,
            image_url=GCS_IMAGE_URL,
        )
        tabelog_shop = self._add_shop(
            "食べログ補齊店",
            area="新宿",
            google_maps_url=None,
            image_url=None,
        )
        complete_shop = self._add_shop(
            "已完整店家",
            area="銀座",
            latitude=35.671,
            longitude=139.765,
            dinner_budget_text="￥2,000～￥2,999",
            dinner_budget_min=2000,
            dinner_budget_max=2999,
            business_hours_text="月・火・水・木・金 11:00-22:00",
            image_url="/uploads/restaurants/existing.jpg",
        )

        sennotori_details = extractor.GooglePlaceDetails(
            latitude=35.650241,
            longitude=139.684512,
            google_maps_url=SENNOTORI_CANONICAL_URI,
            business_hours_text="\n".join(WEEKDAY_DESCRIPTIONS),
            business_status="open",
            price_text="￥1,000～￥2,000",
            price_min=1000,
            price_max=2000,
        )
        tabelog_details = extractor.GooglePlaceDetails(
            latitude=35.691234,
            longitude=139.701234,
            google_maps_url="https://maps.google.com/?cid=999888777",
            business_hours_text="\n".join(WEEKDAY_DESCRIPTIONS),
            business_status="open",
            price_text="～￥1,500",
            price_min=0,
            price_max=1500,
        )

        env = {
            "GOOGLE_MAPS_SERVER_API_KEY": "w8-backfill-key",
            "UPLOAD_DIR": str(self.upload_dir),
        }

        # Dry-run must NOT write DB or download/write external image files
        with (
            patch.dict(os.environ, {"UPLOAD_DIR": str(self.upload_dir)}, clear=False),
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=extractor.TabelogStatusResult(status="open"),
            ),
            patch.object(
                patrol_runner,
                "fetch_google_place_details_by_id",
                return_value=sennotori_details,
            ),
            patch.object(
                patrol_runner,
                "fetch_google_place_details",
                return_value=tabelog_details,
            ),
            patch.object(
                patrol_runner,
                "download_external_restaurant_image",
                side_effect=AssertionError("must not download images during dry_run"),
            ),
        ):
            dry_summary = patrol_runner.run_tabelog_patrol(
                self.db,
                backfill=True,
                dry_run=True,
                delay_seconds=0.0,
                no_notify=True,
                env=env,
            )

        self.assertTrue(dry_summary["dry_run"])
        self.assertEqual(dry_summary["checked"], 2)
        self.assertEqual(len(dry_summary["hours_updated"]), 2)
        self.assertEqual(len(dry_summary["prices_updated"]), 2)
        self.assertEqual(len(dry_summary["coords_updated"]), 2)
        self.assertEqual(len(dry_summary["images_cached"]), 1)
        self.assertFalse(self.image_dir.exists())
        self.assertIsNone(self.db.get(ig_shop.id).business_hours_json)
        self.assertIsNone(self.db.get(ig_shop.id).dinner_budget_text)
        self.assertEqual(self.db.get(ig_shop.id).image_url, GCS_IMAGE_URL)

        # Real backfill persists hours, JPY priceRange, coords, google_maps_url, and local cached image
        def fake_image_get(url: str, **kwargs):
            if url == GCS_IMAGE_URL:
                return fake_binary_response(
                    [JPEG_BYTES],
                    headers={"Content-Length": str(len(JPEG_BYTES))},
                    url=url,
                )
            raise AssertionError(f"Unexpected GET {url}")

        with (
            patch.dict(os.environ, {"UPLOAD_DIR": str(self.upload_dir)}, clear=False),
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=extractor.TabelogStatusResult(status="open"),
            ),
            patch.object(
                patrol_runner,
                "fetch_google_place_details_by_id",
                return_value=sennotori_details,
            ),
            patch.object(
                patrol_runner,
                "fetch_google_place_details",
                return_value=tabelog_details,
            ),
            patch.object(extractor.requests, "get", side_effect=fake_image_get),
        ):
            real_summary = patrol_runner.run_tabelog_patrol(
                self.db,
                backfill=True,
                delay_seconds=0.0,
                no_notify=True,
                env=env,
            )

        self.assertEqual(real_summary["checked"], 2)
        self.assertEqual(len(real_summary["hours_updated"]), 2)
        self.assertEqual(len(real_summary["prices_updated"]), 2)
        self.assertEqual(len(real_summary["coords_updated"]), 2)
        self.assertEqual(len(real_summary["images_cached"]), 1)

        after_ig = self.db.get(ig_shop.id)
        assert after_ig is not None
        self.assertEqual((after_ig.latitude, after_ig.longitude), (35.650241, 139.684512))
        self.assertEqual(after_ig.dinner_budget_text, "￥1,000～￥2,000")
        self.assertEqual((after_ig.dinner_budget_min, after_ig.dinner_budget_max), (1000, 2000))
        self.assertIsNotNone(after_ig.price_updated_at)
        self.assertTrue(deserialize_business_hours(after_ig.business_hours_json)["has_hours"])
        assert after_ig.image_url is not None
        self.assertTrue(after_ig.image_url.startswith("/uploads/restaurants/"))
        self.assertEqual(
            (self.image_dir / after_ig.image_url.rsplit("/", 1)[-1]).read_bytes(),
            JPEG_BYTES,
        )

        after_tabelog = self.db.get(tabelog_shop.id)
        assert after_tabelog is not None
        self.assertEqual(after_tabelog.google_maps_url, "https://maps.google.com/?cid=999888777")
        self.assertEqual(after_tabelog.dinner_budget_text, "～￥1,500")
        self.assertEqual((after_tabelog.dinner_budget_min, after_tabelog.dinner_budget_max), (0, 1500))
        self.assertTrue(deserialize_business_hours(after_tabelog.business_hours_json)["has_hours"])

        # Complete shop was never selected
        self.assertEqual(self.db.get(complete_shop.id).dinner_budget_text, "￥2,000～￥2,999")

        # Verify CLI --backfill default limit=100 and max limit=500
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        clean_env = {
            "DB_PATH": str(self.db_path),
            "PATROL_DELAY_SECONDS": "0",
        }
        recorded_limits: list[tuple[int | None, bool]] = []

        def fake_run(db, *, limit=None, delay_seconds=0.0, dry_run=False, no_notify=False, backfill=False, **kwargs):
            recorded_limits.append((limit, backfill))
            return {
                "checked": 0,
                "changed": 0,
                "unknown": 0,
                "dry_run": dry_run,
                "closed": [],
                "relocated": [],
                "paused": [],
                "newly_flagged": [],
                "coords_updated": [],
                "hours_updated": [],
                "prices_updated": [],
                "images_cached": [],
                "alert_message": None,
                "notified": False,
                "notify_transport": None,
                "notify_error": None,
            }

        with (
            patch.dict(os.environ, clean_env, clear=True),
            patch.object(patrol_runner, "load_dotenv", MagicMock()),
            patch.object(patrol_runner, "run_tabelog_patrol", side_effect=fake_run),
            redirect_stdout(stdout_buf),
            redirect_stderr(stderr_buf),
        ):
            self.assertEqual(patrol_runner.main(["--backfill", "--json"]), 0)
            self.assertEqual(patrol_runner.main(["--backfill", "--limit", "500", "--json"]), 0)

        self.assertEqual(recorded_limits, [(100, True), (500, True)])
        self.assertEqual(patrol_runner.clamp_patrol_limit(999, max_limit=patrol_runner.MAX_BACKFILL_LIMIT), 500)


if __name__ == "__main__":
    unittest.main()
