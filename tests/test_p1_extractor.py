"""Behavior tests for single-fetch Tabelog extraction and local Discord image caching."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import requests

import extractor
from url_utils import validate_url


TABELOG_URL = "https://tabelog.com/tokyo/A1301/A130101/13000001/"
TABELOG_HTML = """<!doctype html>
<html>
<head>
  <meta property="og:title" content="麺屋テスト (新宿/ラーメン) - 食べログ" />
  <meta property="og:image" content="https://tblg.k-img.com/restaurant/images/preview.jpg" />
</head>
<body>
  <div class="budget">
    <p>夜 ￥3,000～￥3,999</p>
    <p>昼 ￥1,000～￥1,999</p>
  </div>
  <table>
    <tr>
      <th>営業時間</th>
      <td>11:30 - 14:30<br/>17:30 - 21:00</td>
    </tr>
  </table>
</body>
</html>
"""


def fake_llm_client(payload: dict) -> MagicMock:
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )
    return client


def fake_html_response(html: str, url: str = TABELOG_URL) -> SimpleNamespace:
    return SimpleNamespace(
        text=html,
        url=url,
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


class SingleFetchTabelogTests(unittest.TestCase):
    def test_extract_restaurant_fetches_tabelog_page_once_for_title_price_hours_and_image(self):
        client = fake_llm_client({
            "name": None,
            "category": "未分類",
            "area": None,
            "comments": "濃厚拉麵",
            "keywords": ["濃厚"],
            "reason": "從連結整理",
        })
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            return fake_html_response(TABELOG_HTML, url=url)

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"推薦這間 {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [TABELOG_URL])
        self.assertEqual(result.name, "麺屋テスト")
        self.assertEqual(result.area, "新宿")
        self.assertEqual(result.category, "ラーメン")
        self.assertEqual(result.tabelog_url, TABELOG_URL)
        self.assertEqual(result.lunch_budget_text, "￥1,000～￥1,999")
        self.assertEqual((result.lunch_budget_min, result.lunch_budget_max), (1000, 1999))
        self.assertEqual(result.dinner_budget_text, "￥3,000～￥3,999")
        self.assertEqual((result.dinner_budget_min, result.dinner_budget_max), (3000, 3999))
        self.assertIsNotNone(result.price_updated_at)
        self.assertIn("11:30 - 14:30", result.business_hours_text or "")
        self.assertIsNotNone(result.business_hours_updated_at)
        self.assertEqual(result.image_url, "https://tblg.k-img.com/restaurant/images/preview.jpg")

    def test_extract_restaurant_fetches_discovered_tabelog_url_once(self):
        client = fake_llm_client({
            "name": "麺屋テスト",
            "category": "拉麵",
            "area": "新宿",
            "comments": "好吃",
            "keywords": ["拉麵"],
            "reason": "店名明確",
        })
        fallback_html = """<!doctype html>
        <html>
        <head>
          <title>麺屋テスト (新宿/ラーメン) - 食べログ</title>
          <meta name="twitter:image" content="https://tblg.k-img.com/twitter-preview.jpg" />
        </head>
        <body>
          <div>昼 ￥1,000～￥1,999</div>
          <table><tr><th>営業時間</th><td>11:00 - 20:00</td></tr></table>
        </body>
        </html>
        """
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            return fake_html_response(fallback_html, url=url)

        with patch.object(extractor, "find_tabelog_url_by_search", return_value=TABELOG_URL), \
             patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content="新宿的麺屋テスト很好吃",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [TABELOG_URL])
        self.assertEqual(result.lunch_budget_text, "￥1,000～￥1,999")
        self.assertEqual(result.business_hours_text, "11:00 - 20:00")
        self.assertEqual(result.image_url, "https://tblg.k-img.com/twitter-preview.jpg")

    def test_failed_tabelog_fetch_is_not_retried_four_times(self):
        client = fake_llm_client({
            "name": "備援拉麵",
            "category": "拉麵",
            "area": "東京",
            "comments": "僅有連結",
            "keywords": ["拉麵"],
            "reason": "保留基本資料",
        })
        with patch.object(extractor.requests, "get", side_effect=requests.ConnectionError("offline")) as mock_get:
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"看看 {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(result.name, "備援拉麵")
        self.assertIsNone(result.lunch_budget_text)
        self.assertIsNone(result.business_hours_text)
        self.assertIsNone(result.image_url)

    def test_standalone_tabelog_fetchers_and_monkeypatch_compatibility(self):
        with patch.object(extractor.requests, "get", return_value=fake_html_response(TABELOG_HTML)):
            self.assertEqual(extractor.fetch_tabelog_title(TABELOG_URL), "麺屋テスト (新宿/ラーメン) - 食べログ")
            self.assertEqual(
                extractor.fetch_tabelog_image_url(TABELOG_URL),
                "https://tblg.k-img.com/restaurant/images/preview.jpg",
            )
            price = extractor.fetch_tabelog_price_info(TABELOG_URL)
            self.assertEqual(price.lunch_budget_text, "￥1,000～￥1,999")
            self.assertEqual(price.dinner_budget_text, "￥3,000～￥3,999")
            hours = extractor.fetch_tabelog_business_hours(TABELOG_URL)
            self.assertIn("11:30 - 14:30", hours.business_hours_text or "")

        client = fake_llm_client({
            "name": None,
            "category": "未分類",
            "area": None,
            "comments": "ok",
            "keywords": [],
            "reason": "ok",
        })
        patched_price = extractor.PriceInfo(lunch_budget_text="￥2,000～￥2,999", lunch_budget_min=2000, lunch_budget_max=2999)
        patched_hours = extractor.BusinessHoursInfo(business_hours_text="10:00 - 18:00")
        with patch.object(extractor, "fetch_tabelog_title", return_value="Patched Shop (渋谷/カフェ) - 食べログ"), \
             patch.object(extractor, "fetch_tabelog_price_info", return_value=patched_price), \
             patch.object(extractor, "fetch_tabelog_business_hours", return_value=patched_hours), \
             patch.object(extractor, "fetch_tabelog_image_url", return_value="https://example.com/patched.jpg"), \
             patch.object(extractor.requests, "get", side_effect=AssertionError("should not fetch network when patched")):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[extractor.MessageSnippet(author="Bob", content=TABELOG_URL, attachment_urls=[])],
            )

        self.assertEqual(result.name, "Patched Shop")
        self.assertEqual(result.area, "渋谷")
        self.assertEqual(result.category, "カフェ")
        self.assertEqual(result.lunch_budget_text, "￥2,000～￥2,999")
        self.assertEqual(result.business_hours_text, "10:00 - 18:00")
        self.assertEqual(result.image_url, "https://example.com/patched.jpg")


class DiscordAttachmentImageDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.upload_dir = Path(self.temp.name) / "uploads"
        self.image_dir = self.upload_dir / "restaurants"
        self.env = patch.dict(os.environ, {"UPLOAD_DIR": str(self.upload_dir)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_downloads_valid_discord_images_for_all_supported_magic_types(self):
        cases = [
            ("https://cdn.discordapp.com/attachments/1/2/ramen.jpg?ex=1&hm=abc", b"\xff\xd8\xffjpgdata", ".jpg"),
            ("https://cdn.discordapp.com/attachments/1/2/sushi.png?ex=2&hm=def", b"\x89PNG\r\n\x1a\npngdata", ".png"),
            ("https://media.discordapp.net/attachments/1/2/photo.png?format=webp", b"RIFF1234WEBPdata", ".webp"),
            ("https://media.discordapp.net/attachments/1/2/steam.gif?ex=3", b"GIF89agifdata", ".gif"),
        ]
        saved_urls: set[str] = set()

        for attachment_url, payload, expected_ext in cases:
            with self.subTest(attachment_url=attachment_url):
                client = fake_llm_client({
                    "name": "麺屋テスト",
                    "category": "拉麵",
                    "area": "新宿",
                    "comments": "附圖",
                    "keywords": ["拉麵"],
                    "reason": "ok",
                })
                calls: list[tuple[str, dict]] = []

                def fake_get(url: str, **kwargs):
                    calls.append((url, kwargs))
                    if url == TABELOG_URL:
                        return fake_html_response(TABELOG_HTML, url=url)
                    return fake_binary_response(
                        [payload[:4], payload[4:]],
                        headers={"Content-Length": str(len(payload))},
                        url=url,
                    )

                with patch.object(extractor.requests, "get", side_effect=fake_get):
                    result = extractor.extract_restaurant(
                        client=client,
                        model="test-model",
                        messages=[
                            extractor.MessageSnippet(
                                author="Alice",
                                content=f"這家超讚 {TABELOG_URL}",
                                attachment_urls=[attachment_url],
                            )
                        ],
                    )

                tabelog_calls = [call for call in calls if call[0] == TABELOG_URL]
                discord_calls = [call for call in calls if call[0] == attachment_url]
                self.assertEqual(len(tabelog_calls), 1)
                self.assertEqual(len(discord_calls), 1)
                self.assertLessEqual(discord_calls[0][1]["timeout"], 6)
                self.assertIsNotNone(result.image_url)
                assert result.image_url is not None
                self.assertTrue(result.image_url.startswith("/uploads/restaurants/"))
                self.assertEqual(validate_url(result.image_url, image=True), result.image_url)
                self.assertNotIn(result.image_url, saved_urls)
                saved_urls.add(result.image_url)

                saved_path = self.image_dir / result.image_url.rsplit("/", 1)[-1]
                self.assertEqual(saved_path.suffix, expected_ext)
                self.assertTrue(saved_path.exists())
                self.assertEqual(saved_path.read_bytes(), payload)

    def test_invalid_magic_oversized_and_failed_downloads_fallback_cleanly(self):
        discord_url = "https://cdn.discordapp.com/attachments/1/2/bad.png?ex=9"
        oversized_chunk = b"\x89PNG\r\n\x1a\n" + b"a" * extractor.MAX_IMAGE_BYTES
        failure_cases = [
            ("invalid_magic_html", lambda url, **kw: fake_binary_response([b"<html>spoof</html>"], url=url)),
            ("empty_body", lambda url, **kw: fake_binary_response([], url=url)),
            (
                "oversized_header",
                lambda url, **kw: fake_binary_response(
                    [b"\x89PNG\r\n\x1a\nok"],
                    headers={"Content-Length": str(extractor.MAX_IMAGE_BYTES + 1)},
                    url=url,
                ),
            ),
            (
                "oversized_stream_ignoring_header",
                lambda url, **kw: fake_binary_response(
                    [oversized_chunk[: 3 * 1024 * 1024], oversized_chunk[3 * 1024 * 1024 :]],
                    headers={"Content-Length": "0"},
                    url=url,
                ),
            ),
            (
                "http_404",
                lambda url, **kw: fake_binary_response(
                    [],
                    url=url,
                    status_error=requests.HTTPError("404 expired"),
                ),
            ),
            ("network_offline", lambda url, **kw: (_ for _ in ()).throw(requests.Timeout("timed out"))),
            (
                "cross_host_redirect",
                lambda url, **kw: fake_binary_response(
                    [b"\x89PNG\r\n\x1a\nok"],
                    url="https://evil.example/image.png",
                ),
            ),
        ]

        for label, responder in failure_cases:
            with self.subTest(case=label):
                client = fake_llm_client({
                    "name": "麺屋テスト",
                    "category": "拉麵",
                    "area": "新宿",
                    "comments": "附圖失敗",
                    "keywords": ["拉麵"],
                    "reason": "ok",
                })

                def fake_get(url: str, **kwargs):
                    if url == TABELOG_URL:
                        return fake_html_response(TABELOG_HTML, url=url)
                    if url == discord_url:
                        return responder(url, **kwargs)
                    return fake_html_response("<html></html>", url=url)

                with patch.object(extractor.requests, "get", side_effect=fake_get):
                    result_with_tabelog = extractor.extract_restaurant(
                        client=client,
                        model="test-model",
                        messages=[
                            extractor.MessageSnippet(
                                author="Alice",
                                content=f"試試 {TABELOG_URL}",
                                attachment_urls=[discord_url],
                            )
                        ],
                    )
                    result_without_tabelog = extractor.extract_restaurant(
                        client=client,
                        model="test-model",
                        messages=[
                            extractor.MessageSnippet(
                                author="Alice",
                                content="沒有連結的餐廳",
                                attachment_urls=[discord_url],
                            )
                        ],
                    )

                self.assertEqual(
                    result_with_tabelog.image_url,
                    "https://tblg.k-img.com/restaurant/images/preview.jpg",
                )
                self.assertIsNone(result_without_tabelog.image_url)
                saved_files = list(self.image_dir.iterdir()) if self.image_dir.exists() else []
                self.assertEqual(saved_files, [])

    def test_falls_through_to_second_valid_discord_attachment_and_honors_default_upload_dir(self):
        bad_url = "https://cdn.discordapp.com/attachments/1/2/bad.png?ex=1"
        good_url = "https://media.discordapp.net/attachments/1/2/good.jpg?ex=2"
        jpeg_bytes = b"\xff\xd8\xffvalidjpeg"
        client = fake_llm_client({
            "name": "二番目拉麵",
            "category": "拉麵",
            "area": "東京",
            "comments": "第二張圖有效",
            "keywords": ["拉麵"],
            "reason": "ok",
        })

        def fake_get(url: str, **kwargs):
            if url == bad_url:
                return fake_binary_response([b"not-an-image"], url=url)
            if url == good_url:
                return fake_binary_response([jpeg_bytes], url=url)
            return fake_html_response("<html></html>", url=url)

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content="這家不錯",
                        attachment_urls=[
                            "https://cdn.discordapp.com/attachments/1/2/menu.pdf",
                            bad_url,
                            good_url,
                        ],
                    )
                ],
            )

        self.assertIsNotNone(result.image_url)
        assert result.image_url is not None
        self.assertTrue(result.image_url.startswith("/uploads/restaurants/"))
        saved_path = self.image_dir / result.image_url.rsplit("/", 1)[-1]
        self.assertEqual(saved_path.suffix, ".jpg")
        self.assertEqual(saved_path.read_bytes(), jpeg_bytes)

        with patch.dict(os.environ, {}, clear=False), \
             patch.object(extractor, "BASE_DIR", Path(self.temp.name) / "default_base"), \
             patch.object(extractor.requests, "get", return_value=fake_binary_response([jpeg_bytes], url=good_url)):
            os.environ.pop("UPLOAD_DIR", None)
            default_url = extractor.download_discord_image_attachment(good_url)
            self.assertIsNotNone(default_url)
            assert default_url is not None
            default_path = (
                Path(self.temp.name)
                / "default_base"
                / "uploads"
                / "restaurants"
                / default_url.rsplit("/", 1)[-1]
            )
            self.assertTrue(default_path.exists())
            self.assertEqual(default_path.read_bytes(), jpeg_bytes)


if __name__ == "__main__":
    unittest.main()
