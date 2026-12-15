"""Fast-path eligibility and compatibility with the existing local parser."""

import asyncio
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import FrozenInstanceError
import importlib
import os
from pathlib import Path
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from intent_fastpath import evaluate_intent_fastpath, extract_local_scene_terms


class FastPathTests(unittest.TestCase):
    def assert_skip(self, request, intent, **kwargs):
        decision = evaluate_intent_fastpath(request, intent, **kwargs)
        self.assertTrue(decision.skip_ai_intent, decision)
        self.assertEqual(decision.reason, "fully_parsed_locally")
        self.assertEqual(decision.residual_text, "")
        return decision

    def assert_infer(self, request, intent, reason, **kwargs):
        decision = evaluate_intent_fastpath(request, intent, **kwargs)
        self.assertFalse(decision.skip_ai_intent, decision)
        self.assertEqual(decision.reason, reason)
        if reason == "unparsed_residual_tokens":
            self.assertTrue(decision.residual_text)
        return decision

    def test_simple_chinese_request(self):
        self.assert_skip("新宿 拉麵", {"area_terms": ["新宿"], "food_terms": ["拉麵"]})

    def test_chinese_question(self):
        self.assert_skip("新宿有什麼好吃的拉麵？", {"area_terms": ["新宿"], "food_terms": ["拉麵"]})

    def test_numeric_budget_and_new_meal_scene(self):
        decision = self.assert_skip("預算 1500 內的午餐", {"budget": 1500})
        self.assertEqual(decision.enriched_intent["scene_terms"], ["午餐"])

    def test_station_walking_distance(self):
        self.assert_skip("秋葉原站 走路 10 分鐘內的拉麵", {"food_terms": ["拉麵"]},
                         proximity_landmark="秋葉原")

    def test_excluded_food(self):
        self.assert_skip("池袋 不要拉麵 想吃披薩", {
            "area_terms": ["池袋"], "exclude_terms": ["拉麵"], "food_terms": ["披薩"],
        })

    def test_japanese_sunday_cafe(self):
        self.assert_skip("渋谷で日曜営業のカフェおすすめ", {
            "area_terms": ["渋谷"], "food_terms": ["カフェ"], "open_sunday": True,
        })

    def test_chinese_sunday_and_visited(self):
        self.assert_skip("新宿 週日有開 已吃過", {
            "area_terms": ["新宿"], "open_sunday": True, "visit_status": "visited",
        })

    def test_previous_exchange_always_wins(self):
        for previous in ({}, {"user_request": "池袋", "parsed_constraints": {"area_terms": ["池袋"]}}):
            for request, intent in (("新宿 拉麵", {"area_terms": ["新宿"], "food_terms": ["拉麵"]}), ("", {})):
                with self.subTest(previous=previous, request=request):
                    self.assert_infer(request, intent, "has_previous_exchange", previous_exchange=previous)

    def test_empty_request_even_with_stale_constraints(self):
        self.assert_infer(" \n\t", {"food_terms": ["拉麵"]}, "no_local_constraints")

    def test_vague_requests_and_expansion_only_are_not_constraints(self):
        for request in ("推薦", "吃什麼好", ""):
            with self.subTest(request=request):
                self.assert_infer(request, {"expanded_terms": [request], "open_now": False,
                                            "open_sunday": False, "budget": None}, "no_local_constraints")

    def test_scene_only_with_memory(self):
        self.assert_infer("午餐", {}, "scene_only_with_memory", memory_context="上次想吃池袋拉麵")
        self.assert_infer("午餐", {}, "scene_only_with_memory", memory_context=" ")

    def test_scene_without_memory_is_independent(self):
        self.assert_skip("ランチおすすめ", {})

    def test_food_and_scene_can_skip_with_memory(self):
        self.assert_skip("午餐 拉麵", {"food_terms": ["拉麵"]}, memory_context="上次吃披薩")

    def test_drinking_slang_survives_expanded_terms(self):
        self.assert_infer("人在橫濱 想要喝到吐", {
            "area_terms": ["橫濱"], "food_terms": ["居酒屋"], "scene_terms": ["喝酒", "聚餐"],
            "expanded_terms": ["人在橫濱", "想要喝到吐", "酒", "飲み", "居酒屋"],
        }, "unparsed_residual_tokens")

    def test_emotional_food_request(self):
        self.assert_infer("失戀想吃療癒系的店", {"scene_terms": ["午餐"],
                          "expanded_terms": ["失戀想吃療癒系的店"]}, "unparsed_residual_tokens")

    def test_elderly_group_request(self):
        self.assert_infer("帶長輩聚餐有什麼適合的？", {}, "unparsed_residual_tokens")

    def test_other_implicit_requests_remain_unparsed(self):
        for request in ("心情不好想吃療癒系食物", "第一次帶日本朋友吃什麼好", "想找安靜適合聊天的"):
            with self.subTest(request=request):
                self.assert_infer(request, {"food_terms": ["拉麵"], "expanded_terms": [request]},
                                  "unparsed_residual_tokens")

    def test_chinese_and_japanese_scene_aliases(self):
        aliases = {
            "午餐": ("午餐", "中午", "ランチ", "昼食"),
            "晚餐": ("晚餐", "晚上", "傍晚", "ディナー", "夜ご飯", "夕食"),
            "宵夜": ("宵夜", "深夜", "夜食"),
            "早餐": ("早餐", "早上", "モーニング", "朝食"),
            "下午茶": ("下午茶", "アフタヌーンティー", "カフェタイム"),
            "約會": ("約會", "デート"),
            "聚餐": ("聚餐", "飲み会", "宴会"),
            "一人": ("一個人", "一人", "ひとり"),
        }
        for expected, terms in aliases.items():
            for term in terms:
                with self.subTest(term=term):
                    self.assertEqual(extract_local_scene_terms(term), [expected])
                    self.assert_skip(term, {})

    def test_scene_extraction_is_deterministic_and_deduplicated(self):
        self.assertEqual(extract_local_scene_terms("昼食 午餐 ランチ 約會 デート"), ["午餐", "約會"])
        self.assertEqual(extract_local_scene_terms("推薦"), [])

    def test_defensive_copy_and_scene_merge(self):
        original = {"scene_terms": ["午餐", "安靜"], "food_terms": ["拉麵"],
                    "metadata": {"labels": ["original"]}}
        saved = deepcopy(original)
        decision = self.assert_skip("中午 拉麵", MappingProxyType(original))
        self.assertEqual(decision.enriched_intent["scene_terms"], ["午餐", "安靜"])
        decision.enriched_intent["scene_terms"].append("晚餐")
        decision.enriched_intent["food_terms"].append("披薩")
        decision.enriched_intent["metadata"]["labels"].append("changed")
        self.assertEqual(original, saved)
        with self.assertRaises(FrozenInstanceError):
            decision.reason = "changed"

    def test_new_scene_preserves_existing_order(self):
        decision = self.assert_skip("午餐", {"scene_terms": ["安靜"]})
        self.assertEqual(decision.enriched_intent["scene_terms"], ["安靜", "午餐"])

    def test_longest_tokens_first_and_literal_regex_entities(self):
        self.assert_skip("新宿三丁目 拉麵", {"area_terms": ["新宿", "新宿三丁目"], "food_terms": ["拉麵"]})
        self.assert_skip("A+B (Cafe) 推薦", {"food_terms": ["A+B (Cafe)"]})

    def test_japanese_particles_do_not_corrupt_unrecognized_words(self):
        decision = self.assert_infer("新宿 カフェ でのんびり", {
            "area_terms": ["新宿"], "food_terms": ["カフェ"],
        }, "unparsed_residual_tokens")
        self.assertIn("でのんびり", decision.residual_text)

    def test_station_suffix_variants_and_counts(self):
        for station in ("秋葉原", "秋葉原站", "秋葉原車站", "秋葉原駅"):
            with self.subTest(station=station):
                self.assert_skip(station + "附近 最近的 3 間 拉麵", {"food_terms": ["拉麵"]},
                                 proximity_landmark="秋葉原駅")

    def test_budget_phrases_and_unicode_normalization(self):
        for phrase in ("預算 1500 內", "1500円以内", "2000元以下", "1500 以下", "budget 2000",
                       "ＢＵＤＧＥＴ ２０００", "便宜", "平價", "高CP", "cp值", "安い", "格安"):
            with self.subTest(phrase=phrase):
                self.assert_skip(phrase + " 午餐", {"budget": 1500})

    def test_status_and_time_phrases(self):
        for phrase in ("現在營業中", "營業中", "週日有開", "星期日有開", "禮拜天有開", "還沒去過",
                       "口袋名單", "想去", "已吃過", "吃過", "去過", "踩點", "営業中", "日曜営業",
                       "行きたい", "訪問済み"):
            with self.subTest(phrase=phrase):
                self.assert_skip("新宿 " + phrase, {"area_terms": ["新宿"]})

    def test_proximity_units_and_scaffolding(self):
        for phrase in ("周邊走路能到", "步行 500 公尺以內", "徒歩10分以内", "距離 1.5 km", "離 200 m",
                       "走路可以到", "最近的3家", "近くの2軒"):
            with self.subTest(phrase=phrase):
                self.assert_skip("新宿 " + phrase, {"area_terms": ["新宿"]})

    def test_english_words_are_not_erased_as_units(self):
        decision = self.assert_infer("新宿 mood", {"area_terms": ["新宿"]}, "unparsed_residual_tokens")
        self.assertEqual(decision.residual_text, "mood")

    def test_false_flags_and_empty_terms_are_not_constraints(self):
        self.assert_infer("推薦", {"area_terms": [], "scene_terms": [" "], "budget": None,
                          "visit_status": None, "open_now": False, "open_sunday": False},
                          "no_local_constraints", proximity_landmark=" ")

    def test_zero_budget_is_a_constraint(self):
        self.assert_skip("預算0元以下", {"budget": 0})

    def test_individual_non_scene_constraints(self):
        cases = (
            ("新宿", {"area_terms": ["新宿"]}),
            ("拉麵", {"food_terms": ["拉麵"]}),
            ("不要拉麵", {"exclude_terms": ["拉麵"]}),
            ("現在營業中", {"open_now": True}),
            ("日曜営業", {"open_sunday": True}),
            ("行きたい", {"visit_status": "wishlist"}),
        )
        for request, intent in cases:
            with self.subTest(request=request):
                self.assert_skip(request, intent)

    def test_landmark_is_a_constraint_with_memory(self):
        self.assert_skip("秋葉原駅附近的午餐", {}, proximity_landmark="秋葉原",
                         memory_context="上次吃拉麵")

    def test_expansions_covering_known_entities_and_grammar(self):
        self.assert_skip("新宿有什麼好吃的拉麵？", {
            "area_terms": ["新宿"], "food_terms": ["拉麵"],
            "expanded_terms": ["新宿有什麼好吃的拉麵"],
        })

    def test_enrichment_also_applies_to_rejected_requests(self):
        decision = self.assert_infer("午餐 拉麵", {"food_terms": ["拉麵"]},
                                    "has_previous_exchange", previous_exchange={})
        self.assertEqual(decision.enriched_intent["scene_terms"], ["午餐"])


class LocalParserCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {
            "DB_PATH": str(root / "offline.sqlite3"), "DISCORD_TOKEN": "offline-token",
        }))
        stack.enter_context(patch("dotenv.load_dotenv"))
        stack.enter_context(patch("openai.OpenAI"))
        previous = sys.modules.pop("bot", None)

        def restore():
            sys.modules.pop("bot", None)
            if previous is not None:
                sys.modules["bot"] = previous

        stack.callback(restore)
        cls.bot = importlib.import_module("bot")
        stack.callback(lambda: asyncio.run(cls.bot.client.close()))

    def parse(self, request):
        return self.bot.sanitize_recommendation_intent(self.bot.rule_based_recommendation_intent(request))

    def test_structured_requests_with_actual_parser(self):
        for request in ("新宿 拉麵", "新宿有什麼好吃的拉麵？", "預算 1500 內的午餐",
                        "秋葉原站 走路 10 分鐘內的拉麵", "池袋 不要拉麵 想吃披薩",
                        "渋谷で日曜営業のカフェおすすめ", "新宿 週日有開 已吃過"):
            with self.subTest(request=request):
                decision = evaluate_intent_fastpath(request, self.parse(request))
                self.assertTrue(decision.skip_ai_intent, decision)
                self.assertEqual(decision.reason, "fully_parsed_locally")

    def test_actual_parser_raw_expansions_cannot_hide_unknown_intent(self):
        for request in ("人在橫濱 想要喝到吐", "失戀想吃療癒系的店", "帶長輩聚餐有什麼適合的？",
                        "心情不好想吃療癒系食物", "第一次帶日本朋友吃什麼好", "想找安靜適合聊天的"):
            with self.subTest(request=request):
                decision = evaluate_intent_fastpath(request, self.parse(request))
                self.assertFalse(decision.skip_ai_intent, decision)
                self.assertIn(decision.reason, ("no_local_constraints", "unparsed_residual_tokens"))
                self.assertTrue(decision.residual_text)

    def test_actual_parser_multi_turn_still_requires_inference(self):
        request = "神保町 義大利麵"
        previous = {"user_request": "池袋 拉麵", "parsed_constraints": self.parse("池袋 拉麵")}
        decision = evaluate_intent_fastpath(request, self.parse(request), previous_exchange=previous)
        self.assertFalse(decision.skip_ai_intent)
        self.assertEqual(decision.reason, "has_previous_exchange")


if __name__ == "__main__":
    unittest.main()
