from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import math
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from db import Restaurant, normalize_search_text
from geo_search import (
    DEFAULT_NEARBY_MAX_KM,
    OFFLINE_JAPAN_LANDMARKS,
    ProximityMatch,
    ProximityQuery,
    build_shop_map_url,
    estimate_walk_minutes,
    extract_proximity_query,
    format_distance_badge,
    haversine_km,
    rank_restaurants_by_proximity,
    resolve_landmark_coordinates,
)


SHOP = Restaurant(
    id=1, name="食堂", category="定食", area="東京", tabelog_url=None,
    google_maps_url=None, image_url=None, comments="", keywords=[], tags=[],
    source_channel_id=1, source_message_id=None, created_by="tester",
    recommended_by=None, created_at="2026-12-01", latitude=35.0, longitude=139.0,
)


class ProximityExtractionTests(unittest.TestCase):
    def test_chinese_nearby_walkable(self):
        query = extract_proximity_query("東京巨蛋附近走路能到的店")
        self.assertEqual(query, ProximityQuery("東京巨蛋", "東京巨蛋 日本", max_km=1.5))

    def test_chinese_walking_minutes(self):
        query = extract_proximity_query("秋葉原站走路 10 分鐘內有什麼吃的")
        self.assertEqual(query, ProximityQuery("秋葉原站", "秋葉原站 日本", max_walk_minutes=10))

    def test_chinese_short_walking_minutes(self):
        query = extract_proximity_query("秋葉原步行15分以內")
        self.assertEqual(query.max_walk_minutes, 15)
        self.assertEqual(query.landmark_text, "秋葉原")
        self.assertIsNone(query.max_km)

    def test_chinese_nearest_has_limit_without_implicit_radius(self):
        query = extract_proximity_query("離新宿御苑最近的 3 間店")
        self.assertEqual(query, ProximityQuery("新宿御苑", "新宿御苑 日本", limit=3))

    def test_chinese_meters(self):
        query = extract_proximity_query("距離東京車站 800 公尺內")
        self.assertEqual(query, ProximityQuery("東京車站", "東京車站 日本", max_km=0.8))

    def test_chinese_decimal_kilometers(self):
        query = extract_proximity_query("新宿站 1.2km 以內")
        self.assertEqual(query.max_km, 1.2)
        self.assertEqual(query.landmark_text, "新宿站")

    def test_japanese_walking_minutes(self):
        query = extract_proximity_query("東京駅徒歩10分以内")
        self.assertEqual(query, ProximityQuery("東京駅", "東京駅 日本", max_walk_minutes=10))

    def test_japanese_nearby(self):
        query = extract_proximity_query("渋谷駅の近く")
        self.assertEqual(query, ProximityQuery("渋谷駅", "渋谷駅 日本", max_km=1.5))

    def test_japanese_kilometers(self):
        query = extract_proximity_query("上野から1km以内")
        self.assertEqual(query, ProximityQuery("上野", "上野 日本", max_km=1.0))

    def test_japanese_nearest(self):
        query = extract_proximity_query("東京ドームから近い3軒")
        self.assertEqual(query, ProximityQuery("東京ドーム", "東京ドーム 日本", limit=3))

    def test_plain_area_and_recent_queries_are_not_proximity(self):
        for text in ("新宿有什麼好吃的拉麵？", "池袋 晚餐", "最近想吃拉麵", "新宿最近有什麼好吃的", "", "附近有什麼吃的", "這裡附近"):
            with self.subTest(text=text):
                self.assertIsNone(extract_proximity_query(text))

    def test_polite_prefix_and_fullwidth_numbers(self):
        query = extract_proximity_query("請問，幫我找離新宿站最近的３間店")
        self.assertEqual(query.landmark_text, "新宿站")
        self.assertEqual(query.limit, 3)
        self.assertIsNone(query.max_km)

    def test_landmark_with_embedded_preposition_is_preserved(self):
        query = extract_proximity_query("請問旧芝離宮恩賜庭園附近的餐廳")
        self.assertEqual(query.landmark_text, "旧芝離宮恩賜庭園")

    def test_both_thresholds_and_limit_survive(self):
        query = extract_proximity_query("新宿附近 800米內步行10分以內的三間店")
        self.assertEqual(query.max_km, 0.8)
        self.assertEqual(query.max_walk_minutes, 10)
        self.assertEqual(query.limit, 3)

    def test_nearby_with_limit_has_no_implicit_radius(self):
        query = extract_proximity_query("新宿附近3間店")
        self.assertEqual(query.limit, 3)
        self.assertIsNone(query.max_km)

    def test_zero_threshold_is_not_dropped(self):
        self.assertEqual(extract_proximity_query("新宿徒歩0分以内").max_walk_minutes, 0)
        self.assertEqual(extract_proximity_query("新宿0m以内").max_km, 0)

    def test_public_models_are_frozen(self):
        query = ProximityQuery("東京", "東京 日本")
        match = ProximityMatch(SHOP, 0.5, 8)
        with self.assertRaises(FrozenInstanceError):
            query.limit = 3
        with self.assertRaises(FrozenInstanceError):
            match.walk_minutes = 10


class LandmarkResolutionTests(unittest.TestCase):
    def test_required_landmarks_resolve_without_geocoding(self):
        names = (
            "東京", "東京駅", "東京車站", "新宿", "新宿駅", "新宿御苑", "渋谷", "澀谷",
            "池袋", "秋葉原", "上野", "浅草", "淺草", "銀座", "新橋", "有楽町", "有樂町",
            "六本木", "恵比寿", "惠比壽", "目黒", "目黑", "品川", "五反田", "東京巨蛋",
            "東京ドーム", "水道橋", "神保町", "飯田橋", "神楽坂", "神樂坂", "市ヶ谷", "市谷",
            "四ツ谷", "四谷", "赤坂", "表参道", "表參道", "原宿", "代官山", "中目黒", "中目黑",
            "下北沢", "下北澤", "吉祥寺", "三鷹", "中野", "高円寺", "高圓寺", "阿佐ヶ谷",
            "阿佐谷", "錦糸町", "新小岩", "押上", "晴空塔", "スカイツリー", "東京鐵塔",
            "東京タワー", "築地", "豊洲", "豐洲", "台場", "お台場", "横浜", "橫濱", "川崎",
            "大宮", "梅田", "大阪", "難波", "なんば", "心斎橋", "心齋橋", "京都", "博多",
            "天神", "名古屋", "札幌",
        )
        geocoder = Mock(side_effect=AssertionError("Offline landmark requested geocoding"))
        for name in names:
            with self.subTest(name=name):
                coords = resolve_landmark_coordinates(name, geocode_fn=geocoder)
                self.assertIsNotNone(coords)
                self.assertTrue(20 <= coords[0] <= 46 and 122 <= coords[1] <= 154.5)
        self.assertGreaterEqual(len(set(OFFLINE_JAPAN_LANDMARKS.values())), 55)
        geocoder.assert_not_called()

    def test_station_suffixes_and_country_are_normalized(self):
        geocoder = Mock(side_effect=AssertionError("Station alias requested geocoding"))
        for name in ("東京", "東京駅", "東京站", "東京車站", "東京 車站 日本", " JR 東京駅 "):
            with self.subTest(name=name):
                self.assertEqual(resolve_landmark_coordinates(name, geocode_fn=geocoder), (35.681236, 139.767125))

    def test_dictionary_keys_use_existing_search_normalization(self):
        for key in OFFLINE_JAPAN_LANDMARKS:
            self.assertEqual(key, normalize_search_text(key))
        self.assertEqual(resolve_landmark_coordinates("ｽｶｲﾂﾘｰ"), (35.710063, 139.810700))

    def test_unknown_landmark_uses_geocoder_and_caches_normalized_name(self):
        name = f"Test landmark {uuid4().hex}"
        geocoder = Mock(return_value=(35.1234, 139.1234))
        self.assertEqual(resolve_landmark_coordinates(name, geocode_fn=geocoder), (35.1234, 139.1234))
        self.assertEqual(resolve_landmark_coordinates(f"  {name.upper()}  ", geocode_fn=geocoder), (35.1234, 139.1234))
        geocoder.assert_called_once_with(name)

    def test_default_geocoder_is_extractor_function(self):
        name = f"default-{uuid4().hex}"
        with patch("extractor.geocode_place_coordinates", return_value=(35.5, 139.5)) as geocoder:
            self.assertEqual(resolve_landmark_coordinates(name), (35.5, 139.5))
        geocoder.assert_called_once_with(name)

    def test_outside_japan_nonfinite_and_malformed_results_are_not_cached(self):
        invalid = ((19.99, 139), (46.01, 139), (35, 121.99), (35, 154.51),
                   (math.nan, 139), (35, math.inf), (True, 139), None, (35,), ("bad", 139))
        for coords in invalid:
            with self.subTest(coords=coords):
                name = f"invalid-{uuid4().hex}"
                geocoder = Mock(side_effect=[coords, (35.2, 139.2)])
                self.assertIsNone(resolve_landmark_coordinates(name, geocode_fn=geocoder))
                self.assertEqual(resolve_landmark_coordinates(name, geocode_fn=geocoder), (35.2, 139.2))
                self.assertEqual(geocoder.call_count, 2)

    def test_japan_bounds_are_inclusive(self):
        for coords in ((20.0, 122.0), (46.0, 154.5)):
            with self.subTest(coords=coords):
                geocoder = Mock(return_value=coords)
                self.assertEqual(resolve_landmark_coordinates(uuid4().hex, geocode_fn=geocoder), coords)

    def test_cache_is_bounded_and_retains_recently_used_entry(self):
        prefix = uuid4().hex
        geocoder = Mock(return_value=(35.4, 139.4))
        for index in range(256):
            resolve_landmark_coordinates(f"{prefix}-{index}", geocode_fn=geocoder)
        resolve_landmark_coordinates(f"{prefix}-0", geocode_fn=geocoder)
        resolve_landmark_coordinates(f"{prefix}-256", geocode_fn=geocoder)
        self.assertEqual(geocoder.call_count, 257)
        resolve_landmark_coordinates(f"{prefix}-0", geocode_fn=geocoder)
        self.assertEqual(geocoder.call_count, 257)
        resolve_landmark_coordinates(f"{prefix}-1", geocode_fn=geocoder)
        self.assertEqual(geocoder.call_count, 258)

    def test_blank_landmark_does_not_geocode(self):
        geocoder = Mock()
        self.assertIsNone(resolve_landmark_coordinates("  ", geocode_fn=geocoder))
        geocoder.assert_not_called()


class ProximityRankingTests(unittest.TestCase):
    def setUp(self):
        self.shops = [
            replace(SHOP, id=3, latitude=35.0061),
            replace(SHOP, id=2, latitude=35.0059),
            replace(SHOP, id=1, latitude=35.005),
            replace(SHOP, id=4, latitude=35.02),
        ]

    def test_haversine_known_distances(self):
        self.assertEqual(haversine_km(35, 139, 35, 139), 0)
        self.assertAlmostEqual(haversine_km(0, 0, 1, 0), 111.1949266, places=6)
        self.assertAlmostEqual(haversine_km(0, 0, 0, 180), 20015.086796, places=5)
        self.assertAlmostEqual(haversine_km(35, 139, 36, 140), haversine_km(36, 140, 35, 139))

    def test_walk_estimate_uses_road_factor_rounding_and_minimum(self):
        for km, minutes in ((0, 1), (0.001, 1), (0.5, 8), (0.64, 10), (0.656, 10), (1.2, 19)):
            with self.subTest(km=km):
                self.assertEqual(estimate_walk_minutes(km), minutes)

    def test_walk_filter_uses_displayed_rounded_minutes(self):
        matches = rank_restaurants_by_proximity(self.shops, 35, 139, max_walk_minutes=10)
        self.assertEqual([match.restaurant.id for match in matches], [1, 2])
        self.assertEqual([match.walk_minutes for match in matches], [9, 10])
        self.assertGreater(matches[-1].distance_km, 0.64)

    def test_radius_and_walk_filters_are_both_applied(self):
        matches = rank_restaurants_by_proximity(self.shops, 35, 139, max_walk_minutes=10, max_km=0.64)
        self.assertEqual([match.restaurant.id for match in matches], [1])

    def test_radius_boundary_is_inclusive(self):
        match = rank_restaurants_by_proximity([self.shops[0]], 35, 139)[0]
        self.assertEqual(len(rank_restaurants_by_proximity([self.shops[0]], 35, 139, max_km=match.distance_km)), 1)
        self.assertEqual(rank_restaurants_by_proximity([self.shops[0]], 35, 139, max_km=match.distance_km - 1e-9), [])

    def test_query_thresholds_match_explicit_thresholds(self):
        query = extract_proximity_query("東京駅 800公尺內徒歩10分以内的2間店")
        self.assertEqual(
            rank_restaurants_by_proximity(self.shops, 35, 139, query=query),
            rank_restaurants_by_proximity(self.shops, 35, 139, max_km=0.8, max_walk_minutes=10, limit=2),
        )

    def test_explicit_arguments_override_query_fields(self):
        query = ProximityQuery("東京", "東京 日本", max_km=0.1, max_walk_minutes=1, limit=1)
        matches = rank_restaurants_by_proximity(self.shops, 35, 139, query=query, max_km=1, max_walk_minutes=20, limit=2)
        self.assertEqual([match.restaurant.id for match in matches], [1, 2])

    def test_nearby_query_applies_default_radius(self):
        query = extract_proximity_query("東京駅の近く")
        matches = rank_restaurants_by_proximity(self.shops, 35, 139, query=query)
        self.assertEqual(query.max_km, DEFAULT_NEARBY_MAX_KM)
        self.assertEqual([match.restaurant.id for match in matches], [1, 2, 3])

    def test_nearest_query_keeps_distant_results_unless_explicitly_capped(self):
        query = extract_proximity_query("離東京駅最近的3間店")
        shops = [replace(SHOP, id=i, latitude=35 + i * 0.02) for i in (4, 2, 3, 1)]
        matches = rank_restaurants_by_proximity(shops, 35, 139, query=query)
        self.assertEqual([match.restaurant.id for match in matches], [1, 2, 3])
        self.assertGreater(matches[0].distance_km, 1.5)
        self.assertEqual(rank_restaurants_by_proximity(shops, 35, 139, query=query, max_km=1.5), [])

    def test_ties_use_id_and_limit_is_applied_after_sorting(self):
        shops = [replace(SHOP, id=i) for i in (8, 2, 4)]
        matches = rank_restaurants_by_proximity(iter(shops), 35, 139, limit=2)
        self.assertEqual([match.restaurant.id for match in matches], [2, 4])

    def test_missing_and_nonfinite_coordinates_are_skipped(self):
        shops = [replace(SHOP, id=i + 2, latitude=lat, longitude=lng)
                 for i, (lat, lng) in enumerate(((None, None), (None, 139), (35, None), (math.nan, 139), (35, math.inf)))]
        matches = rank_restaurants_by_proximity(shops + [SHOP], 35, 139)
        self.assertEqual([match.restaurant.id for match in matches], [1])

    def test_closed_and_relocated_excluded_but_can_be_included(self):
        shops = [replace(SHOP, id=i, tabelog_status=status)
                 for i, status in enumerate(("open", "closed", "relocated", "paused", "unknown"), 1)]
        self.assertEqual([m.restaurant.id for m in rank_restaurants_by_proximity(shops, 35, 139)], [1, 4, 5])
        self.assertEqual([m.restaurant.id for m in rank_restaurants_by_proximity(shops, 35, 139, include_closed=True)], [1, 2, 3, 4, 5])

    def test_zero_limit_and_zero_walk_cap_return_no_matches(self):
        self.assertEqual(rank_restaurants_by_proximity([SHOP], 35, 139, limit=0), [])
        self.assertEqual(rank_restaurants_by_proximity([SHOP], 35, 139, max_walk_minutes=0), [])
        self.assertEqual(len(rank_restaurants_by_proximity([SHOP], 35, 139, max_km=0)), 1)


class BadgeAndMapUrlTests(unittest.TestCase):
    def test_badge_rounds_meters_and_uses_minimum(self):
        for km, distance in ((0, "10m"), (0.004, "10m"), (0.124, "120m"), (0.126, "130m"), (0.999, "1000m")):
            with self.subTest(km=km):
                badge = format_distance_badge(ProximityMatch(SHOP, km, 3))
                self.assertIn(distance, badge)
                self.assertNotIn("km", badge)

    def test_badge_kilometers_and_language(self):
        match = ProximityMatch(SHOP, 1.234, 19)
        self.assertEqual(format_distance_badge(match, landmark_name="東京駅"), "距東京駅約 1.2km（步行約 19 分鐘）")
        self.assertEqual(format_distance_badge(match, landmark_name="東京駅", japanese=True), "東京駅から約1.2km（徒歩約19分）")
        self.assertEqual(format_distance_badge(match, japanese=True), "約1.2km（徒歩約19分）")
        for japanese in (False, True):
            badge = format_distance_badge(match, japanese=japanese)
            self.assertNotIn("ID ", badge)
            self.assertNotIn("??", badge)

    def test_map_url_precedence_and_web_fallback(self):
        self.assertEqual(build_shop_map_url("https://map.example/map", "https://web.example", 42), "https://map.example/map?shop=42")
        self.assertEqual(build_shop_map_url(None, "https://web.example/app/", 42), "https://web.example/app/map?shop=42")
        self.assertEqual(build_shop_map_url("", "http://localhost:8000", 42), "http://localhost:8000/map?shop=42")

    def test_map_url_replaces_shop_preserves_query_and_fragment(self):
        url = build_shop_map_url("https://map.example/map?lang=ja&shop=1&shop=2&empty=#pin", None, 42)
        parsed = urlsplit(url)
        self.assertEqual(parsed.path, "/map")
        self.assertEqual(parse_qs(parsed.query, keep_blank_values=True), {"lang": ["ja"], "shop": ["42"], "empty": [""]})
        self.assertEqual(parsed.fragment, "pin")

    def test_web_fallback_appends_path_before_query_and_fragment(self):
        self.assertEqual(build_shop_map_url(None, "https://web.example/app/?lang=ja#map", 4), "https://web.example/app/map?lang=ja&shop=4#map")

    def test_missing_unsafe_and_malformed_url_configuration(self):
        self.assertIsNone(build_shop_map_url(None, None, 1))
        for url in ("javascript:alert(1)", "//example.com/map", "ftp://example.com/map", "/map", "https://", "https://host:bad/map", "https://host\\evil/map"):
            with self.subTest(url=url):
                self.assertIsNone(build_shop_map_url(url, None, 1))
                self.assertIsNone(build_shop_map_url(None, url, 1))


if __name__ == "__main__":
    unittest.main()
