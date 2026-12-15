"""Public behavior of semantic mention classification and grounded Q&A."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from db import Restaurant, RestaurantComment
from hours_parser import serialize_business_hours
from qa_engine import (
    MentionClassification, build_collection_qa_response, build_compare_response,
    build_shop_qa_response, classify_mention_query, match_saved_restaurants_in_text,
    sanitize_public_qa_text,
)


def shop(shop_id=1, name="麵屋一燈", **changes):
    values = dict(
        id=shop_id, name=name, category="拉麵", area="新宿",
        tabelog_url=f"https://tabelog.com/tokyo/{shop_id}/",
        google_maps_url=f"https://maps.google.com/?q=shop{shop_id}", image_url=None,
        comments="魚介湯頭濃郁", keywords=["拉麵"], tags=[],
        source_channel_id=111111111111111111, source_message_id=222222222222222222,
        created_by="private-author", recommended_by="小林", created_at="2026-12-01",
    )
    values.update(changes)
    return Restaurant(**values)


def completion(data):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)))])


class QAEngineTests(unittest.TestCase):
    def setUp(self):
        self.first = shop()
        self.second = shop(2, "五ノ神水産", comments="海老湯頭", recommended_by="阿明", visit_status="visited")
        self.other = shop(3, "咖哩樹", category="咖哩", area="池袋", keywords=["咖哩"])
        self.restaurants = [self.first, self.second, self.other]

    def assert_no_meta(self, text):
        for forbidden in ("????", "? DB", "??", "我理解成", "從 DB", "候選", "資料庫", "ID ", "\ufffd",
                          "created_by", "source_message_id", "source_channel_id", "private-author",
                          "111111111111111111", "222222222222222222", "@everyone", "@here", "<@", "<#"):
            self.assertNotIn(forbidden, text)
        self.assertLessEqual(len(text), 1900)

    def classify(self, text, **kwargs):
        return classify_mention_query(text, self.restaurants, **kwargs)

    def test_classification_is_frozen_and_defaults_are_empty(self):
        value = MentionClassification("bare_search")
        self.assertEqual((value.matched_shop_ids, value.recommender_name, value.focus_fields), ((), None, ()))
        with self.assertRaises(FrozenInstanceError):
            value.mode = "recommend"

    def test_bare_keyword_searches_remain_searches(self):
        for text in ("拉麵", "新宿", "麵屋一燈", "這是完全不同的搜尋關鍵字", "咖哩", ""):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "bare_search")

    def test_bare_shop_with_attribute_word_in_name_stays_search(self):
        self.assertEqual(classify_mention_query("新宿料理屋", [shop(name="新宿料理屋")]).mode, "bare_search")

    def test_natural_dining_questions_need_no_trigger(self):
        for text in ("新宿有什麼好吃的？", "預算 1500 內的午餐？", "下雨天適合吃什麼？", "宵夜吃什麼好", "新宿で美味しいランチある？", "想吃拉麵"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "recommend")

    def test_unknown_non_dining_question_stays_search(self):
        self.assertEqual(self.classify("明天的作業是什麼？").mode, "bare_search")

    def test_caller_context_flags_can_request_recommendations(self):
        for flag in ("has_proximity", "has_explicit_recommend_trigger", "has_status_or_time_filter"):
            with self.subTest(flag=flag):
                self.assertEqual(self.classify("附近看看", **{flag: True}).mode, "recommend")

    def test_explicit_budget_constraints_route_to_recommend(self):
        for text in ("預算 1500", "1500円以内", "￥1500", "1200 日圓以下", "予算2000"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "recommend")

    def test_explicit_recommendation_words_work_without_caller_flags(self):
        for text in ("推薦晚餐", "推介新宿餐廳", "recommend ramen"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "recommend")

    def test_one_shop_conversational_and_attribute_inquiries(self):
        for suffix in ("？", "評價", "評論", "心得", "怎麼說", "好吃嗎", "誰推", "誰推薦", "幾點", "營業", "週日", "禮拜天", "預算", "多少錢", "價位", "吃過", "去過", "閉店", "還開著", "在哪", "地址", "什麼店", "クチコミ", "評判", "感想", "何時", "予算", "いくら", "誰のおすすめ", "行った", "営業"):
            with self.subTest(suffix=suffix):
                value = self.classify("麵屋一燈" + suffix)
                self.assertEqual((value.mode, value.matched_shop_ids), ("shop_qa", (1,)))

    def test_conversational_shop_question_without_punctuation(self):
        for text in ("麵屋一燈怎樣", "麵屋一燈適合約會嗎", "介紹麵屋一燈", "麵屋一燈について教えて"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "shop_qa")

    def test_focus_fields_are_domain_field_names(self):
        value = self.classify("麵屋一燈評論、預算、營業、誰推、去過、閉店、地址、料理、距離？")
        self.assertEqual(set(value.focus_fields), {"comments", "budget", "hours", "recommender", "visit_status", "tabelog_status", "area", "category", "distance"})

    def test_two_named_shops_compare_without_trigger(self):
        value = self.classify("麵屋一燈跟五ノ神水産差在哪？")
        self.assertEqual((value.mode, value.matched_shop_ids), ("compare", (1, 2)))

    def test_superlative_cohort_comparison_uses_matching_area_and_food(self):
        for text in ("新宿哪家開最晚？", "新宿拉麵最便宜？", "拉麵比較", "新宿で一番遅くまで"):
            with self.subTest(text=text):
                value = self.classify(text)
                self.assertEqual((value.mode, value.matched_shop_ids), ("compare", (1, 2)))

    def test_single_shop_with_comparison_cue_is_compare(self):
        value = self.classify("麵屋一燈比較便宜嗎？")
        self.assertEqual((value.mode, value.matched_shop_ids), ("compare", (1,)))

    def test_single_member_cohort_does_not_claim_a_comparison(self):
        self.assertNotEqual(self.classify("池袋哪家最便宜？").mode, "compare")

    def test_comparison_cohort_is_bounded_to_four(self):
        many = [shop(i, f"麵店{i}") for i in range(1, 9)]
        self.assertEqual(classify_mention_query("新宿比較", many).matched_shop_ids, (1, 2, 3, 4))

    def test_name_matching_uses_normalization_and_deduplicates(self):
        found = match_saved_restaurants_in_text("五の神水産跟五ノ神水産", self.restaurants)
        self.assertEqual([r.id for r in found], [2])
        self.assertEqual(match_saved_restaurants_in_text("ａｂｃ？", [shop(name="ABC")])[0].name, "ABC")

    def test_longest_name_wins_over_overlapping_short_name(self):
        branch = shop(4, "麵屋一燈 新宿店")
        self.assertEqual([r.id for r in match_saved_restaurants_in_text("麵屋一燈 新宿店評價？", [self.first, branch])], [4])

    def test_full_saved_name_remains_matchable_when_another_shop_shares_its_stem(self):
        branch = shop(4, "麵屋一燈 新宿店")
        value = classify_mention_query("麵屋一燈好吃嗎？", [self.first, branch])
        self.assertEqual((value.mode, value.matched_shop_ids), ("shop_qa", (1,)))

    def test_unique_branch_stem_matches_but_ambiguous_stem_does_not(self):
        branch = shop(4, "麵屋一燈 新宿店")
        self.assertEqual([r.id for r in match_saved_restaurants_in_text("麵屋一燈好吃嗎？", [branch])], [4])
        other_branch = shop(5, "麵屋一燈 池袋店", area="池袋")
        self.assertEqual(match_saved_restaurants_in_text("麵屋一燈好吃嗎？", [branch, other_branch]), [])

    def test_location_suffix_without_space_and_single_character_names(self):
        self.assertEqual(match_saved_restaurants_in_text("麵屋一燈預算？", [shop(name="麵屋一燈新宿店")])[0].id, 1)
        self.assertEqual(match_saved_restaurants_in_text("青？", [shop(name="青")]), [])

    def test_spaces_inside_a_shop_name_do_not_create_a_generic_food_alias(self):
        restaurant = shop(name="Pizza Studio", category="披薩", keywords=["pizza"])
        self.assertEqual(match_saved_restaurants_in_text("pizza？", [restaurant]), [])
        self.assertEqual(classify_mention_query("pizza？", [restaurant]).mode, "recommend")

    def test_collection_count_and_recommender_classification(self):
        for text in ("存了幾間", "有幾間", "總共幾間", "幾間已吃過", "幾間口袋名單", "何軒", "誰推薦"):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).mode, "collection_qa")
        for text in ("小林推過哪些店", "小林推薦了什麼", "小林のおすすめ"):
            with self.subTest(text=text):
                value = self.classify(text)
                self.assertEqual((value.mode, value.recommender_name), ("collection_qa", "小林"))

    def test_unknown_recommender_does_not_fall_back_to_everyone(self):
        value = self.classify("小王推過哪些店")
        self.assertEqual((value.mode, value.recommender_name), ("collection_qa", "小王"))
        text = build_collection_qa_response(self.restaurants, value, "小王推過哪些店")
        self.assertIn("0 間", text)
        self.assertNotIn(self.first.name, text)

    def test_caller_vocabulary_recognizes_new_food_and_area(self):
        self.assertEqual(self.classify("中野有什麼？", known_areas=["中野"]).mode, "recommend")
        self.assertEqual(self.classify("想試試烏龍麵？", known_food_terms=["烏龍麵"]).mode, "recommend")

    def test_shop_answer_quotes_comments_and_records_missing_fields(self):
        text = build_shop_qa_response(self.first, "評價、預算、營業時間？", extra_comments=["麵條有嚼勁"])
        for expected in (self.first.name, "魚介湯頭濃郁", "麵條有嚼勁", "預算尚未記錄", "營業時間尚未記錄", "小林"):
            self.assertIn(expected, text)
        self.assert_no_meta(text)

    def test_placeholder_only_comments_have_honest_missing_comment_text(self):
        for placeholder in ("僅保存了基本餐廳資訊，無評論內容。", "僅儲存了基本餐廳資訊，目前沒有評論。", "已保存基本資訊，尚無評論內容。", "只收錄基本店家資料。", "此店尚未有評論內容。", "目前沒有評論。", "暫無留言。", "舊文字???無法辨識"):
            with self.subTest(placeholder=placeholder):
                text = build_shop_qa_response(replace(self.first, comments=placeholder), "評論？")
                self.assertIn("目前還沒有朋友留下文字評論", text)
                self.assertNotIn(placeholder, text)
                self.assert_no_meta(text)

    def test_legacy_author_headers_and_private_metadata_are_redacted(self):
        restaurant = replace(self.first, comments="魚介湯頭\n追加評論（hidden-author）：\n麵條有嚼勁\ncreated_by=another-secret\nsource_message_id=333333333333333333\nsource_channel_id=444444444444444444")
        comment = RestaurantComment(1, 1, "香氣足", "private-comment-author", "2026-12-01", 555555555555555555)
        text = build_shop_qa_response(restaurant, "評論？", extra_comments=[comment.comment, "private-author <@123> 魚介湯頭"])
        for private in ("hidden-author", "another-secret", "333333333333333333", "444444444444444444", "private-comment-author", "555555555555555555"):
            self.assertNotIn(private, text)
        self.assertIn("香氣足", text)
        self.assertIn("麵條有嚼勁", text)
        self.assert_no_meta(text)

    def test_sanitizer_removes_mentions_meta_and_id_prefix_variants(self):
        text = sanitize_public_qa_text("@everyone @here <@123> <@!123> <@&123> <#123>\nID 12｜魚介湯頭\nid：12 香氣足\n我理解成從 DB候選資料庫\n????\n? DB\n??\n\ufffd")
        self.assertIn("魚介湯頭", text)
        self.assertIn("香氣足", text)
        self.assert_no_meta(text)

    def test_sanitizer_trims_without_leaving_a_partial_link(self):
        text = sanitize_public_qa_text("魚介湯頭\n" + "好吃" * 1100 + "\n[Google Maps](https://example.com/)")
        self.assertTrue(text.endswith("…"))
        self.assert_no_meta(text)

    def test_recorded_budgets_include_numeric_bounds_and_zero(self):
        restaurant = replace(self.first, lunch_budget_min=0, lunch_budget_max=1500, dinner_budget_text="2000–3000円")
        text = build_shop_qa_response(restaurant, "預算？")
        self.assertIn("0–1500円", text)
        self.assertIn("2000–3000円", text)
        self.assertNotIn("預算尚未記錄", text)

    def test_private_numeric_identifiers_cannot_change_recorded_prices(self):
        restaurant = replace(self.first, name="麵店1", source_channel_id=1, source_message_id=50, lunch_budget_text="1500円", created_by="a", comments="ramen")
        text = build_shop_qa_response(restaurant, "預算？")
        self.assertIn("1500円", text)
        self.assertIn("ramen", text)
        self.assertIn("麵店1", text)
        self.assertNotIn("午餐 00円", text)

    def test_all_three_links_and_distance_are_present(self):
        text = build_shop_qa_response(self.first, "評論？", shop_map_url="https://example.com/map?shop=1", distance_badge="步行 500m")
        self.assertIn(f"[食べログ]({self.first.tabelog_url})", text)
        self.assertIn(f"[Google Maps]({self.first.google_maps_url})", text)
        self.assertIn("[食事地圖](<https://example.com/map?shop=1>)", text)
        self.assertIn("步行 500m", text)
        self.assert_no_meta(text)

    def test_unsafe_links_are_omitted(self):
        text = build_shop_qa_response(replace(self.first, tabelog_url="javascript:alert(1)", google_maps_url=None), "？", shop_map_url="data:text/html,bad")
        self.assertNotIn("javascript", text)
        self.assertNotIn("data:", text)
        self.assertNotIn("](", text)

    def test_sunday_and_explicit_open_now_are_grounded_in_hours_parser(self):
        restaurant = replace(self.first, business_hours_text="毎日 11:00–22:00", business_hours_json=serialize_business_hours("毎日 11:00–22:00"))
        text = build_shop_qa_response(restaurant, "週日、現在營業嗎？", now=datetime(2026, 12, 13, 12, 0))
        self.assertIn("週日有營業時段", text)
        self.assertIn("查詢時間在營業時段內", text)
        text = build_shop_qa_response(restaurant, "現在營業嗎？")
        self.assertIn("目前是否營業尚未確認", text)

    def test_structured_hours_are_available_even_without_legacy_text(self):
        restaurant = replace(self.first, business_hours_json=serialize_business_hours("日曜 11:00–22:00"))
        text = build_shop_qa_response(restaurant, "週日幾點？")
        self.assertIn("11:00–22:00", text)
        self.assertIn("週日有營業時段", text)
        self.assertNotIn("營業時間尚未記錄", text)

    def test_closed_status_overrides_open_hours_at_requested_time(self):
        restaurant = replace(self.first, business_hours_text="24時間営業", tabelog_status="closed")
        text = build_shop_qa_response(restaurant, "週日現在還開著？", now=datetime(2026, 12, 13, 12, 0))
        self.assertIn("已閉店", text)
        self.assertIn("查詢時間未營業", text)
        self.assertIn("週日未營業", text)

    def test_japanese_shop_answer_and_missing_fields(self):
        text = build_shop_qa_response(replace(self.first, comments=""), "口コミと予算？", japanese=True, shop_map_url="https://example.com/map")
        for expected in ("友人の文章コメントはまだありません", "予算は未記録", "営業時間は未記録", "[地図で見る](<https://example.com/map>)"):
            self.assertIn(expected, text)
        self.assertNotIn("預算尚未記錄", text)
        self.assert_no_meta(text)

    def test_compare_preserves_each_shops_prices_and_comments(self):
        first = replace(self.first, lunch_budget_text="1000円", business_hours_text="11:00–20:00")
        second = replace(self.second, lunch_budget_text="1500円", business_hours_text="11:00–23:00")
        text = build_compare_response([first, second], "哪間比較便宜、開最晚？", comments_by_id={2: ["海老香氣明顯"]}, shop_map_url_fn=lambda key: f"https://example.com/map/{key}")
        for expected in (first.name, second.name, "1000円", "1500円", "20:00", "23:00", "海老香氣明顯", "https://example.com/map/2"):
            self.assertIn(expected, text)
        self.assert_no_meta(text)

    def test_compare_does_not_invent_winner_when_prices_and_hours_missing(self):
        text = build_compare_response([self.first, self.second], "哪間最便宜、氣氛浪漫？")
        self.assertEqual(text.count("預算尚未記錄"), 2)
        self.assertEqual(text.count("營業時間尚未記錄"), 2)
        self.assertNotIn("浪漫", text)
        self.assert_no_meta(text)

    def test_japanese_and_empty_comparisons(self):
        text = build_compare_response([self.first, self.second], "どっち？", japanese=True)
        self.assertIn("予算は未記録", text)
        self.assertIn(self.second.name, text)
        self.assertIn("比較できるお店", build_compare_response([], "どっち？", japanese=True))

    def test_collection_counts_unique_records_and_visit_filters(self):
        value = self.classify("幾間已吃過")
        text = build_collection_qa_response([*self.restaurants, self.first], value, "幾間已吃過")
        self.assertIn("1 間", text)
        self.assertIn(self.second.name, text)
        self.assertNotIn(self.first.name, text)
        text = build_collection_qa_response(self.restaurants, value, "幾間口袋名單")
        self.assertIn("2 間", text)

    def test_collection_recommender_lookup_and_japanese_links(self):
        value = self.classify("小林のおすすめ")
        text = build_collection_qa_response(self.restaurants, value, "小林のおすすめ", japanese=True, shop_map_url_fn=lambda _: "https://example.com/map")
        self.assertIn("2軒", text)
        self.assertIn(self.first.name, text)
        self.assertIn(self.other.name, text)
        self.assertNotIn(self.second.name, text)
        self.assertIn("[地図で見る](<https://example.com/map>)", text)
        self.assert_no_meta(text)

    def test_collection_closed_status_filter(self):
        text = build_collection_qa_response([self.first, replace(self.second, tabelog_status="closed")], MentionClassification("collection_qa"), "有幾間閉店？")
        self.assertIn("1 間", text)
        self.assertIn(self.second.name, text)
        self.assertNotIn(self.first.name, text)

    def test_ai_failure_is_exact_deterministic_fallback(self):
        expected = build_shop_qa_response(self.first, "評價？")
        with patch("qa_engine.create_chat_completion", side_effect=RuntimeError("offline")) as api:
            self.assertEqual(build_shop_qa_response(self.first, "評價？", openai_client=object()), expected)
        api.assert_called_once()

    def test_ai_invented_price_atmosphere_and_invalid_json_are_rejected(self):
        expected = build_compare_response([self.first, self.second], "比較？")
        for bad in ({"answer": "便宜只要500円而且氣氛浪漫"}, {"order": [0], "reason": "安靜"}, {"order": [True]}, {"order": [999]}, [], None):
            with self.subTest(bad=bad), patch("qa_engine.create_chat_completion", return_value=completion(bad)) as api:
                text = build_compare_response([self.first, self.second], "比較？", openai_client=object())
                self.assertEqual(text, expected)
                self.assert_no_meta(text)
                api.assert_called_once()

    def test_ai_receives_only_public_factual_strings_and_can_reorder_them(self):
        def order_response(*args, **kwargs):
            payload = json.loads(kwargs["messages"][1]["content"])
            self.assertTrue(all(isinstance(item, str) for item in payload["facts"]))
            self.assert_no_meta(json.dumps(payload, ensure_ascii=False))
            return completion({"order": list(reversed(range(len(payload["facts"]))))})
        original = build_shop_qa_response(self.first, "評價？")
        with patch("qa_engine.create_chat_completion", side_effect=order_response) as api:
            text = build_shop_qa_response(self.first, "評價？", openai_client=object(), model="test-model")
        self.assertEqual(set(text.splitlines()), set(original.splitlines()))
        self.assertNotEqual(text, original)
        self.assertEqual(api.call_args.kwargs["model"], "test-model")
        api.assert_called_once()

    def test_ai_is_not_called_when_client_is_absent(self):
        with patch("qa_engine.create_chat_completion") as api:
            build_shop_qa_response(self.first, "？")
            build_compare_response(self.restaurants, "比較？")
        api.assert_not_called()

    def test_large_outputs_are_bounded_in_all_builders(self):
        many = [shop(i, f"麵屋{i}", comments="湯頭濃郁" * 200) for i in range(1, 12)]
        for text in (build_shop_qa_response(many[0], "評論？"), build_compare_response(many, "比較？"), build_collection_qa_response(many, MentionClassification("collection_qa"), "總共幾間")):
            self.assert_no_meta(text)


if __name__ == "__main__":
    unittest.main()
