"""Offline Wave 7 behavioral tests for Discord Tabelog link-preview sync and Google Places fallback."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import datetime as dt
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from db import RestaurantDB
import extractor
from hours_parser import TOKYO_TZ, is_open_at
from url_utils import validate_url


WOOF_TABELOG_URL = "https://tabelog.com/saitama/A1101/A110101/11043364/"
WOOF_THUMB_URL = "https://tblg.k-img.com/restaurant/images/Rvw/11043364/320x320_rect_eone.jpg"
WOOF_THUMB_PROXY_URL = (
    "https://images-ext-1.discordapp.net/external/abc123/"
    "https/tblg.k-img.com/restaurant/images/Rvw/11043364/320x320_rect_eone.jpg"
)
WOOF_GMAPS_URI = "https://maps.google.com/?cid=10440742116232962110&g_mp=Cidnb29nbGUubWFwcy5wbGFjZXMudjEuUGxhY2VzLlNlYXJjaFRleHQQAhgEIAA"
GCS_IMAGE_URL = "https://storage.googleapis.com/ramening-media-prod/seabura-shibuya.jpg"
DISCORD_PROXY_EXT3_URL = "https://images-ext-3.discordapp.net/external/xyz789/https/tblg.k-img.com/photo.png"

WOOF_WEEKDAY_DESCRIPTIONS = [
    "月曜日: 定休日",
    "火曜日: 11時00分～15時00分, 18時00分～21時00分",
    "水曜日: 11時00分～15時00分, 18時00分～21時00分",
    "木曜日: 11時00分～15時00分, 18時00分～21時00分",
    "金曜日: 11時00分～15時00分, 18時00分～21時00分",
    "土曜日: 11時00分～15時00分, 18時00分～21時00分",
    "日曜日: 11時00分～15時00分",
]

WOOF_EMBED_DESCRIPTION = (
    "★★★☆☆3.49 ■台湾のソウルフード 麺線・魯肉飯をメインに台湾の家庭の味、"
    "夜市の味を再現した台湾小吃のお店。 ■予算(夜):～￥999"
)

DIRECT_TABELOG_HTML = """<!doctype html>
<html>
<head>
  <meta property="og:title" content="台湾茶房 e～one (大宮/台湾料理) - 食べログ" />
  <meta property="og:image" content="https://tblg.k-img.com/restaurant/images/eone.jpg" />
  <script type="application/ld+json">
  {"@type": "Restaurant", "name": "台湾茶房 e～one", "geo": {"latitude": 35.90584, "longitude": 139.631254}}
  </script>
</head>
<body>
  <div>夜 ～￥999</div>
  <table><tr><th>営業時間</th><td>11:00 - 15:00</td></tr></table>
</body>
</html>
"""

JPEG_BYTES = b"\xff\xd8\xff\xe0wave7-jpeg-payload"
PNG_BYTES = b"\x89PNG\r\n\x1a\nwave7-png-payload"


def fake_llm_client(payloads: list[dict] | dict) -> MagicMock:
    client = MagicMock()
    items = payloads if isinstance(payloads, list) else [payloads]
    responses = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(item, ensure_ascii=False)))]
        )
        for item in items
    ]
    if len(responses) == 1:
        client.chat.completions.create.return_value = responses[0]
    else:
        client.chat.completions.create.side_effect = responses
    return client


def fake_http_response(
    text: str = "",
    *,
    status_code: int = 200,
    url: str = WOOF_TABELOG_URL,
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
    closed = {"value": False}

    def iter_content(chunk_size: int = 65536):
        yield from chunks

    def close() -> None:
        closed["value"] = True

    return SimpleNamespace(
        headers=headers or {},
        url=url,
        raise_for_status=lambda: None,
        iter_content=iter_content,
        close=close,
        closed=closed,
    )


def make_embed(
    *,
    title: str | None = None,
    url: str | None = None,
    description: str | None = None,
    image_url: str | None = None,
    image_proxy_url: str | None = None,
    thumbnail_url: str | None = None,
    thumbnail_proxy_url: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        title=title,
        url=url,
        description=description,
        fields=[],
        image=SimpleNamespace(url=image_url, proxy_url=image_proxy_url),
        thumbnail=SimpleNamespace(url=thumbnail_url, proxy_url=thumbnail_proxy_url),
    )


class Wave7TabelogPreviewFallbackTests(unittest.IsolatedAsyncioTestCase):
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
                    "DISCORD_TOKEN": "offline-w7-token",
                    "OPENAI_API_KEY": "offline-w7-key",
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
        self.upload_dir = self.case_path / "uploads"
        self.image_dir = self.upload_dir / "restaurants"
        self.db = RestaurantDB(str(self.case_path / "case.sqlite3"))
        self.case_stack = ExitStack()
        self.addCleanup(self.case_stack.close)
        self.case_stack.enter_context(patch.dict(os.environ, {"UPLOAD_DIR": str(self.upload_dir)}))
        self.case_stack.enter_context(patch.object(self.bot, "db", self.db))
        self.case_stack.enter_context(patch.object(self.bot, "AUTO_SAVE_RESTAURANT_LINKS", True))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_NAMES", {"食べログ"}))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_IDS", set()))
        self.bot_user = SimpleNamespace(id=999, bot=True, display_name="食べログBOT")
        self.case_stack.enter_context(patch.object(self.bot.client, "_connection", SimpleNamespace(user=self.bot_user)))

    def make_message(
        self,
        *,
        content: str,
        author_name: str = "woof_owo",
        embeds: list[SimpleNamespace] | None = None,
        fetch_message: AsyncMock | None = None,
        message_id: int = 1583879381963513879,
    ) -> SimpleNamespace:
        channel = SimpleNamespace(id=111, name="食べログ")
        if fetch_message is not None:
            channel.fetch_message = fetch_message
        return SimpleNamespace(
            id=message_id,
            content=content,
            author=SimpleNamespace(id=42, display_name=author_name, bot=False),
            channel=channel,
            guild=SimpleNamespace(id=222),
            embeds=embeds if embeds is not None else [],
            attachments=[],
            mentions=[],
            reference=None,
            reply=AsyncMock(),
        )

    def make_interaction(self, *, user_name: str = "woof_owo") -> SimpleNamespace:
        return SimpleNamespace(
            channel=SimpleNamespace(id=111, name="食べログ"),
            channel_id=111,
            user=SimpleNamespace(id=42, display_name=user_name),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_1_woof_delayed_unfurl_extracts_preview_budget_proxy_image_and_places_enrichment(self) -> None:
        unfurled_embed = make_embed(
            title="台湾茶房 e～one (大宮/台湾料理)",
            url=WOOF_TABELOG_URL,
            description=WOOF_EMBED_DESCRIPTION,
            thumbnail_url=WOOF_THUMB_URL,
            thumbnail_proxy_url=WOOF_THUMB_PROXY_URL,
        )
        poll1_msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[])
        poll2_msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[unfurled_embed])
        fetch_mock = AsyncMock(side_effect=[poll1_msg, poll2_msg])
        initial_msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[], fetch_message=fetch_mock)

        llm = fake_llm_client([
            {
                "post_kind": "unidentifiable",
                "name": None,
                "category": "未分類",
                "area": None,
                "address": None,
                "comments": "",
                "keywords": [],
                "reason": "只有食べログ網址且抓不到標題",
            },
            {
                "post_kind": "single_restaurant",
                "name": "台湾茶房 e～one",
                "category": "未分類",
                "area": None,
                "address": None,
                "comments": "主打麵線與魯肉飯的台灣小吃店",
                "keywords": ["麵線", "魯肉飯"],
                "reason": "從 Discord 預覽標題與簡介整理",
            },
        ])

        places_payload = {
            "places": [
                {
                    "location": {"latitude": 35.9058401, "longitude": 139.63125449999998},
                    "googleMapsUri": WOOF_GMAPS_URI,
                    "regularOpeningHours": {"weekdayDescriptions": WOOF_WEEKDAY_DESCRIPTIONS},
                }
            ]
        }

        def fake_get(url: str, **kwargs):
            if url == WOOF_TABELOG_URL:
                return fake_http_response("Forbidden", status_code=403, url=url)
            if url == WOOF_THUMB_PROXY_URL:
                return fake_binary_response([JPEG_BYTES], headers={"Content-Length": str(len(JPEG_BYTES))}, url=url)
            raise AssertionError(f"Unexpected GET {url}")

        sleep_mock = AsyncMock()
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "test-places-key"}, clear=False), \
             patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
             patch.object(self.bot.asyncio, "sleep", sleep_mock), \
             patch.object(extractor.requests, "get", side_effect=fake_get), \
             patch.object(
                 extractor.requests,
                 "post",
                 return_value=fake_http_response(json_payload=places_payload),
             ) as mock_post:
            await self.bot.on_message(initial_msg)

        self.assertEqual(fetch_mock.await_count, 2)
        self.assertEqual([call.args[0] for call in sleep_mock.await_args_list], [1.5, 2.0])
        self.assertEqual(llm.chat.completions.create.call_count, 2)
        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.kwargs["headers"]["X-Goog-FieldMask"],
            extractor.GOOGLE_PLACES_FULL_FIELD_MASK,
        )
        self.assertEqual(mock_post.call_args.kwargs["json"]["textQuery"], "台湾茶房 e～one 大宮")

        saved = self.db.all()
        self.assertEqual(len(saved), 1)
        shop = saved[0]
        self.assertEqual(shop.name, "台湾茶房 e～one")
        self.assertEqual(shop.area, "大宮")
        self.assertEqual(shop.category, "中華料理")
        self.assertIn("台湾料理", shop.keywords)
        self.assertEqual(shop.tabelog_url, WOOF_TABELOG_URL)
        self.assertEqual(shop.google_maps_url, WOOF_GMAPS_URI)
        self.assertEqual((shop.latitude, shop.longitude), (35.90584, 139.631254))
        self.assertEqual(shop.dinner_budget_text, "～￥999")
        self.assertEqual((shop.dinner_budget_min, shop.dinner_budget_max), (0, 999))
        self.assertIsNotNone(shop.price_updated_at)
        self.assertIsNotNone(shop.image_url)
        assert shop.image_url is not None
        self.assertTrue(shop.image_url.startswith("/uploads/restaurants/"))
        self.assertEqual(validate_url(shop.image_url, image=True), shop.image_url)
        self.assertEqual((self.image_dir / shop.image_url.rsplit("/", 1)[-1]).read_bytes(), JPEG_BYTES)

        self.assertIsNotNone(shop.business_hours_json)
        sunday_noon = dt.datetime(2026, 12, 20, 12, 0, tzinfo=TOKYO_TZ)
        monday_noon = dt.datetime(2026, 12, 21, 12, 0, tzinfo=TOKYO_TZ)
        self.assertTrue(is_open_at(shop.business_hours_json, sunday_noon))
        self.assertFalse(is_open_at(shop.business_hours_json, monday_noon))
        initial_msg.reply.assert_awaited_once()
        self.assertIn("已自動儲存這間餐廳", initial_msg.reply.call_args.args[0])

    async def test_2_manual_right_click_on_already_unfurled_message_with_tabelog_403_uses_zero_polls(self) -> None:
        embed = make_embed(
            title="台湾茶房 e～one (大宮/台湾料理)",
            url=WOOF_TABELOG_URL,
            description=WOOF_EMBED_DESCRIPTION,
            thumbnail_url=WOOF_THUMB_URL,
            thumbnail_proxy_url=WOOF_THUMB_PROXY_URL,
        )
        fetch_mock = AsyncMock(side_effect=AssertionError("must not poll already-unfurled message"))
        msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[embed], fetch_message=fetch_mock)
        interaction = self.make_interaction()

        llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": "台湾茶房 e～one",
            "category": "台湾料理",
            "area": "大宮",
            "address": None,
            "comments": "右鍵手動保存",
            "keywords": ["台湾料理"],
            "reason": "由既有預覽解析",
        })

        def fake_get(url: str, **kwargs):
            if url == WOOF_TABELOG_URL:
                return fake_http_response("Forbidden", status_code=403, url=url)
            if url == WOOF_THUMB_PROXY_URL:
                return fake_binary_response([JPEG_BYTES], url=url)
            raise AssertionError(f"Unexpected GET {url}")

        sleep_mock = AsyncMock()
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": ""}, clear=False), \
             patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot.asyncio, "sleep", sleep_mock), \
             patch.object(extractor.requests, "get", side_effect=fake_get):
            await self.bot.save_restaurant_from_message.callback(interaction, msg)

        fetch_mock.assert_not_awaited()
        sleep_mock.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        self.assertIn("已儲存這間餐廳", interaction.followup.send.call_args.args[0])
        saved = self.db.all()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].name, "台湾茶房 e～one")
        self.assertEqual((saved[0].dinner_budget_min, saved[0].dinner_budget_max), (0, 999))

    async def test_3_direct_tabelog_200_uses_zero_polls(self) -> None:
        fetch_mock = AsyncMock(side_effect=AssertionError("must not poll when direct Tabelog succeeds"))
        msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[], fetch_message=fetch_mock)
        llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": None,
            "category": "未分類",
            "area": None,
            "address": None,
            "comments": "直連成功",
            "keywords": ["台湾料理"],
            "reason": "Tabelog 頁面成功",
        })
        sleep_mock = AsyncMock()
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": ""}, clear=False), \
             patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot.asyncio, "sleep", sleep_mock), \
             patch.object(
                 extractor.requests,
                 "get",
                 return_value=fake_http_response(DIRECT_TABELOG_HTML, status_code=200, url=WOOF_TABELOG_URL),
             ):
            await self.bot.auto_save_restaurant_from_message(msg)

        fetch_mock.assert_not_awaited()
        sleep_mock.assert_not_awaited()
        self.assertEqual(llm.chat.completions.create.call_count, 1)
        saved = self.db.all()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].name, "台湾茶房 e～one")
        self.assertEqual((saved[0].latitude, saved[0].longitude), (35.90584, 139.631254))
        self.assertEqual((saved[0].dinner_budget_min, saved[0].dinner_budget_max), (0, 999))

    async def test_4_tabelog_403_and_never_unfurls_replies_expected_failure_message(self) -> None:
        empty_refetch = self.make_message(content=WOOF_TABELOG_URL, embeds=[])
        fetch_mock = AsyncMock(return_value=empty_refetch)
        msg = self.make_message(content=WOOF_TABELOG_URL, embeds=[], fetch_message=fetch_mock)
        llm = fake_llm_client({
            "post_kind": "unidentifiable",
            "name": None,
            "category": "未分類",
            "area": None,
            "address": None,
            "comments": "",
            "keywords": [],
            "reason": "無店名資訊",
        })
        sleep_mock = AsyncMock()
        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot.asyncio, "sleep", sleep_mock), \
             patch.object(
                 extractor.requests,
                 "get",
                 return_value=fake_http_response("Forbidden", status_code=403, url=WOOF_TABELOG_URL),
             ):
            await self.bot.auto_save_restaurant_from_message(msg)

        self.assertEqual(fetch_mock.await_count, len(self.bot.UNFURL_POLL_DELAYS))
        self.assertEqual([call.args[0] for call in sleep_mock.await_args_list], list(self.bot.UNFURL_POLL_DELAYS))
        self.assertEqual(llm.chat.completions.create.call_count, 1)
        self.assertEqual(self.db.all(), [])
        msg.reply.assert_awaited_once()
        self.assertEqual(
            msg.reply.call_args.args[0],
            "我看到餐廳連結了，但抓不到店名，所以先不自動保存。",
        )

    def test_5_google_places_403_on_opening_hours_mask_retries_basic_mask(self) -> None:
        requested_masks: list[str] = []

        def fake_post(url: str, **kwargs):
            mask = kwargs["headers"]["X-Goog-FieldMask"]
            requested_masks.append(mask)
            if "regularOpeningHours" in mask:
                return fake_http_response("Forbidden", status_code=403, url=url)
            return fake_http_response(
                json_payload={
                    "places": [
                        {
                            "location": {"latitude": 35.9058401, "longitude": 139.6312545},
                            "googleMapsUri": WOOF_GMAPS_URI,
                        }
                    ]
                },
                status_code=200,
                url=url,
            )

        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "restricted-key"}, clear=False), \
             patch.object(extractor.requests, "post", side_effect=fake_post), \
             patch.object(
                 extractor.requests,
                 "get",
                 side_effect=AssertionError("must not call Geocoding API when basic Places mask succeeds"),
             ):
            details = extractor.fetch_google_place_details("台湾茶房 e～one 大宮")

        self.assertEqual(
            requested_masks,
            [
                extractor.GOOGLE_PLACES_FULL_FIELD_MASK,
                "places.location,places.googleMapsUri,places.regularOpeningHours.weekdayDescriptions",
                "places.location,places.googleMapsUri",
            ],
        )
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual((details.latitude, details.longitude), (35.90584, 139.631255))
        self.assertEqual(details.google_maps_url, WOOF_GMAPS_URI)
        self.assertIsNone(details.business_hours_text)

    def test_6_closed_prefix_on_preview_title_strips_name_and_sets_closed_status_on_tabelog_403(self) -> None:
        self.assertEqual(
            extractor.parse_tabelog_title("【閉店】台湾茶房 e～one (大宮/台湾料理)"),
            ("台湾茶房 e～one", "大宮", "台湾料理"),
        )
        self.assertEqual(
            extractor.parse_tabelog_title("【移転】旧店舗名 (新宿/ラーメン) - 食べログ"),
            ("旧店舗名", "新宿", "ラーメン"),
        )
        self.assertEqual(
            extractor.parse_tabelog_title("【掲載保留】保留店舗 (渋谷/カフェ)"),
            ("保留店舗", "渋谷", "カフェ"),
        )

        llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": "【閉店】台湾茶房 e～one",
            "category": "未分類",
            "area": None,
            "address": None,
            "comments": "已經閉店了",
            "keywords": ["台湾料理"],
            "reason": "預覽標題顯示已閉店",
        })
        snippet = extractor.MessageSnippet(
            author="woof_owo",
            content=f"{WOOF_TABELOG_URL}\n【閉店】台湾茶房 e～one (大宮/台湾料理)\n{WOOF_EMBED_DESCRIPTION}",
            attachment_urls=[],
        )
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": ""}, clear=False), \
             patch.object(
                 extractor.requests,
                 "get",
                 return_value=fake_http_response("Forbidden", status_code=403, url=WOOF_TABELOG_URL),
             ):
            result = extractor.extract_restaurant(client=llm, model="test-model", messages=[snippet])

        self.assertEqual(result.name, "台湾茶房 e～one")
        self.assertEqual(result.area, "大宮")
        self.assertEqual(result.category, "台湾料理")
        self.assertEqual(result.tabelog_status, "closed")
        self.assertEqual(result.dinner_budget_text, "～￥999")
        self.assertEqual((result.dinner_budget_min, result.dinner_budget_max), (0, 999))

        for raw_price in ("～￥999", "〜￥999", "～¥999", "～ ¥ 999"):
            with self.subTest(raw_price=raw_price):
                match = extractor.PRICE_RE.search(raw_price)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(extractor.parse_budget_range(extractor.normalize_price_text(match.group(0))), (0, 999))
        self.assertEqual(extractor.parse_budget_range("￥1,000～￥1,999"), (1000, 1999))
        self.assertEqual(extractor.parse_budget_range("￥1,500"), (1500, None))
        no_label_price = extractor._parse_tabelog_price_info_from_text("這家感覺大概 ￥1,500 左右")
        self.assertIsNone(no_label_price.price_updated_at)
        self.assertIsNone(no_label_price.dinner_budget_text)
        self.assertIsNone(no_label_price.lunch_budget_text)

    def test_7_gcs_and_discord_proxy_url_local_caching_and_embed_proxy_priority(self) -> None:
        self.assertTrue(extractor.is_cacheable_external_image_url(GCS_IMAGE_URL))
        self.assertTrue(extractor.is_cacheable_external_image_url(WOOF_THUMB_PROXY_URL))
        self.assertTrue(extractor.is_cacheable_external_image_url(DISCORD_PROXY_EXT3_URL))
        self.assertFalse(extractor.is_cacheable_external_image_url(WOOF_THUMB_URL))
        self.assertFalse(extractor.is_cacheable_external_image_url("http://storage.googleapis.com/bucket/img.jpg"))

        embed = make_embed(
            title="セアブラノ神 渋谷センター街店",
            image_url=WOOF_THUMB_URL,
            image_proxy_url=DISCORD_PROXY_EXT3_URL,
            thumbnail_url=GCS_IMAGE_URL,
            thumbnail_proxy_url=WOOF_THUMB_PROXY_URL,
        )
        _, image_urls = self.bot._serialize_message_embeds(SimpleNamespace(embeds=[embed]))
        self.assertEqual(
            image_urls,
            [DISCORD_PROXY_EXT3_URL, WOOF_THUMB_URL, WOOF_THUMB_PROXY_URL, GCS_IMAGE_URL],
        )

        # Deduplicates identical proxy_url/url and skips empty strings
        dedup_embed = make_embed(
            title="重複圖測試",
            image_url=GCS_IMAGE_URL,
            image_proxy_url=GCS_IMAGE_URL,
            thumbnail_url="   ",
            thumbnail_proxy_url="",
        )
        _, dedup_urls = self.bot._serialize_message_embeds(SimpleNamespace(embeds=[dedup_embed]))
        self.assertEqual(dedup_urls, [GCS_IMAGE_URL])

        def fake_get(url: str, **kwargs):
            if url == GCS_IMAGE_URL:
                return fake_binary_response([JPEG_BYTES], headers={"Content-Length": str(len(JPEG_BYTES))}, url=url)
            if url == DISCORD_PROXY_EXT3_URL:
                return fake_binary_response([PNG_BYTES], headers={"Content-Length": str(len(PNG_BYTES))}, url=url)
            raise AssertionError(f"Unexpected GET {url}")

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            cached_gcs = extractor.download_external_restaurant_image(GCS_IMAGE_URL)
            cached_proxy = extractor.download_external_restaurant_image(DISCORD_PROXY_EXT3_URL)

        self.assertIsNotNone(cached_gcs)
        self.assertIsNotNone(cached_proxy)
        assert cached_gcs is not None and cached_proxy is not None
        self.assertTrue(cached_gcs.startswith("/uploads/restaurants/"))
        self.assertTrue(cached_proxy.startswith("/uploads/restaurants/"))
        self.assertEqual((self.image_dir / cached_gcs.rsplit("/", 1)[-1]).read_bytes(), JPEG_BYTES)
        self.assertEqual((self.image_dir / cached_proxy.rsplit("/", 1)[-1]).read_bytes(), PNG_BYTES)


if __name__ == "__main__":
    unittest.main()
