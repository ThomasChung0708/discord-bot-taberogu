"""Offline tests for coordinate extraction and Tabelog closure/relocation/pause patrol."""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
import requests

import extractor


TABELOG_URL = "https://tabelog.com/tokyo/A1301/A130101/13000001/"
RELOCATED_TARGET_URL = "https://tabelog.com/tokyo/A1301/A130102/13999999/"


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
    html: str = "",
    *,
    status_code: int = 200,
    url: str = TABELOG_URL,
    json_payload: object = None,
) -> SimpleNamespace:
    def raise_for_status() -> None:
        if status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}")

    def json_fn() -> object:
        if json_payload is not None:
            return json_payload
        return json.loads(html) if html else {}

    return SimpleNamespace(
        status_code=status_code,
        text=html,
        url=url,
        json=json_fn,
        raise_for_status=raise_for_status,
    )


class GoogleMapsCoordinateTests(unittest.TestCase):
    def test_exact_pin_3d_4d_prioritized_over_viewport_at_coords(self):
        url = (
            "https://www.google.com/maps/place/Tokyo+Station/@35.680000,139.760000,15z/"
            "data=!3m1!4b1!4m6!3m5!1s0x60188bfbd89f700b:0x277c49ba34ed38!8m2!3d35.681236!4d139.767125"
        )
        self.assertEqual(
            extractor.extract_coordinates_from_google_maps_url(url),
            (35.681236, 139.767125),
        )

    def test_pin_and_viewport_support_negative_and_encoded_coords(self):
        pin_url = "https://www.google.com/maps/place/Sydney/@-33.85,151.20,14z/data=%213d-33.856784%214d151.215297"
        self.assertEqual(
            extractor.extract_coordinates_from_google_maps_url(pin_url),
            (-33.856784, 151.215297),
        )
        viewport_url = "https://www.google.com/maps/place/Shop/@35.658034,139.701636,17z"
        self.assertEqual(
            extractor.extract_coordinates_from_google_maps_url(viewport_url),
            (35.658034, 139.701636),
        )

    def test_query_parameter_fallbacks_q_ll_center_destination(self):
        cases = [
            ("https://maps.google.com/?q=35.689487,139.691706", (35.689487, 139.691706)),
            ("https://maps.google.com/?ll=35.6595,139.7004", (35.6595, 139.7004)),
            ("https://www.google.com/maps/search/?api=1&center=34.6937,135.5023", (34.6937, 135.5023)),
            ("https://www.google.com/maps/dir/?api=1&destination=35.0116,135.7681", (35.0116, 135.7681)),
            ("https://maps.google.com/?q=loc:35.6812,139.7671", (35.6812, 139.7671)),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(extractor.extract_coordinates_from_google_maps_url(url), expected)

    def test_rejects_invalid_bounds_zero_zero_and_non_coordinate_urls(self):
        invalid_urls = [
            None,
            "",
            "https://www.google.com/maps/search/?api=1&query=Ramen+Shinjuku",
            "https://www.google.com/maps/place/Zero/@0.0,0.0,15z",
            "https://www.google.com/maps/place/ZeroPin/data=!3d0!4d0",
            "https://www.google.com/maps/place/BadLat/@91.0,139.7,15z",
            "https://www.google.com/maps/place/BadLng/@35.6,181.0,15z",
            "https://maps.google.com/?q=-90.1,139.7",
            "https://maps.google.com/?ll=35.6,-180.5",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertIsNone(extractor.extract_coordinates_from_google_maps_url(url))

    def test_validate_coordinates_edge_cases(self):
        self.assertIsNone(extractor._validate_coordinates(0.0, 0.0))
        self.assertIsNone(extractor._validate_coordinates(float("nan"), 139.7))
        self.assertIsNone(extractor._validate_coordinates(35.6, float("inf")))
        self.assertIsNone(extractor._validate_coordinates(True, 139.7))
        self.assertEqual(extractor._validate_coordinates(0.0, 139.7), (0.0, 139.7))
        self.assertEqual(extractor._validate_coordinates(-90.0, -180.0), (-90.0, -180.0))

    def test_fetch_google_maps_coordinates_direct_url_makes_zero_http_calls(self):
        direct_url = "https://www.google.com/maps/place/Tokyo/@35.681236,139.767125,17z"
        plain_search = "https://www.google.com/maps/search/?api=1&query=Ramen"
        with patch.object(
            extractor.requests,
            "get",
            side_effect=AssertionError("should not make HTTP request"),
        ):
            self.assertEqual(
                extractor.fetch_google_maps_coordinates(direct_url),
                (35.681236, 139.767125),
            )
            self.assertIsNone(extractor.fetch_google_maps_coordinates(plain_search))
            self.assertIsNone(extractor.fetch_google_maps_coordinates(None))

    def test_fetch_google_maps_coordinates_follows_short_link_and_ignores_staticmap_html(self):
        short_url = "https://maps.app.goo.gl/RedirectCoord123"
        redirect_url = "https://www.google.com/maps/place/Test/@35.658034,139.701636,16z"
        with patch.object(
            extractor.requests,
            "get",
            return_value=fake_http_response("<html></html>", url=redirect_url),
        ) as mock_get:
            self.assertEqual(
                extractor.fetch_google_maps_coordinates(short_url, timeout=6),
                (35.658034, 139.701636),
            )
            mock_get.assert_called_once()
            self.assertEqual(mock_get.call_args.kwargs["timeout"], 6)
            self.assertTrue(mock_get.call_args.kwargs["allow_redirects"])
            self.assertEqual(mock_get.call_args.kwargs["headers"], extractor.TABELOG_HEADERS)

        # Oregon us-west1 default staticmap viewport in og:image must NEVER be scraped as coordinates
        oregon_html = """<!doctype html><html><head>
        <meta property="og:image" content="https://maps.google.com/maps/api/staticmap?center=45.263187,-121.0885805&amp;zoom=7" />
        </head><body></body></html>"""
        query_redirect = "https://www.google.com/maps?q=Sushi+Ginza+Tokyo&ftid=0x60188be5a1234567:0x1"
        with patch.object(
            extractor.requests,
            "get",
            return_value=fake_http_response(oregon_html, url=query_redirect),
        ):
            self.assertIsNone(extractor.fetch_google_maps_coordinates("https://maps.app.goo.gl/OregonTrap"))
            self.assertIsNone(extractor.fetch_google_maps_coordinates("https://goo.gl/maps/OregonTrap"))
            self.assertEqual(extractor.extract_google_maps_query(query_redirect), "Sushi Ginza Tokyo")

        with patch.object(extractor.requests, "get", side_effect=requests.Timeout("timed out")):
            self.assertIsNone(extractor.fetch_google_maps_coordinates("https://maps.app.goo.gl/TimedOut"))

    def test_geocode_place_coordinates_offline_when_key_empty_and_uses_places_essentials_header(self):
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": ""}, clear=False), \
             patch.object(extractor.requests, "post", side_effect=AssertionError("must stay offline")), \
             patch.object(extractor.requests, "get", side_effect=AssertionError("must stay offline")):
            self.assertIsNone(extractor.geocode_place_coordinates("銀座壽司 東京"))
            self.assertIsNone(extractor.geocode_place_coordinates("", api_key="server-key-123"))

        places_payload = {"places": [{"location": {"latitude": 35.671712, "longitude": 139.764921}}]}
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "env-server-key"}, clear=False), \
             patch.object(
                 extractor.requests,
                 "post",
                 return_value=fake_http_response(json_payload=places_payload),
             ) as mock_post, \
             patch.object(
                 extractor.requests,
                 "get",
                 side_effect=AssertionError("should not call Geocoding API when Places succeeds"),
             ):
            coords = extractor.geocode_place_coordinates("銀座壽司 東京", timeout=7)

        self.assertEqual(coords, (35.671712, 139.764921))
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://places.googleapis.com/v1/places:searchText")
        self.assertEqual(
            mock_post.call_args.kwargs["headers"],
            {
                "X-Goog-Api-Key": "env-server-key",
                "X-Goog-FieldMask": "places.location",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(
            mock_post.call_args.kwargs["json"],
            {"textQuery": "銀座壽司 東京", "regionCode": "JP", "languageCode": "ja"},
        )
        self.assertEqual(mock_post.call_args.kwargs["timeout"], 7)

    def test_geocode_place_coordinates_falls_back_to_geocoding_api_and_validates(self):
        geocode_payload = {
            "status": "OK",
            "results": [{"geometry": {"location": {"lat": 35.689487, "lng": 139.691706}}}],
        }
        with patch.object(
            extractor.requests,
            "post",
            return_value=fake_http_response(json_payload={"places": []}),
        ) as mock_post, \
             patch.object(
                 extractor.requests,
                 "get",
                 return_value=fake_http_response(json_payload=geocode_payload),
             ) as mock_get:
            coords = extractor.geocode_place_coordinates("新宿拉麵 新宿", api_key="srv-key", timeout=5)

        self.assertEqual(coords, (35.689487, 139.691706))
        mock_post.assert_called_once()
        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.args[0], "https://maps.googleapis.com/maps/api/geocode/json")
        self.assertEqual(
            mock_get.call_args.kwargs["params"],
            {"address": "新宿拉麵 新宿", "region": "jp", "language": "ja", "key": "srv-key"},
        )
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 5)

        # Reject invalid (0,0) coordinates from both endpoints
        with patch.object(
            extractor.requests,
            "post",
            return_value=fake_http_response(json_payload={"places": [{"location": {"latitude": 0.0, "longitude": 0.0}}]}),
        ), patch.object(
            extractor.requests,
            "get",
            return_value=fake_http_response(json_payload={"results": [{"geometry": {"location": {"lat": 95.0, "lng": 139.0}}}]}),
        ):
            self.assertIsNone(extractor.geocode_place_coordinates("Zero Place", api_key="srv-key"))


class TabelogCoordinateTests(unittest.TestCase):
    def test_jsonld_dict_and_list_geo_extraction(self):
        dict_html = """<!doctype html><html><head>
        <script type="application/ld+json">
        {"@context": "https://schema.org", "@type": "Restaurant",
         "name": "麺屋テスト",
         "geo": {"@type": "GeoCoordinates", "latitude": "35.689501", "longitude": "139.691712"}}
        </script></head><body></body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(BeautifulSoup(dict_html, "html.parser")),
            (35.689501, 139.691712),
        )

        list_html = """<!doctype html><html><head>
        <script type="application/ld+json">{broken json</script>
        <script type="application/ld+json">
        [
          {"@type": "BreadcrumbList"},
          {"@type": "Restaurant", "geo": {"latitude": 35.661777, "longitude": 139.704051}}
        ]
        </script></head><body></body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(BeautifulSoup(list_html, "html.parser")),
            (35.661777, 139.704051),
        )

    def test_static_map_meta_and_data_attribute_fallbacks(self):
        static_map_markers_html = """<!doctype html><html><body>
        <img class="js-map-lazyload"
             data-original="https://maps.googleapis.com/maps/api/staticmap?center=35.6800,139.7600&amp;markers=color:red%7C35.681236,139.767125" />
        </body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(
                BeautifulSoup(static_map_markers_html, "html.parser")
            ),
            (35.681236, 139.767125),
        )

        static_map_center_html = """<!doctype html><html><body>
        <img src="https://maps.googleapis.com/maps/api/staticmap?center=34.702485,135.495951&amp;zoom=16" />
        </body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(
                BeautifulSoup(static_map_center_html, "html.parser")
            ),
            (34.702485, 135.495951),
        )

        meta_html = """<!doctype html><html><head>
        <meta property="place:location:latitude" content="35.6762" />
        <meta property="place:location:longitude" content="139.6503" />
        </head><body></body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(BeautifulSoup(meta_html, "html.parser")),
            (35.6762, 139.6503),
        )

        data_attr_html = """<!doctype html><html><body>
        <div id="map" data-lat="35.658581" data-lng="139.745433"></div>
        </body></html>"""
        self.assertEqual(
            extractor._parse_tabelog_coordinates_from_soup(
                BeautifulSoup(data_attr_html, "html.parser")
            ),
            (35.658581, 139.745433),
        )

    def test_fetch_tabelog_coordinates_uses_shared_fetch_and_handles_failure(self):
        html = """<!doctype html><html><head>
        <script type="application/ld+json">
        {"@type": "Restaurant", "geo": {"latitude": 35.681236, "longitude": 139.767125}}
        </script></head></html>"""
        with patch.object(extractor.requests, "get", return_value=fake_http_response(html)) as mock_get:
            self.assertEqual(
                extractor.fetch_tabelog_coordinates(TABELOG_URL),
                (35.681236, 139.767125),
            )
            mock_get.assert_called_once()

        with patch.object(extractor.requests, "get", side_effect=requests.Timeout("timed out")):
            self.assertIsNone(extractor.fetch_tabelog_coordinates(TABELOG_URL))


class TabelogStatusPatrolTests(unittest.TestCase):
    def test_check_tabelog_status_closed_badge(self):
        html = """<!doctype html><html><head>
        <title>【閉店】麺屋テスト (新宿/ラーメン) - 食べログ</title>
        <meta property="og:title" content="【閉店】麺屋テスト (新宿/ラーメン) - 食べログ" />
        </head><body><table class="rstinfo-table"><tr><td class="rstinfo-table__name">麺屋テスト</td></tr></table></body></html>"""
        with patch.object(extractor.requests, "get", return_value=fake_http_response(html)) as mock_get:
            res = extractor.check_tabelog_status(TABELOG_URL, timeout=5)

        self.assertEqual(res, extractor.TabelogStatusResult(status="closed", badge_text="閉店", relocated_url=None))
        self.assertEqual(mock_get.call_args.kwargs["headers"], extractor.TABELOG_HEADERS)
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 5)

    def test_check_tabelog_status_relocated_with_and_without_target_link(self):
        html_with_link = f"""<!doctype html><html><head>
        <title>【移転】麺屋テスト (新宿/ラーメン) - 食べログ</title>
        <link rel="canonical" href="{TABELOG_URL}" />
        </head><body>
          <header><a href="{TABELOG_URL}">麺屋テスト</a><a href="https://tabelog.com/tokyo/">東京</a></header>
          <div class="rstinfo-table__notice">
            この店舗は移転しました。新しい店舗ページは
            <a href="{RELOCATED_TARGET_URL}">こちら</a>
          </div>
        </body></html>"""
        with patch.object(extractor.requests, "get", return_value=fake_http_response(html_with_link)):
            res = extractor.check_tabelog_status(TABELOG_URL)
        self.assertEqual(
            res,
            extractor.TabelogStatusResult(
                status="relocated",
                badge_text="移転",
                relocated_url=RELOCATED_TARGET_URL,
            ),
        )

        html_without_link = f"""<!doctype html><html><head>
        <title>【移転】麺屋テスト (新宿/ラーメン) - 食べログ</title>
        <link rel="canonical" href="{TABELOG_URL}" />
        </head><body>
          <div class="rstinfo-table__notice">
            <a href="{TABELOG_URL}">移転前の店舗情報</a>
          </div>
          <footer><a href="https://tabelog.com/tokyo/A1301/A130101/13888888/">近くの人気店</a></footer>
        </body></html>"""
        with patch.object(extractor.requests, "get", return_value=fake_http_response(html_without_link)):
            res_no_link = extractor.check_tabelog_status(TABELOG_URL)
        self.assertEqual(
            res_no_link,
            extractor.TabelogStatusResult(status="relocated", badge_text="移転", relocated_url=None),
        )

    def test_check_tabelog_status_paused_title_and_badge(self):
        cases = [
            """<!doctype html><html><head>
            <meta property="og:title" content="【掲載保留】麺屋テスト (新宿/ラーメン) - 食べログ" />
            </head><body></body></html>""",
            """<!doctype html><html><head>
            <title>麺屋テスト (新宿/ラーメン) - 食べログ</title>
            </head><body><span class="rst-status">掲載保留</span></body></html>""",
        ]
        for html in cases:
            with self.subTest(html=html[:40]), patch.object(
                extractor.requests, "get", return_value=fake_http_response(html)
            ):
                res = extractor.check_tabelog_status(TABELOG_URL)
                self.assertEqual(
                    res,
                    extractor.TabelogStatusResult(status="paused", badge_text="掲載保留", relocated_url=None),
                )

    def test_check_tabelog_status_open_restaurant_and_no_false_positives(self):
        html = """<!doctype html><html><head>
        <title>麺屋テスト (新宿/ラーメン) - 食べログ</title>
        <meta property="og:title" content="麺屋テスト (新宿/ラーメン) - 食べログ" />
        </head><body>
          <div class="rstinfo-table__notice">渋谷から移転オープン！ラストオーダーは閉店30分前です。</div>
          <table class="rstinfo-table"><tr><td class="rstinfo-table__name">麺屋テスト</td></tr></table>
        </body></html>"""
        with patch.object(extractor.requests, "get", return_value=fake_http_response(html)):
            res = extractor.check_tabelog_status(TABELOG_URL)
        self.assertEqual(res, extractor.TabelogStatusResult(status="open", badge_text=None, relocated_url=None))

    def test_check_tabelog_status_http_404_is_closed_and_transient_errors_are_unknown(self):
        with patch.object(extractor.requests, "get", return_value=fake_http_response("", status_code=404)):
            self.assertEqual(
                extractor.check_tabelog_status(TABELOG_URL),
                extractor.TabelogStatusResult(status="closed", badge_text="HTTP 404", relocated_url=None),
            )

        for code in (429, 500, 502, 503):
            with self.subTest(status_code=code), patch.object(
                extractor.requests, "get", return_value=fake_http_response("error", status_code=code)
            ):
                res = extractor.check_tabelog_status(TABELOG_URL)
                self.assertEqual(res.status, "unknown")
                self.assertEqual(res.badge_text, f"HTTP {code}")

        for exc in (requests.Timeout("timed out"), requests.ConnectionError("offline")):
            with self.subTest(exc=type(exc).__name__), patch.object(
                extractor.requests, "get", side_effect=exc
            ):
                res = extractor.check_tabelog_status(TABELOG_URL)
                self.assertEqual(res.status, "unknown")

    def test_check_tabelog_status_unrecognized_html_and_non_tabelog_urls_are_unknown(self):
        for html in ("", "<html><body>Hello</body></html>", "<html><head><title>Just a moment...</title></head></html>"):
            with self.subTest(html=html), patch.object(
                extractor.requests, "get", return_value=fake_http_response(html)
            ):
                self.assertEqual(extractor.check_tabelog_status(TABELOG_URL).status, "unknown")

        with patch.object(
            extractor.requests, "get", side_effect=AssertionError("should not request non-tabelog URL")
        ):
            for bad_url in (
                None,
                "",
                "https://example.com/tokyo/A1301/A130101/13000001/",
                "https://tabelog.com.evil.com/tokyo/A1301/A130101/13000001/",
                "javascript:alert(1)",
            ):
                with self.subTest(url=bad_url):
                    self.assertEqual(
                        extractor.check_tabelog_status(bad_url),
                        extractor.TabelogStatusResult(status="unknown"),
                    )


class ExtractRestaurantIntegrationTests(unittest.TestCase):
    def test_extract_restaurant_single_get_populates_coords_and_status_from_tabelog(self):
        html = """<!doctype html><html><head>
        <meta property="og:title" content="【閉店】麺屋テスト (新宿/ラーメン) - 食べログ" />
        <meta property="og:image" content="https://tblg.k-img.com/preview.jpg" />
        <script type="application/ld+json">
        {"@type": "Restaurant", "geo": {"latitude": 35.689501, "longitude": 139.691712}}
        </script>
        </head><body>
          <div>夜 ￥3,000～￥3,999</div>
          <div>昼 ￥1,000～￥1,999</div>
          <table><tr><th>営業時間</th><td>11:30 - 14:30</td></tr></table>
        </body></html>"""
        client = fake_llm_client({
            "name": "麺屋テスト",
            "category": "拉麵",
            "area": "新宿",
            "comments": "以前很愛吃",
            "keywords": ["拉麵"],
            "reason": "ok",
        })
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            return fake_http_response(html, url=url)

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"記錄一下 {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [TABELOG_URL])
        self.assertEqual(result.latitude, 35.689501)
        self.assertEqual(result.longitude, 139.691712)
        self.assertEqual(result.tabelog_status, "closed")
        self.assertEqual(result.lunch_budget_text, "￥1,000～￥1,999")
        self.assertEqual(result.business_hours_text, "11:30 - 14:30")
        self.assertEqual(result.image_url, "https://tblg.k-img.com/preview.jpg")

    def test_extract_restaurant_prefers_google_maps_coords_without_extra_http_get(self):
        maps_url = (
            "https://www.google.com/maps/place/Test+Ramen/@35.6800,139.7600,15z/"
            "data=!3m1!4b1!8m2!3d35.681236!4d139.767125"
        )
        tabelog_html = """<!doctype html><html><head>
        <meta property="og:title" content="麺屋テスト (東京/ラーメン) - 食べログ" />
        <script type="application/ld+json">
        {"@type": "Restaurant", "geo": {"latitude": 35.600000, "longitude": 139.600000}}
        </script></head><body></body></html>"""
        client = fake_llm_client({
            "name": "麺屋テスト",
            "category": "拉麵",
            "area": "東京",
            "comments": "推薦",
            "keywords": ["拉麵"],
            "reason": "ok",
        })
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            return fake_http_response(tabelog_html, url=url)

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"{maps_url} {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [TABELOG_URL])
        self.assertEqual((result.latitude, result.longitude), (35.681236, 139.767125))
        self.assertEqual(result.tabelog_status, "open")

    def test_extract_restaurant_uses_resolved_short_google_maps_url_once(self):
        short_url = "https://maps.app.goo.gl/ShortCode123"
        resolved_url = (
            "https://www.google.com/maps/place/Short+Shop/@35.6500,139.7000,16z/"
            "data=!8m2!3d35.658034!4d139.701636"
        )
        tabelog_html = """<!doctype html><html><head>
        <title>【掲載保留】Short Shop (渋谷/カフェ) - 食べログ</title>
        </head><body></body></html>"""
        client = fake_llm_client({
            "name": None,
            "category": "未分類",
            "area": None,
            "comments": "短網址測試",
            "keywords": [],
            "reason": "ok",
        })
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            if url == short_url:
                return fake_http_response("", url=resolved_url)
            return fake_http_response(tabelog_html, url=url)

        with patch.object(extractor.requests, "get", side_effect=fake_get):
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"{short_url} {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [short_url, TABELOG_URL])
        self.assertEqual(result.name, "Short Shop")
        self.assertEqual((result.latitude, result.longitude), (35.658034, 139.701636))
        self.assertEqual(result.tabelog_status, "paused")

    def test_extract_restaurant_falls_back_to_places_geocode_and_ignores_oregon_staticmap(self):
        short_url = "https://maps.app.goo.gl/QueryOnlyRedirect"
        resolved_url = "https://www.google.com/maps?q=Menya+Test+Shinjuku+Tokyo&ftid=0x60188c0000000001:0x2"
        oregon_html = """<!doctype html><html><head>
        <meta property="og:image" content="https://maps.google.com/maps/api/staticmap?center=45.263187,-121.0885805&amp;zoom=7" />
        </head><body></body></html>"""
        client = fake_llm_client({
            "name": "麺屋テスト",
            "category": "拉麵",
            "area": "新宿",
            "comments": "Places Essentials fallback",
            "keywords": ["拉麵"],
            "reason": "ok",
        })
        requested_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            requested_urls.append(url)
            if url == short_url:
                return fake_http_response(oregon_html, url=resolved_url)
            return fake_http_response("Forbidden", status_code=403, url=url)

        places_payload = {"places": [{"location": {"latitude": 35.689487, "longitude": 139.691706}}]}
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": "server-key-xyz"}, clear=False), \
             patch.object(extractor.requests, "get", side_effect=fake_get), \
             patch.object(
                 extractor.requests,
                 "post",
                 return_value=fake_http_response(json_payload=places_payload),
             ) as mock_post:
            result = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"{short_url} {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )

        self.assertEqual(requested_urls, [short_url, TABELOG_URL])
        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.kwargs["headers"]["X-Goog-FieldMask"],
            extractor.GOOGLE_PLACES_FULL_FIELD_MASK,
        )
        self.assertEqual(mock_post.call_args.kwargs["json"]["textQuery"], "Menya Test Shinjuku Tokyo")
        self.assertEqual((result.latitude, result.longitude), (35.689487, 139.691706))

        # Without GOOGLE_MAPS_SERVER_API_KEY, stays None (does NOT return Oregon 45.26, -121.08)
        with patch.dict(os.environ, {"GOOGLE_MAPS_SERVER_API_KEY": ""}, clear=False), \
             patch.object(extractor.requests, "get", side_effect=fake_get), \
             patch.object(extractor.requests, "post", side_effect=AssertionError("must stay offline")):
            result_no_key = extractor.extract_restaurant(
                client=client,
                model="test-model",
                messages=[
                    extractor.MessageSnippet(
                        author="Alice",
                        content=f"{short_url} {TABELOG_URL}",
                        attachment_urls=[],
                    )
                ],
            )
        self.assertIsNone(result_no_key.latitude)
        self.assertIsNone(result_no_key.longitude)

    def test_extraction_result_defaults_backward_compatible(self):
        result = extractor.ExtractionResult(
            name="Shop",
            category="拉麵",
            area="新宿",
            tabelog_url=None,
            google_maps_url=None,
            image_url=None,
            comments="ok",
            keywords=[],
            reason="ok",
        )
        self.assertIsNone(result.latitude)
        self.assertIsNone(result.longitude)
        self.assertEqual(result.tabelog_status, "open")


if __name__ == "__main__":
    unittest.main()
