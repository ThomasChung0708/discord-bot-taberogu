"""Offline Wave 6 behavioral tests for Instagram smart filtering and external food-bot embed ingestion."""

from __future__ import annotations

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

import requests

from db import RestaurantDB
import extractor
from url_utils import validate_url


IG_RAMEN_URL = "https://www.instagram.com/p/DhAcncwjz4M/"
IG_LOGIN_WALL_URL = "https://www.instagram.com/p/Dgzj8LKEttJ/"
TABELOG_ASAKUSA_URL = "https://tabelog.com/tokyo/A1311/A131102/13230001/"
GMAPS_NAICHEN_URL = (
    "https://www.google.com/maps/search/?api=1"
    "&query=%E4%B8%AD%E8%8F%AF%E3%82%BD%E3%83%90%E3%83%93%E3%83%AA%E3%82%B1%E3%83%B3+%E6%B5%85%E8%8D%89%E5%BA%97"
    "&query_place_id=ChIJExamplePlaceId123"
)
VERCEL_BLOB_IMAGE_URL = "https://abc123.public.blob.vercel-storage.com/biriken-asakusa-photo"
CDN_IG_IMAGE_URL = "https://scontent-nrt1-1.cdninstagram.com/v/t51.2885-15/biriken_n.jpg?stp=dst-jpg"

JPEG_BYTES = b"\xff\xd8\xff\xe0valid-jpeg-payload"
PNG_BYTES = b"\x89PNG\r\n\x1a\nvalid-png-payload"
WEBP_BYTES = b"RIFF1234WEBPvalid-webp-payload"

TABELOG_ASAKUSA_HTML = """<!doctype html>
<html>
<head>
  <meta property="og:title" content="中華ソバビリケン 浅草店 (浅草/ラーメン) - 食べログ" />
  <meta property="og:image" content="https://tblg.k-img.com/restaurant/images/biriken.jpg" />
  <script type="application/ld+json">
  {"@type": "Restaurant", "name": "中華ソバビリケン 浅草店", "geo": {"latitude": 35.710921, "longitude": 139.794512}}
  </script>
</head>
<body>
  <div>昼 ￥1,000～￥1,999</div>
  <div>夜 ￥1,000～￥1,999</div>
  <table><tr><th>営業時間</th><td>11:00 - 21:00</td></tr></table>
</body>
</html>
"""

IG_LOGIN_WALL_HTML = """<!doctype html>
<html>
<head>
  <title>登入 • Instagram</title>
  <meta property="og:title" content="登入 • Instagram" />
  <meta property="og:description" content="歡迎回到 Instagram。登入以查看親朋好友的近況。" />
  <meta property="og:image" content="https://scontent-nrt1-1.cdninstagram.com/static/ig-logo.png" />
</head>
<body>Login required</body>
</html>
"""

IG_PUBLIC_RAMEN_HTML = f"""<!doctype html>
<html>
<head>
  <meta property="og:title" content="tokyo_ramen_log 在 Instagram: &quot;淺草必吃手揉麵「中華ソバビリケン」&quot;" />
  <meta property="og:description" content="1,280 likes, 42 comments - tokyo_ramen_log on March 10, 2025 : &quot;中華ソバビリケン 浅草店&#10;東京都台東区雷門2-4-1&#10;鴨湯 &amp; 手揉麵超強 #中華ソバビリケン浅草店&quot;." />
  <meta property="og:image" content="{CDN_IG_IMAGE_URL}" />
</head>
<body></body>
</html>
"""


def fake_llm_client(payload: dict) -> MagicMock:
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )
    return client


def fake_html_response(html_text: str, *, url: str, status_code: int = 200) -> SimpleNamespace:
    return SimpleNamespace(
        text=html_text,
        url=url,
        status_code=status_code,
        raise_for_status=lambda: None,
    )


def fake_binary_response(
    chunks: list[bytes],
    *,
    headers: dict[str, str] | None = None,
    url: str | None = None,
    status_error: Exception | None = None,
) -> SimpleNamespace:
    closed = {"value": False}

    def raise_for_status() -> None:
        if status_error is not None:
            raise status_error

    def iter_content(chunk_size: int = 65536):
        yield from chunks

    def close() -> None:
        closed["value"] = True

    return SimpleNamespace(
        headers=headers or {},
        url=url,
        raise_for_status=raise_for_status,
        iter_content=iter_content,
        close=close,
        closed=closed,
    )


def make_embed(
    *,
    title: str | None = None,
    url: str | None = None,
    description: str | None = None,
    fields: list[tuple[str, str]] | None = None,
    image_url: str | None = None,
    image_proxy_url: str | None = None,
    thumbnail_url: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        title=title,
        url=url,
        description=description,
        fields=[SimpleNamespace(name=k, value=v) for k, v in (fields or [])],
        image=SimpleNamespace(url=image_url, proxy_url=image_proxy_url),
        thumbnail=SimpleNamespace(url=thumbnail_url),
    )


class InstagramUrlAndMetaParsingTests(unittest.TestCase):
    def test_find_instagram_url_matches_posts_only_and_excludes_non_post_paths(self) -> None:
        valid_cases = [
            f"看這家 {IG_RAMEN_URL}",
            "https://instagram.com/reel/ABC_123-xyz/?igsh=abc123",
            "https://m.instagram.com/reels/XYZ987/",
            "https://www.instagram.com/tv/TV12345/",
            "https://www.instagram.com/tokyo.foodie/p/DhAcncwjz4M/?utm_source=ig_web",
            f"<{IG_RAMEN_URL}>",
        ]
        for text in valid_cases:
            with self.subTest(valid=text):
                found = extractor.find_instagram_url(text)
                self.assertIsNotNone(found)
                assert found is not None
                self.assertFalse(found.endswith(">"))

        excluded_cases = [
            "https://www.instagram.com/tokyo_foodie/",
            "https://www.instagram.com/explore/tags/ramen/",
            "https://www.instagram.com/stories/tokyo_foodie/345678901234567/",
            "https://www.instagram.com/stories/p/345678901234567/",
            "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/accounts/login/?next=/p/DhAcncwjz4M/",
        ]
        for text in excluded_cases:
            with self.subTest(excluded=text):
                self.assertIsNone(extractor.find_instagram_url(text))

    def test_fetch_instagram_post_info_strips_wrappers_unescapes_and_detects_login_wall(self) -> None:
        captured_headers: list[dict[str, str]] = []

        def fake_get(url: str, **kwargs):
            captured_headers.append(dict(kwargs.get("headers") or {}))
            if url == IG_RAMEN_URL:
                return fake_html_response(IG_PUBLIC_RAMEN_HTML, url=url)
            if url == IG_LOGIN_WALL_URL:
                return fake_html_response(IG_LOGIN_WALL_HTML, url=url)
            if url.endswith("/ZhWrapper1/"):
                return fake_html_response(
                    '<html><head><meta name="description" content="520 個讚、12 則留言 - tokyo_food 於 2025年3月10日 : &quot;淺草必吃拉麵&quot;." /></head></html>',
                    url=url,
                )
            return fake_html_response(
                '<html><head><meta property="og:title" content="food_tw 在 Instagram: &quot;超濃郁沾麵&quot;" /></head></html>',
                url=url,
            )

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            info = extractor.fetch_instagram_post_info(IG_RAMEN_URL)
            walled = extractor.fetch_instagram_post_info(IG_LOGIN_WALL_URL)
            zh_desc = extractor.fetch_instagram_post_info("https://www.instagram.com/p/ZhWrapper1/")
            title_only = extractor.fetch_instagram_post_info("https://www.instagram.com/reel/TitleOnly1/")

        self.assertIsNotNone(info)
        assert info is not None
        self.assertFalse(info.login_walled)
        self.assertEqual(info.author_hint, "tokyo_ramen_log")
        self.assertIn("中華ソバビリケン 浅草店", info.caption or "")
        self.assertIn("鴨湯 & 手揉麵超強", info.caption or "")
        self.assertNotIn("likes", info.caption or "")
        self.assertEqual(info.image_url, CDN_IG_IMAGE_URL)
        self.assertIn("Discordbot/2.0", captured_headers[0].get("User-Agent", ""))

        self.assertIsNotNone(walled)
        assert walled is not None
        self.assertTrue(walled.login_walled)
        self.assertIsNone(walled.caption)
        self.assertIsNone(walled.image_url)

        self.assertIsNotNone(zh_desc)
        assert zh_desc is not None
        self.assertFalse(zh_desc.login_walled)
        self.assertEqual(zh_desc.author_hint, "tokyo_food")
        self.assertEqual(zh_desc.caption, "淺草必吃拉麵")

        self.assertIsNotNone(title_only)
        assert title_only is not None
        self.assertFalse(title_only.login_walled)
        self.assertEqual(title_only.author_hint, "food_tw")
        self.assertEqual(title_only.caption, "超濃郁沾麵")


class ExternalImageCacheSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.upload_dir = Path(self.temp.name) / "uploads"
        self.image_dir = self.upload_dir / "restaurants"
        env = patch.dict(os.environ, {"UPLOAD_DIR": str(self.upload_dir)})
        env.start()
        self.addCleanup(env.stop)

    def test_allowlist_rules_and_boundary_validation(self) -> None:
        allowed = [
            "https://cdn.discordapp.com/attachments/1/2/photo.jpg",
            "http://media.discordapp.net/attachments/1/2/photo.png",
            "https://images-ext-1.discordapp.net/external/abc/https/scontent.cdninstagram.com/photo",
            "https://images-ext-2.discordapp.net/external/abc/photo.webp",
            CDN_IG_IMAGE_URL,
            "https://scontent.xx.fbcdn.net/v/t51.2885-15/ramen.jpg",
            VERCEL_BLOB_IMAGE_URL,
        ]
        for url in allowed:
            with self.subTest(allowed=url):
                self.assertTrue(extractor.is_cacheable_external_image_url(url))

        rejected = [
            "https://example.com/photo.jpg",
            "https://tblg.k-img.com/restaurant/images/biriken.jpg",
            "https://evil-cdninstagram.com/photo.jpg",
            "https://cdninstagram.com.evil.example/photo.jpg",
            "http://scontent-nrt1-1.cdninstagram.com/photo.jpg",
            "http://abc123.public.blob.vercel-storage.com/photo",
            "https://user:pass@scontent-nrt1-1.cdninstagram.com/photo.jpg",
            "https://cdn.discordapp.com/attachments/1/2/menu.pdf",
            "https://abc123.public.blob.vercel-storage.com/brochure.pdf",
        ]
        for url in rejected:
            with self.subTest(rejected=url):
                self.assertFalse(extractor.is_cacheable_external_image_url(url))

    def test_security_blocks_off_allowlist_ssrf_oversized_and_non_image_magic(self) -> None:
        with patch.object(extractor.requests, "get", side_effect=AssertionError("must not fetch off-allowlist")):
            self.assertIsNone(extractor.download_external_restaurant_image("https://example.com/pic.jpg"))
            self.assertIsNone(extractor.download_external_restaurant_image("https://tblg.k-img.com/pic.jpg"))

        oversized_stream = PNG_BYTES + (b"x" * extractor.MAX_IMAGE_BYTES)
        bad_responses = [
            (
                "ssrf_redirect_off_allowlist",
                fake_binary_response([JPEG_BYTES], url="https://169.254.169.254/latest/meta-data"),
            ),
            (
                "oversized_content_length",
                fake_binary_response(
                    [JPEG_BYTES],
                    headers={"Content-Length": str(extractor.MAX_IMAGE_BYTES + 1)},
                    url=VERCEL_BLOB_IMAGE_URL,
                ),
            ),
            (
                "oversized_stream_body",
                fake_binary_response(
                    [oversized_stream[: 3 * 1024 * 1024], oversized_stream[3 * 1024 * 1024 :]],
                    headers={"Content-Length": "128"},
                    url=VERCEL_BLOB_IMAGE_URL,
                ),
            ),
            (
                "non_image_html_error_page",
                fake_binary_response([b"<!doctype html><html>Error 403</html>"], url=CDN_IG_IMAGE_URL),
            ),
        ]
        for label, response in bad_responses:
            with self.subTest(case=label), patch.object(extractor.requests, "get", return_value=response):
                result = extractor.download_external_restaurant_image(VERCEL_BLOB_IMAGE_URL)
                self.assertIsNone(result)
                self.assertTrue(response.closed["value"])

        saved_files = list(self.image_dir.iterdir()) if self.image_dir.exists() else []
        self.assertEqual(saved_files, [])


class Wave6EndToEndDiscordTests(unittest.IsolatedAsyncioTestCase):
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
                    "DISCORD_TOKEN": "offline-token",
                    "OPENAI_API_KEY": "offline-key",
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
        content: str = "",
        author_id: int = 10,
        author_name: str = "Alice",
        is_bot: bool = False,
        embeds: list[SimpleNamespace] | None = None,
        attachments: list[SimpleNamespace] | None = None,
        reference: SimpleNamespace | None = None,
        channel_name: str = "食べログ",
        message_id: int = 5001,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            id=message_id,
            content=content,
            author=SimpleNamespace(id=author_id, display_name=author_name, bot=is_bot),
            channel=SimpleNamespace(id=111, name=channel_name),
            guild=SimpleNamespace(id=222),
            embeds=embeds or [],
            attachments=attachments or [],
            mentions=[],
            reference=reference,
            reply=AsyncMock(),
        )

    def make_interaction(self, *, user_name: str = "Reviewer") -> SimpleNamespace:
        return SimpleNamespace(
            channel=SimpleNamespace(id=111, name="食べログ"),
            channel_id=111,
            user=SimpleNamespace(id=77, display_name=user_name),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_naichenbot_instagram_and_embed_saves_restaurant_caches_image_and_enriches(self) -> None:
        embed = make_embed(
            title="中華ソバビリケン 浅草店",
            url=GMAPS_NAICHEN_URL,
            description="淺草超人氣手揉鴨湯拉麵",
            fields=[
                ("分類", "拉麵"),
                ("地區", "浅草"),
                ("地址", "東京都台東区雷門2-4-1"),
            ],
            image_url=VERCEL_BLOB_IMAGE_URL,
        )
        msg = self.make_message(
            content=IG_RAMEN_URL,
            author_id=4242,
            author_name="NaichenBot",
            is_bot=True,
            embeds=[embed],
        )
        llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": "中華ソバビリケン 浅草店",
            "category": "拉麵",
            "area": "浅草",
            "address": "東京都台東区雷門2-4-1",
            "comments": "鴨湯手揉麵評價很高",
            "keywords": ["鴨湯", "手揉麵"],
            "reason": "單一拉麵店貼文",
        })

        def fake_get(url: str, **kwargs):
            if url == IG_RAMEN_URL:
                return fake_html_response(IG_PUBLIC_RAMEN_HTML, url=url)
            if url == VERCEL_BLOB_IMAGE_URL:
                return fake_binary_response([JPEG_BYTES], headers={"Content-Length": str(len(JPEG_BYTES))}, url=url)
            if url == TABELOG_ASAKUSA_URL:
                return fake_html_response(TABELOG_ASAKUSA_HTML, url=url)
            raise AssertionError(f"Unexpected GET {url}")

        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()) as remember_mock, \
             patch.object(extractor, "find_tabelog_url_by_search", return_value=TABELOG_ASAKUSA_URL), \
             patch.object(extractor.requests, "get", side_effect=fake_get):
            await self.bot.on_message(msg)

        remember_mock.assert_not_awaited()
        msg.reply.assert_awaited_once()
        saved = self.db.all()
        self.assertEqual(len(saved), 1)
        shop = saved[0]
        self.assertEqual(shop.name, "中華ソバビリケン 浅草店")
        self.assertEqual(shop.area, "浅草")
        self.assertEqual(shop.tabelog_url, TABELOG_ASAKUSA_URL)
        self.assertEqual(shop.google_maps_url, GMAPS_NAICHEN_URL)
        self.assertEqual((shop.latitude, shop.longitude), (35.710921, 139.794512))
        self.assertEqual(shop.lunch_budget_text, "￥1,000～￥1,999")
        self.assertIn("11:00 - 21:00", shop.business_hours_text or "")
        self.assertIsNotNone(shop.image_url)
        assert shop.image_url is not None
        self.assertTrue(shop.image_url.startswith("/uploads/restaurants/"))
        self.assertEqual(validate_url(shop.image_url, image=True), shop.image_url)
        saved_image = self.image_dir / shop.image_url.rsplit("/", 1)[-1]
        self.assertEqual(saved_image.read_bytes(), JPEG_BYTES)
        self.assertIn(f"Instagram: {IG_RAMEN_URL}", shop.comments)
        self.assertEqual(shop.recommended_by, "NaichenBot")

    async def test_naichenbot_embed_fallback_succeeds_when_ig_is_login_walled_or_offline(self) -> None:
        embed = make_embed(
            title="中華ソバビリケン 浅草店",
            url=GMAPS_NAICHEN_URL,
            fields=[("地址", "東京都台東区雷門2-4-1")],
            image_url=VERCEL_BLOB_IMAGE_URL,
        )
        for label, ig_side_effect in (
            ("login_wall", lambda url: fake_html_response(IG_LOGIN_WALL_HTML, url=url)),
            ("network_error", lambda url: (_ for _ in ()).throw(requests.ConnectionError("ig timeout"))),
        ):
            with self.subTest(case=label):
                self.db = RestaurantDB(str(self.case_path / f"case_{label}.sqlite3"))
                msg = self.make_message(
                    content=IG_RAMEN_URL,
                    author_id=4242,
                    author_name="NaichenBot",
                    is_bot=True,
                    embeds=[embed],
                )
                llm = fake_llm_client({
                    "post_kind": "single_restaurant",
                    "name": "中華ソバビリケン 浅草店",
                    "category": "拉麵",
                    "area": "浅草",
                    "address": "東京都台東区雷門2-4-1",
                    "comments": "從機器人卡片整理",
                    "keywords": ["拉麵"],
                    "reason": "Embed 包含完整店名與地址",
                })

                def fake_get(url: str, **kwargs):
                    if url == IG_RAMEN_URL:
                        return ig_side_effect(url)
                    if url == VERCEL_BLOB_IMAGE_URL:
                        return fake_binary_response([PNG_BYTES], url=url)
                    raise AssertionError(f"Unexpected GET {url}")

                with patch.object(self.bot, "db", self.db), \
                     patch.object(self.bot, "openai_client", llm), \
                     patch.object(extractor, "find_tabelog_url_by_search", return_value=None), \
                     patch.object(extractor, "geocode_place_coordinates", return_value=(35.7109, 139.7945)), \
                     patch.object(extractor.requests, "get", side_effect=fake_get):
                    await self.bot.on_message(msg)

                llm.chat.completions.create.assert_called_once()
                saved = self.db.all()
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0].name, "中華ソバビリケン 浅草店")
                self.assertTrue((saved[0].image_url or "").startswith("/uploads/restaurants/"))
                self.assertIn(f"Instagram: {IG_RAMEN_URL}", saved[0].comments)

    async def test_human_plain_instagram_post_geocodes_address_caches_ig_image_and_appends_url(self) -> None:
        msg = self.make_message(content=IG_RAMEN_URL, author_id=101, author_name="Ken", is_bot=False)
        llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": "中華ソバビリケン 浅草店",
            "category": "拉麵",
            "area": "浅草",
            "address": "東京都台東区雷門2-4-1",
            "comments": "鴨湯配手揉麵",
            "keywords": ["鴨湯"],
            "reason": "單一餐廳",
        })
        geocode_queries: list[str] = []

        def fake_geocode(query: str, **kwargs):
            geocode_queries.append(query)
            return (35.71091, 139.79452)

        def fake_get(url: str, **kwargs):
            if url == IG_RAMEN_URL:
                return fake_html_response(IG_PUBLIC_RAMEN_HTML, url=url)
            if url == CDN_IG_IMAGE_URL:
                return fake_binary_response([WEBP_BYTES], url=url)
            raise AssertionError(f"Unexpected GET {url}")

        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()) as remember_mock, \
             patch.object(extractor, "find_tabelog_url_by_search", return_value=None), \
             patch.object(extractor, "geocode_place_coordinates", side_effect=fake_geocode), \
             patch.object(extractor.requests, "get", side_effect=fake_get):
            await self.bot.on_message(msg)

        remember_mock.assert_awaited_once_with(msg)
        msg.reply.assert_awaited_once()
        self.assertEqual(geocode_queries, ["中華ソバビリケン 浅草店 東京都台東区雷門2-4-1"])
        saved = self.db.all()
        self.assertEqual(len(saved), 1)
        shop = saved[0]
        self.assertEqual(shop.name, "中華ソバビリケン 浅草店")
        self.assertEqual((shop.latitude, shop.longitude), (35.71091, 139.79452))
        self.assertTrue((shop.image_url or "").startswith("/uploads/restaurants/"))
        saved_image = self.image_dir / shop.image_url.rsplit("/", 1)[-1]
        self.assertEqual(saved_image.suffix, ".webp")
        self.assertEqual(saved_image.read_bytes(), WEBP_BYTES)
        self.assertEqual(shop.comments, f"鴨湯配手揉麵\nInstagram: {IG_RAMEN_URL}")

    async def test_non_restaurant_ig_post_is_silent_on_auto_save_and_ephemeral_on_manual_save(self) -> None:
        cat_html = """<!doctype html><html><head>
          <meta property="og:title" content="cat_daily on Instagram: &quot;今天帶貓咪去公園散步&quot;" />
          <meta property="og:image" content="https://scontent-nrt1-1.cdninstagram.com/v/cat.jpg" />
        </head></html>"""
        msg = self.make_message(content="https://www.instagram.com/p/CatWalk123/", author_id=101, author_name="Mia")
        llm = fake_llm_client({
            "post_kind": "non_restaurant",
            "name": None,
            "category": "未分類",
            "area": None,
            "address": None,
            "comments": "",
            "keywords": [],
            "reason": "這是寵物日常貼文，不是餐廳資訊。",
        })

        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
             patch.object(extractor.requests, "get", return_value=fake_html_response(cat_html, url=msg.content)):
            await self.bot.on_message(msg)

            msg.reply.assert_not_awaited()
            self.assertEqual(self.db.all(), [])
            self.assertEqual(list(self.image_dir.iterdir()) if self.image_dir.exists() else [], [])

            interaction = self.make_interaction()
            await self.bot.save_restaurant_from_message.callback(interaction, msg)

        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        sent_text = interaction.followup.send.call_args.args[0]
        self.assertIn("這段我先不存：", sent_text)
        self.assertIn("寵物日常", sent_text)
        self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))
        self.assertEqual(self.db.all(), [])

    async def test_login_walled_ig_post_makes_zero_openai_calls_silent_auto_ephemeral_manual(self) -> None:
        msg = self.make_message(content=IG_LOGIN_WALL_URL, author_id=101, author_name="Mia")
        llm = MagicMock()
        llm.chat.completions.create.side_effect = AssertionError("OpenAI must not be called for login-walled IG URL")

        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
             patch.object(extractor.requests, "get", return_value=fake_html_response(IG_LOGIN_WALL_HTML, url=IG_LOGIN_WALL_URL)):
            await self.bot.on_message(msg)
            msg.reply.assert_not_awaited()
            self.assertEqual(self.db.all(), [])

            interaction = self.make_interaction()
            await self.bot.save_restaurant_from_message.callback(interaction, msg)

        llm.chat.completions.create.assert_not_called()
        interaction.followup.send.assert_awaited_once()
        sent_text = interaction.followup.send.call_args.args[0]
        self.assertIn("這段我先不存：", sent_text)
        self.assertIn("私人帳號或需登入", sent_text)
        self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))

    async def test_login_walled_ig_with_discord_auto_unfurl_embed_makes_zero_openai_calls(self) -> None:
        cases = [
            ("zh_login_title_only", "登入 • Instagram", None),
            ("bare_instagram_empty_desc", "Instagram", ""),
            ("en_login_title_generic_desc", "Login • Instagram", "See Instagram photos and videos from..."),
            ("zh_login_title_welcome_desc", "Log in • Instagram", "歡迎回到 Instagram。登入以查看親朋好友的近況。"),
        ]
        for label, title, description in cases:
            with self.subTest(case=label):
                msg = self.make_message(
                    content=IG_LOGIN_WALL_URL,
                    author_id=101,
                    author_name="Mia",
                    embeds=[make_embed(title=title, url=IG_LOGIN_WALL_URL, description=description)],
                )
                llm = MagicMock()
                llm.chat.completions.create.side_effect = AssertionError(
                    "OpenAI must not be called for login-walled IG auto-unfurl embed"
                )

                with patch.object(self.bot, "openai_client", llm), \
                     patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
                     patch.object(
                         extractor.requests,
                         "get",
                         return_value=fake_html_response(IG_LOGIN_WALL_HTML, url=IG_LOGIN_WALL_URL),
                     ):
                    await self.bot.on_message(msg)
                    msg.reply.assert_not_awaited()
                    self.assertEqual(self.db.all(), [])

                    interaction = self.make_interaction()
                    await self.bot.save_restaurant_from_message.callback(interaction, msg)

                llm.chat.completions.create.assert_not_called()
                interaction.followup.send.assert_awaited_once()
                sent_text = interaction.followup.send.call_args.args[0]
                self.assertIn("這段我先不存：", sent_text)
                self.assertIn("私人帳號或需登入", sent_text)
                self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))

        direct_llm = MagicMock()
        direct_llm.chat.completions.create.side_effect = AssertionError(
            "OpenAI must not be called when snippet only has IG URL and login-wall lines"
        )
        with patch.object(
            extractor.requests,
            "get",
            return_value=fake_html_response(IG_LOGIN_WALL_HTML, url=IG_LOGIN_WALL_URL),
        ):
            direct_res = extractor.extract_restaurant(
                client=direct_llm,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Mia",
                        content=f"{IG_LOGIN_WALL_URL}\n登入 • Instagram\nSee Instagram photos and videos from...",
                        attachment_urls=[],
                    )
                ],
            )
        direct_llm.chat.completions.create.assert_not_called()
        self.assertIsNone(direct_res.name)
        self.assertEqual(direct_res.post_kind, "unidentifiable")

        named_embed_msg = self.make_message(
            content=IG_LOGIN_WALL_URL,
            author_id=101,
            author_name="Mia",
            embeds=[make_embed(title="登入 • Instagram", url=IG_LOGIN_WALL_URL, description="中華ソバビリケン 浅草店")],
        )
        named_llm = fake_llm_client({
            "post_kind": "single_restaurant",
            "name": "中華ソバビリケン 浅草店",
            "category": "拉麵",
            "area": "浅草",
            "address": None,
            "comments": "淺草拉麵",
            "keywords": ["拉麵"],
            "reason": "Embed 描述含真實店名",
        })
        with patch.object(self.bot, "openai_client", named_llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
             patch.object(extractor, "find_tabelog_url_by_search", return_value=None), \
             patch.object(extractor, "geocode_place_coordinates", return_value=None), \
             patch.object(
                 extractor.requests,
                 "get",
                 return_value=fake_html_response(IG_LOGIN_WALL_HTML, url=IG_LOGIN_WALL_URL),
             ):
            await self.bot.on_message(named_embed_msg)

        named_llm.chat.completions.create.assert_called_once()
        self.assertEqual([shop.name for shop in self.db.all()], ["中華ソバビリケン 浅草店"])

    async def test_multi_restaurant_roundup_rejected_even_if_llm_returns_name_and_bogus_names_blocked(self) -> None:
        roundup_html = """<!doctype html><html><head>
          <meta property="og:description" content="500 likes, 10 comments - tokyo_eats on March 5, 2025: &quot;東京拉麵必吃5選！1. 一蘭 2. 無敵家 3. 麵屋武藏&quot;." />
        </head></html>"""
        msg = self.make_message(content="https://www.instagram.com/p/Top5Ramen/", author_id=101, author_name="Ken")
        llm = fake_llm_client({
            "post_kind": "multi_restaurant",
            "name": "東京拉麵必吃5選",
            "category": "拉麵",
            "area": "東京",
            "address": None,
            "comments": "多間整理",
            "keywords": ["拉麵"],
            "reason": "這篇貼文介紹多間餐廳，無法單獨存成一家店。",
        })

        with patch.object(self.bot, "openai_client", llm), \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()), \
             patch.object(extractor.requests, "get", return_value=fake_html_response(roundup_html, url=msg.content)):
            extracted = extractor.extract_restaurant(
                client=llm,
                model="test-model",
                messages=[extractor.MessageSnippet(author="Ken", content=msg.content, attachment_urls=[])],
            )
            self.assertIsNone(extracted.name)
            self.assertEqual(extracted.post_kind, "multi_restaurant")

            await self.bot.on_message(msg)
            msg.reply.assert_not_awaited()
            self.assertEqual(self.db.all(), [])

            interaction = self.make_interaction()
            await self.bot.save_restaurant_from_message.callback(interaction, msg)

        interaction.followup.send.assert_awaited_once()
        self.assertIn("多間餐廳", interaction.followup.send.call_args.args[0])
        self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))

        for bogus in ("Instagram", "登入 • Instagram", "Login • Instagram", "@tokyo_ramen", "https://instagram.com/p/x/"):
            with self.subTest(bogus_name=bogus):
                bogus_llm = fake_llm_client({
                    "post_kind": "single_restaurant",
                    "name": bogus,
                    "category": "未分類",
                    "area": None,
                    "comments": "",
                    "keywords": [],
                    "reason": "bad",
                })
                res = extractor.extract_restaurant(
                    client=bogus_llm,
                    model="test-model",
                    messages=[extractor.MessageSnippet(author="Ken", content="隨便貼的", attachment_urls=[])],
                )
                self.assertIsNone(res.name)

    async def test_own_bot_immunity_and_unrelated_external_bot_ignored_without_chat_memory(self) -> None:
        own_msg = self.make_message(
            content=f"已自動儲存這間餐廳 {TABELOG_ASAKUSA_URL}",
            author_id=self.bot_user.id,
            author_name="食べログBOT",
            is_bot=True,
            embeds=[make_embed(title="中華ソバビリケン", url=GMAPS_NAICHEN_URL)],
        )
        other_bot_chatter = self.make_message(
            content="Welcome to the server!",
            author_id=8888,
            author_name="WelcomeBot",
            is_bot=True,
            embeds=[make_embed(title="Server Rules", description="Be nice")],
        )

        with patch.object(self.bot, "auto_save_restaurant_from_message", new=AsyncMock()) as auto_save_mock, \
             patch.object(self.bot, "remember_chat_message", new=AsyncMock()) as remember_mock:
            await self.bot.on_message(own_msg)
            await self.bot.on_message(other_bot_chatter)

        self.assertTrue(self.bot.is_own_bot_message(own_msg))
        self.assertFalse(self.bot.is_own_bot_message(other_bot_chatter))
        auto_save_mock.assert_not_awaited()
        remember_mock.assert_not_awaited()
        own_msg.reply.assert_not_awaited()
        other_bot_chatter.reply.assert_not_awaited()

        # snippets_for_target_message excludes own bot & unrelated bot references, includes external food bot
        self.assertEqual(await self.bot.snippets_for_target_message(own_msg), [])

        naichen_msg = self.make_message(
            content=IG_RAMEN_URL,
            author_id=4242,
            author_name="NaichenBot",
            is_bot=True,
            embeds=[make_embed(title="中華ソバビリケン", url=GMAPS_NAICHEN_URL)],
        )
        reply_to_naichen = self.make_message(
            content="這間我想吃",
            author_id=101,
            author_name="Ken",
            reference=SimpleNamespace(message_id=naichen_msg.id, resolved=None),
        )
        reply_to_naichen.channel.fetch_message = AsyncMock(return_value=naichen_msg)
        snippets = await self.bot.snippets_for_target_message(reply_to_naichen)
        self.assertEqual([s.author for s in snippets], ["NaichenBot", "Ken"])

        reply_to_unrelated_bot = self.make_message(
            content="收到",
            author_id=101,
            author_name="Ken",
            reference=SimpleNamespace(message_id=other_bot_chatter.id, resolved=None),
        )
        reply_to_unrelated_bot.channel.fetch_message = AsyncMock(return_value=other_bot_chatter)
        snippets_unrelated = await self.bot.snippets_for_target_message(reply_to_unrelated_bot)
        self.assertEqual([s.author for s in snippets_unrelated], ["Ken"])

    async def test_direct_tabelog_failure_replies_while_ig_and_bot_failures_stay_silent(self) -> None:
        human_tabelog = self.make_message(content=f"看看 {TABELOG_ASAKUSA_URL}", author_id=101, author_name="Ken")
        human_ig = self.make_message(content=IG_RAMEN_URL, author_id=101, author_name="Ken")
        bot_embed = self.make_message(
            content=IG_RAMEN_URL,
            author_id=4242,
            author_name="NaichenBot",
            is_bot=True,
            embeds=[make_embed(title="某店", url=GMAPS_NAICHEN_URL)],
        )

        with patch.object(self.bot, "extract_restaurant", side_effect=RuntimeError("boom")):
            await self.bot.auto_save_restaurant_from_message(human_tabelog)
            await self.bot.auto_save_restaurant_from_message(human_ig)
            await self.bot.auto_save_restaurant_from_message(bot_embed)

        human_tabelog.reply.assert_awaited_once()
        self.assertIn("自動保存失敗", human_tabelog.reply.call_args.args[0])
        human_ig.reply.assert_not_awaited()
        bot_embed.reply.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
