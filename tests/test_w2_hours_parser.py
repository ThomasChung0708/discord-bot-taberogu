"""Unit tests for hours_parser structured parsing and Asia/Tokyo open-now evaluation."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest

from hours_parser import (
    TOKYO_TZ,
    deserialize_business_hours,
    is_open_at,
    is_open_on_sunday,
    is_open_on_weekday,
    parse_business_hours,
    serialize_business_hours,
)


class HoursParserTests(unittest.TestCase):
    def test_fullwidth_digits_and_multi_shift_with_lo_stripping(self):
        raw = (
            "１１：３０～１４：３０（L.O. １４：００）\n"
            "１７：３０〜２２：００（料理L.O. ２１：００ ドリンクL.O. ２１：３０）"
        )
        parsed = parse_business_hours(raw)

        self.assertEqual(parsed["schema_version"], 1)
        self.assertTrue(parsed["has_hours"])
        self.assertEqual(parsed["closed_weekdays"], [])
        for day in range(7):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])

        # Closing time remains 14:30 / 22:00 (not L.O. 14:00 / 21:00)
        self.assertTrue(is_open_at(parsed, datetime(2026, 6, 1, 14, 15, tzinfo=TOKYO_TZ)))
        self.assertFalse(is_open_at(parsed, datetime(2026, 6, 1, 14, 30, tzinfo=TOKYO_TZ)))
        self.assertTrue(is_open_at(parsed, datetime(2026, 6, 1, 21, 45, tzinfo=TOKYO_TZ)))

    def test_inline_and_parenthesized_lo_preserves_outer_close_time(self):
        self.assertEqual(
            parse_business_hours("17:00 - 23:00 (L.O. 22:30)")["weekdays"]["0"],
            [[1020, 1380]],
        )
        self.assertEqual(
            parse_business_hours(
                "11:30-14:30 L.O.14:00 / 17:30-22:30 L.O.22:00"
            )["weekdays"]["0"],
            [[690, 870], [1050, 1350]],
        )

    def test_japanese_weekday_ranges_lists_and_brackets(self):
        raw = (
            "[月〜土]\n"
            "11:30 - 14:30\n"
            "17:30 - 22:00"
        )
        parsed = parse_business_hours(raw)
        for day in range(6):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])
        self.assertEqual(parsed["weekdays"]["6"], [])
        self.assertFalse(is_open_on_sunday(parsed))
        self.assertTrue(is_open_on_weekday(parsed, 0))

        listed = parse_business_hours("月・火・木・金 11:00～20:00\n土・日・祝 12:00～21:00")
        for day in (0, 1, 3, 4):
            self.assertEqual(listed["weekdays"][str(day)], [[660, 1200]])
        self.assertEqual(listed["weekdays"]["2"], [])
        for day in (5, 6):
            self.assertEqual(listed["weekdays"][str(day)], [[720, 1260]])
        self.assertFalse(is_open_on_weekday(listed, 2))
        self.assertTrue(is_open_on_sunday(listed))

        combo = parse_business_hours("月・水～日 10:00-19:00")
        for day in (0, 2, 3, 4, 5, 6):
            self.assertEqual(combo["weekdays"][str(day)], [[600, 1140]])
        self.assertEqual(combo["weekdays"]["1"], [])

    def test_split_weekday_and_weekend_schedules(self):
        raw = "平日 11:30-14:30 17:30-22:00\n土日祝 11:30-22:00"
        parsed = parse_business_hours(raw)

        for day in range(5):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])
        for day in (5, 6):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 1320]])

        # Same-line split schedule with 週末
        inline = parse_business_hours("平日 11:00-15:00 / 週末 12:00-21:00")
        self.assertEqual(inline["weekdays"]["0"], [[660, 900]])
        self.assertEqual(inline["weekdays"]["5"], [[720, 1260]])
        self.assertEqual(inline["weekdays"]["6"], [[720, 1260]])

    def test_chinese_weekday_expressions_and_daily_markers(self):
        raw = "週一至週五 11:30-14:30\n週二～週日 17:30-22:00"
        parsed = parse_business_hours(raw)
        self.assertEqual(parsed["weekdays"]["0"], [[690, 870]])
        for day in (1, 2, 3, 4):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])
        for day in (5, 6):
            self.assertEqual(parsed["weekdays"][str(day)], [[1050, 1320]])

        sparse = parse_business_hours("星期一、三、五 18:00-23:00")
        for day in (0, 2, 4):
            self.assertEqual(sparse["weekdays"][str(day)], [[1080, 1380]])
        for day in (1, 3, 5, 6):
            self.assertEqual(sparse["weekdays"][str(day)], [])

        for label in ("每日 09:00-21:00", "毎日 09:00-21:00"):
            daily = parse_business_hours(label)
            for day in range(7):
                self.assertEqual(daily["weekdays"][str(day)], [[540, 1260]])

    def test_overnight_span_formats(self):
        cases = [
            ("18:00～翌2:00", [1080, 1560]),
            ("18:00～翌02:00", [1080, 1560]),
            ("17:00～26:00", [1020, 1560]),
            ("19:00-03:00", [1140, 1620]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                parsed = parse_business_hours(text)
                self.assertTrue(parsed["has_hours"])
                self.assertEqual(parsed["weekdays"]["0"], [expected])

    def test_overnight_spillover_into_closed_sunday_and_monday_wrap(self):
        raw = "月～土 18:00～翌2:00\n定休日：日曜日"
        parsed = parse_business_hours(raw)

        self.assertEqual(parsed["closed_weekdays"], [6])
        self.assertEqual(parsed["weekdays"]["6"], [])
        self.assertFalse(is_open_on_sunday(parsed))

        # 2026-06-07 is a Sunday; 01:00 JST is within Saturday's 18:00-26:00 span
        sun_0100 = datetime(2026, 6, 7, 1, 0, tzinfo=TOKYO_TZ)
        sun_0200 = datetime(2026, 6, 7, 2, 0, tzinfo=TOKYO_TZ)
        sun_1200 = datetime(2026, 6, 7, 12, 0, tzinfo=TOKYO_TZ)
        self.assertTrue(is_open_at(parsed, sun_0100))
        self.assertFalse(is_open_at(parsed, sun_0200))
        self.assertFalse(is_open_at(parsed, sun_1200))

        # Verify Sunday -> Monday wrap-around (prev_weekday = 6 when weekday = 0)
        sun_night = parse_business_hours("日 19:00-03:00")
        mon_0130 = datetime(2026, 6, 8, 1, 30, tzinfo=TOKYO_TZ)
        mon_0300 = datetime(2026, 6, 8, 3, 0, tzinfo=TOKYO_TZ)
        self.assertTrue(is_open_at(sun_night, mon_0130))
        self.assertFalse(is_open_at(sun_night, mon_0300))

    def test_closed_day_markers_and_ordinal_holiday(self):
        wed = parse_business_hours("11:30-22:00\n定休日：水曜日")
        self.assertEqual(wed["closed_weekdays"], [2])
        self.assertEqual(wed["weekdays"]["2"], [])
        self.assertFalse(is_open_on_weekday(wed, 2))
        self.assertTrue(is_open_on_weekday(wed, 3))

        sun_hol = parse_business_hours("定休日: 日曜・祝日")
        self.assertEqual(sun_hol["closed_weekdays"], [6])
        self.assertFalse(sun_hol["has_hours"])
        self.assertFalse(is_open_on_sunday(sun_hol))
        self.assertIsNone(is_open_on_weekday(sun_hol, 0))
        self.assertIsNone(is_open_at(sun_hol, datetime(2026, 6, 7, 12, 0, tzinfo=TOKYO_TZ)))

        sun_suffix = parse_business_hours("11:00-21:00 日曜定休")
        self.assertEqual(sun_suffix["closed_weekdays"], [6])
        self.assertFalse(is_open_on_sunday(sun_suffix))

        wed_thu = parse_business_hours("11:00-21:00 水・木定休")
        self.assertEqual(wed_thu["closed_weekdays"], [2, 3])
        self.assertEqual(wed_thu["weekdays"]["2"], [])
        self.assertEqual(wed_thu["weekdays"]["3"], [])
        self.assertTrue(is_open_on_weekday(wed_thu, 4))

        # 月曜 is weekly closed; 第2火曜 is monthly ordinal and must not mark every Tuesday closed
        ordinal = parse_business_hours("11:00-21:00\n月曜・第2火曜定休")
        self.assertEqual(ordinal["closed_weekdays"], [0])
        self.assertFalse(is_open_on_weekday(ordinal, 0))
        self.assertTrue(is_open_on_weekday(ordinal, 1))

    def test_no_holiday_sunday_open_hint_24h_and_irregular_holiday(self):
        no_hol = parse_business_hours("11:00-22:00 年中無休")
        self.assertEqual(no_hol["closed_weekdays"], [])
        self.assertTrue(no_hol["has_hours"])
        self.assertTrue(is_open_on_sunday(no_hol))

        sun_hint = parse_business_hours("11:00-21:00 日曜営業")
        self.assertTrue(sun_hint["sunday_open_hint"])
        self.assertEqual(sun_hint["closed_weekdays"], [])
        self.assertEqual(sun_hint["weekdays"]["6"], [[660, 1260]])
        self.assertTrue(is_open_on_sunday(sun_hint))

        # Explicit 定休日 overrides 日曜営業
        override = parse_business_hours("11:00-21:00 日曜営業\n定休日：日曜日")
        self.assertEqual(override["closed_weekdays"], [6])
        self.assertFalse(is_open_on_sunday(override))

        full24 = parse_business_hours("24時間営業")
        self.assertTrue(full24["has_hours"])
        for day in range(7):
            self.assertEqual(full24["weekdays"][str(day)], [[0, 1440]])
        self.assertTrue(is_open_at(full24, datetime(2026, 6, 1, 0, 0, tzinfo=TOKYO_TZ)))
        self.assertTrue(is_open_at(full24, datetime(2026, 6, 1, 23, 59, tzinfo=TOKYO_TZ)))

        irregular = parse_business_hours("11:30-20:00 不定休")
        self.assertTrue(irregular["irregular_holiday"])
        self.assertTrue(irregular["has_hours"])

    def test_timezone_conversion_naive_datetime_and_exact_boundaries(self):
        raw = "11:30 - 14:30"
        # Naive datetime is treated as Asia/Tokyo
        self.assertFalse(is_open_at(raw, datetime(2026, 6, 1, 11, 29)))
        self.assertTrue(is_open_at(raw, datetime(2026, 6, 1, 11, 30)))
        self.assertTrue(is_open_at(raw, datetime(2026, 6, 1, 14, 29)))
        self.assertFalse(is_open_at(raw, datetime(2026, 6, 1, 14, 30)))

        # UTC 02:30 == JST 11:30 (open boundary); UTC 05:30 == JST 14:30 (close boundary)
        self.assertTrue(is_open_at(raw, datetime(2026, 6, 1, 2, 30, tzinfo=timezone.utc)))
        self.assertFalse(is_open_at(raw, datetime(2026, 6, 1, 5, 30, tzinfo=timezone.utc)))

        # Default dt=None evaluates without raising
        self.assertIn(is_open_at("24時間営業"), (True,))

    def test_unparseable_empty_and_boilerplate_return_none(self):
        samples = [
            None,
            "",
            "   \n  ",
            "営業時間・定休日は変更となる場合がございます",
            "不定休（SNSでご確認ください）",
            "完全予約制・お問い合わせください",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                parsed = parse_business_hours(sample)
                self.assertFalse(parsed["has_hours"])
                self.assertEqual(parsed["closed_weekdays"], [])
                self.assertIsNone(serialize_business_hours(sample))
                self.assertIsNone(is_open_at(sample, datetime(2026, 6, 1, 12, 0, tzinfo=TOKYO_TZ)))
                self.assertIsNone(is_open_on_weekday(sample, 0))
                self.assertIsNone(is_open_on_sunday(sample))

        self.assertTrue(parse_business_hours("不定休（SNSでご確認ください）")["irregular_holiday"])

    def test_serialize_and_deserialize_round_trip_and_corrupt_fallback(self):
        raw = "月～金 11:30-14:30 / 17:30-22:00\n定休日：水曜日"
        serialized = serialize_business_hours(raw)
        self.assertIsNotNone(serialized)
        assert serialized is not None
        # Compact JSON without unnecessary whitespace
        self.assertNotIn(": ", serialized)
        self.assertNotIn(", ", serialized)

        restored = deserialize_business_hours(serialized)
        self.assertEqual(restored, parse_business_hours(raw))

        # Closed-day-only strings still serialize because they carry structured closed rules
        closed_only_json = serialize_business_hours("定休日：水曜日")
        self.assertIsNotNone(closed_only_json)
        self.assertEqual(deserialize_business_hours(closed_only_json)["closed_weekdays"], [2])

        # Corrupt JSON, wrong schema version, and None safely fall back to fallback_text
        for bad in (None, "", "{corrupt", "[]", json.dumps({"schema_version": 99})):
            with self.subTest(bad=bad):
                recovered = deserialize_business_hours(bad, fallback_text="11:00-20:00")
                self.assertTrue(recovered["has_hours"])
                self.assertEqual(recovered["weekdays"]["0"], [[660, 1200]])

        # Corrupt JSON with no fallback returns safe empty schedule without raising
        empty = deserialize_business_hours("{bad json")
        self.assertFalse(empty["has_hours"])
        self.assertEqual(empty["closed_weekdays"], [])

    def test_evaluators_accept_dict_json_string_and_raw_text_seamlessly(self):
        raw = "火～日 12:00-21:00\n月曜定休"
        parsed = parse_business_hours(raw)
        serialized = serialize_business_hours(raw)
        tue_noon = datetime(2026, 6, 2, 12, 0, tzinfo=TOKYO_TZ)
        mon_noon = datetime(2026, 6, 1, 12, 0, tzinfo=TOKYO_TZ)

        for value in (parsed, serialized, raw):
            with self.subTest(input_type=type(value).__name__):
                self.assertTrue(is_open_at(value, tue_noon))
                self.assertFalse(is_open_at(value, mon_noon))
                self.assertFalse(is_open_on_weekday(value, 0))
                self.assertTrue(is_open_on_sunday(value))

    def test_modern_tabelog_multiline_tables_and_holiday_only_block(self):
        tabelog_v1 = (
            "月・火・木・金\n"
            "11:30 - 14:30\n"
            "L.O. 14:00\n"
            "17:30 - 22:00\n"
            "L.O. 料理21:00 ドリンク21:30\n"
            "土・日\n"
            "11:30 - 21:00\n"
            "祝日\n"
            "12:00 - 18:00\n"
            "水\n"
            "定休日"
        )
        parsed = parse_business_hours(tabelog_v1)
        for day in (0, 1, 3, 4):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])
        for day in (5, 6):
            # 祝日 block must not overwrite or leak into 土・日
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 1260]])
        self.assertEqual(parsed["weekdays"]["2"], [])
        self.assertEqual(parsed["closed_weekdays"], [2])

        # Label-then-value multiline closed section
        tabelog_v2 = "営業時間\n11:00 - 21:00\n定休日\n火曜日"
        parsed_v2 = parse_business_hours(tabelog_v2)
        self.assertEqual(parsed_v2["closed_weekdays"], [1])
        self.assertEqual(parsed_v2["weekdays"]["1"], [])
        self.assertEqual(parsed_v2["weekdays"]["0"], [[660, 1260]])

    def test_parenthesized_closed_day_and_shift_labels(self):
        raw = "(定休日：水曜日) 月～土 ランチ 11:30-14:30 / ディナー 17:30-22:00"
        parsed = parse_business_hours(raw)
        self.assertEqual(parsed["closed_weekdays"], [2])
        self.assertEqual(parsed["weekdays"]["2"], [])
        for day in (0, 1, 3, 4, 5):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1050, 1320]])
        self.assertEqual(parsed["weekdays"]["6"], [])

    def test_wrap_around_weekday_range_and_conditional_closed_note(self):
        raw = "金～月 18:00-23:00\n定休日：水曜日（祝日の場合は営業）"
        parsed = parse_business_hours(raw)
        for day in (4, 5, 6, 0):
            self.assertEqual(parsed["weekdays"][str(day)], [[1080, 1380]])
        for day in (1, 2, 3):
            self.assertEqual(parsed["weekdays"][str(day)], [])
        self.assertEqual(parsed["closed_weekdays"], [2])

    def test_kanji_hours_prolonged_dash_and_katakana_safety(self):
        raw = "月ー金 11時30分～14時30分 / ディナー 17時ー22時 (ラストオーダー 21:30)"
        parsed = parse_business_hours(raw)
        for day in range(5):
            self.assertEqual(parsed["weekdays"][str(day)], [[690, 870], [1020, 1320]])
        for day in (5, 6):
            self.assertEqual(parsed["weekdays"][str(day)], [])

    def test_invalid_weekday_raises_value_error(self):
        for bad_day in (-1, 7, True, "0"):
            with self.subTest(bad_day=bad_day):
                with self.assertRaises(ValueError):
                    is_open_on_weekday("11:00-21:00", bad_day)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
