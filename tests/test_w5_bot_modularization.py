"""Wave 5 tests for modularized bot_memory, bot_views, bot_recommend, and bot wiring."""

from __future__ import annotations

import ast
import asyncio
from collections import OrderedDict
from contextlib import ExitStack
import datetime as dt
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bot_memory
import bot_recommend
import bot_views
from db import ChatMemoryMessage, Restaurant, RestaurantDB
from hours_parser import TOKYO_TZ, serialize_business_hours

ROOT = Path(__file__).resolve().parents[1]


def make_restaurant(
    restaurant_id: int = 1,
    *,
    name: str = "麵屋測試",
    category: str = "拉麵",
    area: str = "新宿",
    comments: str = "濃厚湯頭很好喝",
    keywords: list[str] | None = None,
    tags: list[str] | None = None,
    visit_status: str = "wishlist",
    tabelog_status: str = "open",
    business_hours_text: str | None = "每日 11:00～22:00",
    lunch_budget_text: str | None = "～¥999",
    lunch_budget_min: int | None = 800,
    lunch_budget_max: int | None = 999,
    tabelog_url: str | None = "https://tabelog.com/tokyo/A1304/A130401/13000001/",
    google_maps_url: str | None = "https://maps.google.com/?q=test",
    image_url: str | None = "/uploads/ramen.jpg",
) -> Restaurant:
    hours_json = serialize_business_hours(business_hours_text) if business_hours_text else None
    return Restaurant(
        id=restaurant_id,
        name=name,
        category=category,
        area=area,
        tabelog_url=tabelog_url,
        google_maps_url=google_maps_url,
        comments=comments,
        keywords=keywords if keywords is not None else ["拉麵", "濃厚"],
        tags=tags if tags is not None else ["家系"],
        source_channel_id=100,
        source_message_id=1000 + restaurant_id,
        created_by="tester",
        created_at="2026-01-01T00:00:00+00:00",
        recommended_by="friend",
        image_url=image_url,
        lunch_budget_text=lunch_budget_text,
        lunch_budget_min=lunch_budget_min,
        lunch_budget_max=lunch_budget_max,
        business_hours_text=business_hours_text,
        business_hours_json=hours_json,
        visit_status=visit_status,
        tabelog_status=tabelog_status,
    )


class ModularizationBoundaryTests(unittest.TestCase):
    def test_bot_py_line_count_strictly_below_2000(self) -> None:
        line_count = len((ROOT / "bot.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(line_count, 2000, f"bot.py has {line_count} lines; expected < 2000")

    def test_extracted_modules_have_no_import_of_bot_or_dotenv(self) -> None:
        for filename in ("bot_memory.py", "bot_views.py", "bot_recommend.py"):
            tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertNotIn("bot", imported, f"{filename} must not import bot")
            self.assertNotIn("dotenv", imported, f"{filename} must not read .env")

    def test_extracted_modules_import_cleanly_without_discord_token(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"DISCORD_TOKEN", "OPENAI_API_KEY"}
        }
        for module_name in ("bot_memory", "bot_views", "bot_recommend"):
            with self.subTest(module=module_name):
                code = (
                    f"import sys, {module_name}; "
                    "assert 'bot' not in sys.modules; "
                    "print('OK')"
                )
                result = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(ROOT),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "OK")


class BotMemoryDirectTests(unittest.TestCase):
    def test_context_store_ttl_cap_and_deep_copy_isolation(self) -> None:
        store: OrderedDict[tuple[int, int], bot_memory.RecommendationContext] = OrderedDict()
        bot_memory.remember_recommendation_context(
            store, 1, 10, "新宿 拉麵", {"area_terms": ["新宿"]}, bot_message_id=501,
            last_bot_reply="想吃哪種口味？", now=100.0, ttl_seconds=60, context_cap=2,
        )
        loaded = bot_memory.load_recommendation_context(store, 1, 10, now=159.0, ttl_seconds=60)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.awaiting_followup)
        loaded.intent["area_terms"].append("mutated")
        self.assertEqual(
            bot_memory.load_recommendation_context(store, 1, 10, now=159.0, ttl_seconds=60).intent["area_terms"],
            ["新宿"],
        )

        # URL query '?' should not mark awaiting_followup.
        bot_memory.remember_recommendation_context(
            store, 2, 10, "渋谷 咖哩", {"area_terms": ["渋谷"]}, bot_message_id=502,
            last_bot_reply="查看地圖 https://maps.google.com/?q=shibuya", now=110.0, ttl_seconds=60, context_cap=2,
        )
        self.assertFalse(bot_memory.load_recommendation_context(store, 2, 10, now=111.0, ttl_seconds=60).awaiting_followup)

        # Cap eviction removes oldest entry (user 1).
        bot_memory.remember_recommendation_context(
            store, 3, 10, "池袋 豬排", {"area_terms": ["池袋"]}, now=120.0, ttl_seconds=60, context_cap=2,
        )
        self.assertIsNone(bot_memory.load_recommendation_context(store, 1, 10, now=121.0, ttl_seconds=60))
        self.assertIsNotNone(bot_memory.load_recommendation_context(store, 3, 10, now=121.0, ttl_seconds=60))

        # TTL expiry removes stale entries.
        self.assertIsNone(bot_memory.load_recommendation_context(store, 3, 10, now=180.0, ttl_seconds=60))

        bot_memory.clear_recommendation_context(store, 2, 10)
        self.assertIsNone(bot_memory.load_recommendation_context(store, 2, 10, now=120.0, ttl_seconds=60))

    def test_followup_helpers_with_explicit_callbacks(self) -> None:
        store: OrderedDict[tuple[int, int], bot_memory.RecommendationContext] = OrderedDict()
        bot_memory.remember_recommendation_context(
            store, 7, 99, "新宿", {"area_terms": ["新宿"]}, bot_message_id=888,
            last_bot_reply="今天想吃哪種料理？", now=10.0,
        )

        def fake_parse(text: str) -> dict[str, object]:
            if "拉麵" in text:
                return {"food_terms": ["拉麵"]}
            if "1500" in text:
                return {"budget": 1500}
            return {}

        self.assertTrue(bot_memory.is_short_followup_answer("想吃拉麵", parse_intent_fn=fake_parse))
        self.assertFalse(bot_memory.is_short_followup_answer("有推薦拉麵嗎？", parse_intent_fn=fake_parse))
        self.assertTrue(bot_memory.has_recommendation_constraints("拉麵", parse_intent_fn=fake_parse))
        self.assertFalse(bot_memory.has_recommendation_constraints("謝謝", parse_intent_fn=fake_parse))

        bot_user = SimpleNamespace(id=999)
        mention_msg = SimpleNamespace(
            author=SimpleNamespace(id=7),
            channel=SimpleNamespace(id=99),
            content="<@999> 拉麵",
            mentions=[bot_user],
            reference=None,
        )
        matched = bot_memory.message_followup_context(
            mention_msg,
            bot_user=bot_user,
            load_context_fn=lambda uid, cid: bot_memory.load_recommendation_context(store, uid, cid, now=20.0),
            has_constraints_fn=lambda t: bot_memory.has_recommendation_constraints(t, parse_intent_fn=fake_parse),
            is_short_followup_fn=lambda t: bot_memory.is_short_followup_answer(t, parse_intent_fn=fake_parse),
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched.request, "新宿")

        self.assertTrue(bot_memory.is_recommendation_reset("換個話題"))
        self.assertIn("Cleared", bot_memory.recommendation_reset_confirmation("start over"))
        self.assertIn("リセット", bot_memory.recommendation_reset_confirmation("最初から"))

    def test_summarize_chat_memory_uses_explicit_client_and_completion_fn(self) -> None:
        fake_client = object()
        seen: dict[str, object] = {}

        def fake_completion(client_obj, **kwargs):
            seen["client"] = client_obj
            seen["kwargs"] = kwargs
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="  喜歡拉麵、不吃香菜  "))])

        messages = [
            ChatMemoryMessage(
                message_id=1, guild_id=1, channel_id=1, author_id=1,
                author_name="Alice", content="我愛拉麵", created_at="2026-01-01T00:00:00Z",
            )
        ]
        summary = bot_memory.summarize_chat_memory(
            "舊摘要", messages, openai_client=fake_client, model="test-model", create_completion_fn=fake_completion,
        )
        self.assertEqual(summary, "喜歡拉麵、不吃香菜")
        self.assertIs(seen["client"], fake_client)
        self.assertEqual(seen["kwargs"]["model"], "test-model")
        self.assertGreaterEqual(seen["kwargs"]["max_completion_tokens"], 1024)


class BotViewsDirectTests(unittest.TestCase):
    def test_pure_formatters_and_embed_with_explicit_urls(self) -> None:
        shop = make_restaurant(
            42, name="名店A", visit_status="visited", tabelog_status="paused", image_url="/uploads/a.png",
        )
        self.assertEqual(bot_views.format_restaurant_status_tags(shop), "[已吃過] [掲載保留]")
        self.assertEqual(
            bot_views.discord_embed_image_url("/uploads/a.png", public_web_url="https://food.example/"),
            "https://food.example/uploads/a.png",
        )
        self.assertIsNone(bot_views.discord_embed_image_url("/uploads/a.png", public_web_url=""))

        embed = bot_views.restaurant_embed(
            shop, public_map_url="https://food.example/map", public_web_url="https://food.example",
        )
        field_map = {field.name: field.value for field in embed.fields}
        self.assertEqual(field_map["地圖查看"], "https://food.example/map?shop=42")
        self.assertEqual(embed.thumbnail.url, "https://food.example/uploads/a.png")

        pages = bot_views.paginate_restaurant_list([make_restaurant(i, name=f"店{i}") for i in range(1, 28)])
        self.assertEqual(len(pages), 2)
        self.assertTrue(all(len(page) <= 2000 for page in pages))

    def test_views_and_recommendation_delivery_use_injected_callbacks(self) -> None:
        shop_a = make_restaurant(1, name="新宿拉麵A", area="新宿")
        shop_b = make_restaurant(2, name="渋谷咖哩B", category="咖哩", area="渋谷")
        fake_db = SimpleNamespace(
            get=Mock(side_effect=lambda rid: {1: shop_a, 2: shop_b}.get(rid)),
            all=Mock(return_value=[shop_a, shop_b]),
            comments_for=Mock(return_value=[]),
            append_comment=Mock(return_value=shop_a),
        )
        mark_fn = Mock(return_value=shop_a)

        async def run_views() -> None:
            select_view = bot_views.RestaurantSelectView(
                [shop_a, shop_b],
                get_db_fn=lambda: fake_db,
                render_embed_fn=lambda r: bot_views.restaurant_embed(r, public_map_url="https://example.test/map"),
            )
            select_item = select_view.children[0]
            interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
            with patch.object(select_item, "_values", ["1"]):
                await select_item.callback(interaction)
            embed = interaction.response.send_message.call_args.kwargs["embed"]
            self.assertIn("https://example.test/map?shop=1", {f.value for f in embed.fields})

            reply = bot_views.RecommendationReply(
                content="推薦結果",
                candidates=[shop_a, shop_b],
                shown=[shop_a],
                japanese=False,
                cards={1: "卡片A", 2: "卡片B"},
            )
            content, action_view = bot_views.recommendation_delivery(
                reply,
                "新宿 拉麵",
                owner_id=7,
                channel_id=111,
                get_db_fn=lambda: fake_db,
                is_allowed_channel_fn=lambda _i: True,
                mark_visit_status_fn=mark_fn,
            )
            self.assertEqual(content, "推薦結果")
            self.assertIsInstance(action_view, bot_views.BotRecommendationActionView)
            action_view.message_id = 900
            saved = await action_view.save_visit(1, "超好吃", "tester", 900)
            self.assertIs(saved, shop_a)
            mark_fn.assert_called_once_with(1, "visited")
            fake_db.append_comment.assert_called_once()

        asyncio.run(run_views())


class BotRecommendDirectTests(unittest.TestCase):
    def test_recommend_pipeline_runs_with_explicit_restaurants_and_now(self) -> None:
        wed_noon = dt.datetime(2026, 12, 16, 12, 30, tzinfo=TOKYO_TZ)
        sun_open = make_restaurant(
            1, name="晴空拉麵", category="拉麵", area="新宿",
            business_hours_text="每日 11:00～22:00", visit_status="wishlist",
        )
        closed_shop = make_restaurant(
            2, name="歇業拉麵", category="拉麵", area="新宿",
            tabelog_status="closed",
        )
        shops = [sun_open, closed_shop]

        self.assertEqual(bot_recommend.parse_recommendation_request("找 新宿 拉麵"), "新宿 拉麵")
        intent = bot_recommend.sanitize_recommendation_intent(
            bot_recommend.rule_based_recommendation_intent("新宿 現在營業中 想去 拉麵", restaurants=shops),
            restaurants=shops,
        )
        self.assertEqual(intent["area_terms"], ["新宿"])
        self.assertEqual(intent["visit_status"], "wishlist")
        self.assertTrue(intent["open_now"])

        candidates = bot_recommend.recommendation_candidates(
            "新宿 現在營業中 想去 拉麵", intent=intent, restaurants=shops, now=wed_noon,
        )
        self.assertEqual([r.id for r in candidates], [1])

        reply = bot_recommend.build_recommendation_response(
            "新宿 現在營業中 想去 拉麵",
            intent=intent,
            with_actions=True,
            restaurants=shops,
            now=wed_noon,
            public_map_url="https://map.example/map",
        )
        self.assertIsInstance(reply, bot_views.RecommendationReply)
        self.assertIn("晴空拉麵", reply.content)
        self.assertNotIn("歇業拉麵", reply.content)
        self.assertIn("https://map.example/map?shop=1", reply.content)

    def test_merge_followup_request_directly(self) -> None:
        shops = [
            make_restaurant(1, name="新宿店", category="拉麵", area="新宿"),
            make_restaurant(2, name="渋谷店", category="咖哩", area="渋谷"),
        ]
        prior = bot_memory.RecommendationContext(
            request="新宿 拉麵 1500",
            intent={"area_terms": ["新宿"], "food_terms": ["拉麵"], "budget": 1500},
            bot_message_id=10,
            created_at=1.0,
        )
        merged_text, merged = bot_recommend.merge_followup_request(
            prior, "渋谷", {}, restaurants=shops,
        )
        self.assertEqual(merged["area_terms"], ["渋谷"])
        self.assertEqual(merged["food_terms"], ["拉麵"])
        self.assertEqual(merged["budget"], 1500)
        self.assertIn("渋谷", merged_text)


class BotMonkeypatchPropagationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.tmpdir = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DB_PATH": str(cls.tmpdir / "base.sqlite3"),
                    "DISCORD_TOKEN": "offline-w5-token",
                    "OPENAI_MODEL": "gpt-5-mini",
                    "OPENAI_REASONING_EFFORT": "none",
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

    def test_patch_object_bot_propagates_to_extracted_modules(self) -> None:
        with tempfile.TemporaryDirectory() as case_dir:
            case_db = RestaurantDB(str(Path(case_dir) / "case.sqlite3"))
            shop_id = case_db.add_restaurant(
                name="補丁拉麵",
                category="拉麵",
                area="新宿",
                tabelog_url=None,
                google_maps_url=None,
                comments="濃厚豚骨",
                keywords=["拉麵"],
                source_channel_id=111,
                source_message_id=2001,
                created_by="tester",
                business_hours_text="月〜土 11:00～15:00",
                business_hours_json=serialize_business_hours("月〜土 11:00～15:00"),
            )
            shop = case_db.get(shop_id)
            wed_noon = dt.datetime(2026, 12, 16, 12, 0, tzinfo=TOKYO_TZ)
            sun_noon = dt.datetime(2026, 12, 13, 12, 0, tzinfo=TOKYO_TZ)

            with (
                patch.object(self.bot, "db", case_db),
                patch.object(self.bot, "recommendation_contexts", OrderedDict()),
                patch.object(self.bot, "FOLLOWUP_CONTEXT_CAP", 1),
                patch.object(self.bot, "PUBLIC_MAP_URL", "https://patched.example/map"),
                patch.object(self.bot, "PUBLIC_WEB_URL", "https://patched.example"),
                patch.object(self.bot, "OPENAI_MODEL", "patched-model"),
                patch.object(self.bot, "current_tokyo_now", return_value=wed_noon),
                patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_IDS", {111}),
            ):
                # 1. Context store & cap patches propagate to bot_memory
                self.bot.remember_recommendation_context(1, 111, "first", {}, now=10.0)
                self.bot.remember_recommendation_context(2, 111, "second", {}, now=20.0)
                self.assertIsNone(self.bot.load_recommendation_context(1, 111, now=21.0))
                self.assertIsNotNone(self.bot.load_recommendation_context(2, 111, now=21.0))

                # 2. PUBLIC_MAP_URL & current_tokyo_now patches propagate to bot_recommend & bot_views
                self.assertTrue(self.bot.restaurant_open_now_state(shop))
                with patch.object(self.bot, "current_tokyo_now", return_value=sun_noon):
                    self.assertFalse(self.bot.restaurant_open_now_state(shop))

                embed = self.bot.restaurant_embed(shop)
                self.assertIn("https://patched.example/map?shop=1", {f.value for f in embed.fields})

                # 3. rank_recommendations_with_ai patch propagates through build_recommendation_response
                with patch.object(self.bot, "rank_recommendations_with_ai", return_value=[(shop, "濃厚豚骨")]) as ranker:
                    text = self.bot.build_recommendation_response("新宿 拉麵")
                ranker.assert_called_once()
                self.assertIn("補丁拉麵", text)
                self.assertIn("https://patched.example/map?shop=1", text)

                # 4. create_chat_completion & OPENAI_MODEL patches propagate through summarize_chat_memory
                fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="偏好拉麵"))])
                with patch.object(self.bot, "create_chat_completion", return_value=fake_resp) as helper:
                    summary = self.bot.summarize_chat_memory(
                        "",
                        [SimpleNamespace(author_name="u", content="愛拉麵")],
                    )
                self.assertEqual(summary, "偏好拉麵")
                self.assertEqual(helper.call_args.kwargs["model"], "patched-model")


if __name__ == "__main__":
    unittest.main()
