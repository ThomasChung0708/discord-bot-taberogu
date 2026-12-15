"""Offline tests for Wave 2B-2: bot hours awareness, Tabelog patrol, and visit status."""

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
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from discord import app_commands

from db import RestaurantDB
from extractor import ExtractionResult, MessageSnippet, TabelogStatusResult
from hours_parser import TOKYO_TZ, serialize_business_hours


def fake_openai_response(data):
    content = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class BotWave2HoursPatrolVisitTests(unittest.TestCase):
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
        self.db = RestaurantDB(str(self.case_path / "case.sqlite3"))
        self.case_stack = ExitStack()
        self.addCleanup(self.case_stack.close)
        self.case_stack.enter_context(patch.object(self.bot, "db", self.db))
        self.case_stack.enter_context(patch.object(self.bot, "DB_PATH", self.db.path))
        self.case_stack.enter_context(
            patch.object(self.bot, "recommendation_contexts", self.bot.OrderedDict())
        )
        self.create = self.case_stack.enter_context(
            patch.object(self.bot.openai_client.chat.completions, "create")
        )
        self.create.return_value = fake_openai_response({})
        self.bot_user = SimpleNamespace(id=999, bot=True)
        self.case_stack.enter_context(
            patch.object(self.bot.client._connection, "user", self.bot_user)
        )

    def add_shop(self, name: str, category: str = "拉麵", area: str = "新宿", **overrides):
        idx = len(self.db.all()) + 1
        hours_text = overrides.get("business_hours_text")
        values = dict(
            name=name,
            category=category,
            area=area,
            tabelog_url=f"https://tabelog.com/tokyo/A1304/A130401/{13000000 + idx}/",
            google_maps_url=f"https://maps.google.com/?q={name}",
            comments="原始評論",
            keywords=[category],
            source_channel_id=111,
            source_message_id=2000 + idx,
            created_by="tester",
            recommended_by="推薦人",
            business_hours_json=(
                serialize_business_hours(hours_text)
                if hours_text and "business_hours_json" not in overrides
                else None
            ),
        )
        values.update(overrides)
        rid = self.db.add_restaurant(**values)
        return self.db.get(rid)

    def assert_no_meta(self, text: str) -> None:
        for word in ("從 DB", "候選", "資料庫", "ID ", "我理解成", "????"):
            self.assertNotIn(word, text)
        self.assertLessEqual(len(text), 1900)

    def run_blocking_offload_check(self, coroutine_factory, patch_target: str, return_value):
        async def scenario():
            loop_thread = threading.get_ident()
            entered = threading.Event()
            release = threading.Event()
            worker_threads: list[int] = []

            def blocking_stub(*args, **kwargs):
                worker_threads.append(threading.get_ident())
                entered.set()
                if not release.wait(timeout=3.0):
                    raise RuntimeError("Event loop stalled before releasing worker thread")
                return return_value(*args, **kwargs) if callable(return_value) else return_value

            loop_ticks = 0

            async def ticker():
                nonlocal loop_ticks
                while not entered.is_set():
                    await asyncio.sleep(0.005)
                for _ in range(3):
                    loop_ticks += 1
                    await asyncio.sleep(0.005)
                release.set()

            with patch.object(self.bot, patch_target, side_effect=blocking_stub) as mocked:
                await asyncio.gather(coroutine_factory(), ticker())

            self.assertGreaterEqual(len(worker_threads), 1)
            for tid in worker_threads:
                self.assertNotEqual(tid, loop_thread)
            self.assertEqual(loop_ticks, 3)
            return mocked

        return asyncio.run(scenario())

    def test_save_extracted_restaurant_persists_wave2_fields_and_gmaps_coords_fallback(self) -> None:
        snippets = [MessageSnippet(author="alice", content="https://tabelog.com/tokyo/A1304/A130401/13001/", attachment_urls=[])]
        extracted = ExtractionResult(
            name="座標營業拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13001/",
            google_maps_url="https://maps.google.com/?q=ramen",
            image_url=None,
            comments="濃厚魚介",
            keywords=["濃厚"],
            reason="",
            business_hours_text="月・火・水・木・金・土・日 11:00〜22:00",
            latitude=35.690921,
            longitude=139.700258,
            tabelog_status="paused",
        )
        interaction = SimpleNamespace(
            channel_id=123,
            user=SimpleNamespace(display_name="alice"),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(self.bot, "extract_restaurant", return_value=extracted):
            asyncio.run(
                self.bot.save_extracted_restaurant(
                    interaction=interaction,
                    snippets=snippets,
                    source_message_id=501,
                    recommended_by="alice",
                )
            )
        saved = self.db.search("座標營業拉麵")[0]
        self.assertAlmostEqual(saved.latitude, 35.690921)
        self.assertAlmostEqual(saved.longitude, 139.700258)
        self.assertEqual(saved.tabelog_status, "paused")
        self.assertEqual(saved.business_hours_json, serialize_business_hours(extracted.business_hours_text))

        # Fallback to Google Maps coordinates when latitude/longitude are omitted on ExtractionResult.
        extracted_gmaps = ExtractionResult(
            name="地圖備援咖哩",
            category="咖哩",
            area="池袋",
            tabelog_url=None,
            google_maps_url="https://www.google.com/maps/place/Test/@35.728926,139.71038,17z",
            image_url=None,
            comments="香料咖哩",
            keywords=["咖哩"],
            reason="",
            business_hours_text="11:30-21:00 定休日：水曜",
            latitude=None,
            longitude=None,
        )
        message = SimpleNamespace(
            channel=SimpleNamespace(id=123),
            id=502,
            author=SimpleNamespace(display_name="bob"),
            reply=AsyncMock(),
        )
        with patch.object(self.bot, "snippets_for_target_message", AsyncMock(return_value=snippets)), patch.object(
            self.bot, "extract_restaurant", return_value=extracted_gmaps
        ):
            asyncio.run(self.bot.auto_save_restaurant_from_message(message))
        saved_gmaps = self.db.search("地圖備援咖哩")[0]
        self.assertAlmostEqual(saved_gmaps.latitude, 35.728926)
        self.assertAlmostEqual(saved_gmaps.longitude, 139.71038)
        self.assertEqual(saved_gmaps.tabelog_status, "open")
        self.assertIsNotNone(saved_gmaps.business_hours_json)

    def test_save_extracted_restaurant_compatible_with_minimal_stub_without_wave2_attrs(self) -> None:
        minimal_stub = SimpleNamespace(
            name="最小相容拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13099/",
            google_maps_url="https://maps.google.com/?q=minimal",
            image_url=None,
            comments="相容舊測試",
            keywords=["拉麵"],
            reason="",
        )
        interaction = SimpleNamespace(
            channel_id=123,
            user=SimpleNamespace(display_name="tester"),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        snippets = [MessageSnippet(author="tester", content="https://tabelog.com/tokyo/A1304/A130401/13099/", attachment_urls=[])]
        with patch.object(self.bot, "extract_restaurant", return_value=minimal_stub):
            asyncio.run(
                self.bot.save_extracted_restaurant(
                    interaction=interaction,
                    snippets=snippets,
                    source_message_id=503,
                )
            )
        saved = self.db.search("最小相容拉麵")[0]
        self.assertIsNone(saved.latitude)
        self.assertIsNone(saved.longitude)
        self.assertIsNone(saved.business_hours_json)
        self.assertEqual(saved.tabelog_status, "open")

    def test_mark_visited_and_edit_restaurant_preserve_coordinates_status_and_comments(self) -> None:
        shop = self.add_shop(
            "踩點拉麵",
            comments="一定要點味玉",
            business_hours_text="11:00-22:00",
            latitude=35.6895,
            longitude=139.6917,
            tabelog_status="paused",
            tabelog_status_checked_at="2026-12-01T00:00:00+00:00",
        )
        interaction = SimpleNamespace(
            channel=SimpleNamespace(name="食べログ", id=111),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
            asyncio.run(
                self.bot.mark_visited.callback(
                    interaction,
                    shop.id,
                    app_commands.Choice(name="已吃過（踩點）", value="visited"),
                )
            )
        interaction.response.send_message.assert_awaited_once()
        reply_text = interaction.response.send_message.call_args.args[0]
        self.assertIn("踩點拉麵", reply_text)
        self.assertIn("已吃過（踩點）", reply_text)

        updated = self.db.get(shop.id)
        self.assertEqual(updated.visit_status, "visited")
        self.assertEqual(updated.comments, "一定要點味玉")
        self.assertAlmostEqual(updated.latitude, 35.6895)
        self.assertAlmostEqual(updated.longitude, 139.6917)
        self.assertEqual(updated.tabelog_status, "paused")
        self.assertEqual(updated.tabelog_status_checked_at, "2026-12-01T00:00:00+00:00")
        self.assertEqual(updated.business_hours_json, shop.business_hours_json)
        self.assertEqual(updated.recommended_by, "推薦人")

        # Verify /mark_visited offloads blocking DB work off the event loop.
        offload_interaction = SimpleNamespace(
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        self.run_blocking_offload_check(
            lambda: self.bot.mark_visited.callback(offload_interaction, shop.id, "wishlist"),
            "mark_restaurant_visit_status",
            self.db.get(shop.id),
        )

        # /edit_restaurant with visit_status=None preserves existing visit_status and Wave 2 metadata.
        admin_interaction = SimpleNamespace(
            guild=object(),
            user=SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=True, administrator=False)),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
            asyncio.run(
                self.bot.edit_restaurant.callback(
                    admin_interaction,
                    shop.id,
                    name="踩點拉麵本店",
                    visit_status=None,
                )
            )
        edited = self.db.get(shop.id)
        self.assertEqual(edited.name, "踩點拉麵本店")
        self.assertEqual(edited.visit_status, "visited")
        self.assertEqual(edited.comments, "一定要點味玉")
        self.assertAlmostEqual(edited.latitude, 35.6895)
        self.assertAlmostEqual(edited.longitude, 139.6917)
        self.assertEqual(edited.tabelog_status, "paused")
        self.assertEqual(edited.tabelog_status_checked_at, "2026-12-01T00:00:00+00:00")

        # /edit_restaurant can also explicitly switch visit_status back to wishlist.
        with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
            asyncio.run(
                self.bot.edit_restaurant.callback(
                    admin_interaction,
                    shop.id,
                    visit_status="wishlist",
                )
            )
        self.assertEqual(self.db.get(shop.id).visit_status, "wishlist")

    def test_list_and_find_status_badges_stay_concise_and_under_discord_limit(self) -> None:
        visited = self.add_shop("已訪名店", visit_status="visited")
        closed = self.add_shop("停業老店", tabelog_status="closed")
        relocated = self.add_shop("搬家名店", tabelog_status="relocated")
        paused = self.add_shop("保留名店", visit_status="visited", tabelog_status="paused")
        plain = self.add_shop("普通口袋店", visit_status="wishlist", tabelog_status="open")

        self.assertIn("[已吃過]", self.bot.format_restaurant_list_line(visited))
        self.assertIn("[閉店]", self.bot.format_restaurant_list_line(closed))
        self.assertIn("[移転]", self.bot.format_restaurant_list_line(relocated))
        paused_line = self.bot.format_restaurant_list_line(paused)
        self.assertIn("[已吃過]", paused_line)
        self.assertIn("[掲載保留]", paused_line)
        plain_line = self.bot.format_restaurant_list_line(plain)
        for tag in ("[已吃過]", "[閉店]", "[移転]", "[掲載保留]"):
            self.assertNotIn(tag, plain_line)

        # /find_restaurant embed includes status badges too.
        find_interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(self.bot.find_restaurant.callback(find_interaction, "保留名店"))
        embed = find_interaction.response.send_message.call_args.kwargs["embed"]
        self.assertIn("[已吃過]", embed.title)
        self.assertIn("[掲載保留]", embed.title)

        # Long names with badges still paginate strictly under 2000 chars.
        for i in range(30):
            self.add_shop(
                f"超長店名{i:02d}_" + ("極上拉麵專門店" * 16),
                visit_status="visited",
                tabelog_status="relocated",
            )
        pages = self.bot.paginate_restaurant_list(self.db.all())
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertLessEqual(len(page), 2000)

    def test_patrol_tabelog_updates_statuses_preserves_unknown_backfills_coords_and_offloads(self) -> None:
        closed_shop = self.add_shop(
            "閉店拉麵",
            comments="舊評論保留",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1001/",
            google_maps_url="https://www.google.com/maps/place/Closed/@35.6911,139.7011,17z",
            business_hours_text="11:00-22:00",
            business_hours_json=None,
        )
        relocated_shop = self.add_shop(
            "搬家燒肉",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1002/",
            google_maps_url="https://maps.google.com/?q=relocated",
        )
        unknown_shop = self.add_shop(
            "保留未變店",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1003/",
            tabelog_status="paused",
            latitude=35.7,
            longitude=139.7,
        )

        status_map = {
            closed_shop.tabelog_url: TabelogStatusResult(status="closed", badge_text="閉店"),
            relocated_shop.tabelog_url: TabelogStatusResult(
                status="relocated",
                badge_text="移転",
                relocated_url="https://tabelog.com/tokyo/A1304/A130401/9999/",
            ),
            unknown_shop.tabelog_url: TabelogStatusResult(status="unknown", badge_text="Timeout"),
        }

        with patch.object(self.bot, "check_tabelog_status", side_effect=lambda url: status_map[url]), patch.object(
            self.bot, "fetch_tabelog_coordinates", return_value=(35.7295, 139.7109)
        ) as fetch_coords:
            summary = self.bot.patrol_tabelog_data(limit=99)

        self.assertEqual(summary["checked"], 3)
        self.assertEqual(summary["changed"], 2)
        self.assertEqual([item["id"] for item in summary["closed"]], [closed_shop.id])
        self.assertEqual([item["id"] for item in summary["relocated"]], [relocated_shop.id])
        self.assertEqual(
            summary["relocated"][0]["relocated_url"],
            "https://tabelog.com/tokyo/A1304/A130401/9999/",
        )
        self.assertEqual(len(summary["coords_updated"]), 2)
        # fetch_tabelog_coordinates should only run for relocated_shop (closed_shop used Google Maps, unknown_shop already had coords).
        fetch_coords.assert_called_once_with(relocated_shop.tabelog_url)

        refreshed_closed = self.db.get(closed_shop.id)
        self.assertEqual(refreshed_closed.tabelog_status, "closed")
        self.assertEqual(refreshed_closed.comments, "舊評論保留")
        self.assertIsNotNone(refreshed_closed.tabelog_status_checked_at)
        self.assertAlmostEqual(refreshed_closed.latitude, 35.6911)
        self.assertAlmostEqual(refreshed_closed.longitude, 139.7011)
        self.assertIsNotNone(refreshed_closed.business_hours_json)

        refreshed_relocated = self.db.get(relocated_shop.id)
        self.assertEqual(refreshed_relocated.tabelog_status, "relocated")
        self.assertAlmostEqual(refreshed_relocated.latitude, 35.7295)
        self.assertAlmostEqual(refreshed_relocated.longitude, 139.7109)
        self.assertIsNotNone(refreshed_relocated.tabelog_status_checked_at)

        refreshed_unknown = self.db.get(unknown_shop.id)
        self.assertEqual(refreshed_unknown.tabelog_status, "paused")
        self.assertIsNotNone(refreshed_unknown.tabelog_status_checked_at)

        # Verify /patrol_tabelog offloads patrol_tabelog_data and formats a clean summary.
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        mocked = self.run_blocking_offload_check(
            lambda: self.bot.patrol_tabelog.callback(interaction, limit=5),
            "patrol_tabelog_data",
            summary,
        )
        mocked.assert_called_once_with(5)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        sent_text = interaction.followup.send.call_args.args[0]
        self.assertIn("共檢查 3 間", sent_text)
        self.assertIn("【閉店】", sent_text)
        self.assertIn("【移転】", sent_text)
        self.assertIn("https://tabelog.com/tokyo/A1304/A130401/9999/", sent_text)
        self.assertIn("補齊座標", sent_text)

    def test_recommendations_exclude_closed_shops_even_when_only_match(self) -> None:
        closed_ramen = self.add_shop("已閉店新宿拉麵", category="拉麵", area="新宿", tabelog_status="closed")
        intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 拉麵")
        )
        self.assertEqual(self.bot.recommendation_candidates("新宿 拉麵", intent=intent), [])
        with patch.object(self.bot, "infer_recommendation_intent", return_value=intent):
            text = self.bot.build_recommendation_response("新宿 拉麵")
        self.assertNotIn(closed_ramen.name, text)
        self.assertIn("營業中", text)
        self.assert_no_meta(text)

        # Adding an open shop in the same query returns only the open shop.
        open_ramen = self.add_shop("營業中新宿拉麵", category="拉麵", area="新宿", tabelog_status="open")
        with patch.object(self.bot, "infer_recommendation_intent", return_value=intent):
            text_with_open = self.bot.build_recommendation_response("新宿 拉麵")
        self.assertIn(open_ramen.name, text_with_open)
        self.assertNotIn(closed_ramen.name, text_with_open)
        self.assert_no_meta(text_with_open)

    def test_intent_extracts_visit_status_and_hours_without_token_leak(self) -> None:
        self.add_shop("新宿拉麵屋", category="拉麵", area="新宿")
        cases = [
            ("新宿 想去 拉麵", "wishlist", False, False, ["新宿"], ["拉麵"]),
            ("新宿 口袋名單 還沒吃過 拉麵", "wishlist", False, False, ["新宿"], ["拉麵"]),
            ("新宿 行きたい ラーメン", "wishlist", False, False, ["新宿"], ["ラーメン"]),
            ("新宿 未訪問 拉麵", "wishlist", False, False, ["新宿"], ["拉麵"]),
            ("新宿 已吃過 拉麵", "visited", False, False, ["新宿"], ["拉麵"]),
            ("新宿 吃過了 踩點過", "visited", False, False, ["新宿"], []),
            ("新宿 訪問済 ラーメン", "visited", False, False, ["新宿"], ["ラーメン"]),
            ("新宿 現在營業中 拉麵", None, True, False, ["新宿"], ["拉麵"]),
            ("新宿 今開いてる ラーメン", None, True, False, ["新宿"], ["ラーメン"]),
            ("新宿 週日有開 拉麵", None, False, True, ["新宿"], ["拉麵"]),
            ("新宿 日曜営業 ラーメン", None, False, True, ["新宿"], ["ラーメン"]),
            ("推薦晚餐", None, False, False, [], []),
        ]
        leaked_phrases = (
            "想去", "口袋名單", "還沒吃過", "未吃", "行きたい", "未訪問",
            "已吃過", "吃過了", "踩點過", "訪問済",
            "現在有開", "現在營業", "現在營業中", "今開いてる", "営業中",
            "週日有開", "星期日有開", "禮拜天有開", "日曜営業", "日曜開いてる",
        )
        for request, expected_visit, expected_now, expected_sun, expected_areas, expected_foods in cases:
            with self.subTest(request=request):
                intent = self.bot.sanitize_recommendation_intent(
                    self.bot.rule_based_recommendation_intent(request)
                )
                self.assertEqual(intent["visit_status"], expected_visit)
                self.assertEqual(intent["open_now"], expected_now)
                self.assertEqual(intent["open_sunday"], expected_sun)
                for area in expected_areas:
                    self.assertIn(area, intent["area_terms"])
                for food in expected_foods:
                    self.assertIn(food, intent["food_terms"])
                for key in ("food_terms", "area_terms", "exclude_terms", "expanded_terms"):
                    for item in intent.get(key, []):
                        self.assertNotIn(item, leaked_phrases)

    def test_visit_status_filtering_and_graceful_fallback(self) -> None:
        wish = self.add_shop("口袋拉麵", category="拉麵", area="新宿", visit_status="wishlist")
        done = self.add_shop("已踩拉麵", category="拉麵", area="新宿", visit_status="visited")

        wish_intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 想去 拉麵")
        )
        self.assertEqual(
            [r.id for r in self.bot.recommendation_candidates("新宿 想去 拉麵", intent=wish_intent)],
            [wish.id],
        )

        done_intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 已吃過 拉麵")
        )
        self.assertEqual(
            [r.id for r in self.bot.recommendation_candidates("新宿 已吃過 拉麵", intent=done_intent)],
            [done.id],
        )

        # Fallback with natural caveat when zero shops match the requested visit_status.
        self.db.delete_restaurant(done.id)
        with patch.object(self.bot, "infer_recommendation_intent", return_value=done_intent):
            fallback_text = self.bot.build_recommendation_response("新宿 已吃過 拉麵")
        self.assertIn("已吃過", fallback_text)
        self.assertIn(wish.name, fallback_text)
        self.assert_no_meta(fallback_text)

    def test_open_now_and_open_sunday_filter_and_prioritize_proven_open_over_unknown(self) -> None:
        open_day = self.add_shop(
            "白天開拉麵",
            category="拉麵",
            area="新宿",
            business_hours_text="月・火・水・木・金・土・日 11:00-22:00",
        )
        closed_day = self.add_shop(
            "深夜拉麵",
            category="拉麵",
            area="新宿",
            business_hours_text="月・火・水・木・金・土 18:00-翌2:00 定休日：日曜",
        )
        unknown_hours = self.add_shop(
            "未知時間拉麵",
            category="拉麵",
            area="新宿",
            business_hours_text=None,
        )

        # Wednesday 13:00 JST: open_day is proven open, closed_day is proven closed, unknown_hours is unknown.
        wed_13 = dt.datetime(2026, 12, 16, 13, 0, tzinfo=TOKYO_TZ)
        now_intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 現在營業中 拉麵")
        )
        with patch.object(self.bot, "current_tokyo_now", return_value=wed_13):
            candidates = self.bot.recommendation_candidates("新宿 現在營業中 拉麵", intent=now_intent)
            self.assertEqual([r.id for r in candidates], [open_day.id, unknown_hours.id])
            self.assertNotIn(closed_day.id, [r.id for r in candidates])

            with patch.object(self.bot, "infer_recommendation_intent", return_value=now_intent):
                text = self.bot.build_recommendation_response("新宿 現在營業中 拉麵")
            self.assertTrue(text.startswith(f"我會先選：**{open_day.name}**"))
            self.assertNotIn(closed_day.name, text)
            self.assert_no_meta(text)

        # Sunday 01:00 JST: closed_day (Sat 18:00-翌2:00 overnight spillover) is open now, open_day is closed now.
        sun_01 = dt.datetime(2026, 12, 20, 1, 0, tzinfo=TOKYO_TZ)
        with patch.object(self.bot, "current_tokyo_now", return_value=sun_01):
            late_candidates = self.bot.recommendation_candidates("新宿 現在營業中 拉麵", intent=now_intent)
            self.assertEqual([r.id for r in late_candidates], [closed_day.id, unknown_hours.id])
            self.assertNotIn(open_day.id, [r.id for r in late_candidates])

        # Sunday open check: open_day (proven open Sun) > unknown_hours (None); closed_day (Sunday holiday) excluded.
        sun_intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 週日有開 拉麵")
        )
        sun_candidates = self.bot.recommendation_candidates("新宿 週日有開 拉麵", intent=sun_intent)
        self.assertEqual([r.id for r in sun_candidates], [open_day.id, unknown_hours.id])
        self.assertNotIn(closed_day.id, [r.id for r in sun_candidates])

        with patch.object(self.bot, "infer_recommendation_intent", return_value=sun_intent):
            sun_text = self.bot.build_recommendation_response("新宿 週日有開 拉麵")
        self.assertTrue(sun_text.startswith(f"我會先選：**{open_day.name}**"))
        self.assertNotIn(closed_day.name, sun_text)
        self.assert_no_meta(sun_text)

        # Even if AI puts unknown_hours first on a broad query, proven-open shop ranks first.
        unknown_curry = self.add_shop("未知咖哩", category="咖哩", area="新宿", business_hours_text=None)
        broad_now_intent = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("新宿 現在營業中")
        )
        with patch.object(self.bot, "current_tokyo_now", return_value=wed_13), patch.object(
            self.bot, "infer_recommendation_intent", return_value=broad_now_intent
        ), patch.object(
            self.bot,
            "rank_recommendations_with_ai",
            return_value=[(unknown_curry, "咖哩參考"), (open_day, "白天有開")],
        ):
            broad_text = self.bot.build_recommendation_response("新宿 現在營業中")
        self.assertTrue(broad_text.startswith(f"我會先選：**{open_day.name}**"))
        self.assertLess(broad_text.index(open_day.name), broad_text.index(unknown_curry.name))
        self.assertNotIn(closed_day.name, broad_text)
        self.assert_no_meta(broad_text)

    def test_patrol_limit_clamping_empty_summary_and_paused_status(self) -> None:
        self.assertIn("目前沒有含食べログ網址", self.bot.format_patrol_tabelog_summary(self.bot.patrol_tabelog_data(limit=5)))

        for i in range(18):
            self.add_shop(f"巡檢店{i:02d}", tabelog_url=f"https://tabelog.com/tokyo/A1304/A130401/{14000000 + i}/")

        with patch.object(
            self.bot, "check_tabelog_status", return_value=TabelogStatusResult(status="paused", badge_text="掲載保留")
        ), patch.object(self.bot, "fetch_tabelog_coordinates", return_value=None):
            summary_min = self.bot.patrol_tabelog_data(limit=0)
            summary_max = self.bot.patrol_tabelog_data(limit=50)

        self.assertEqual(summary_min["checked"], 1)
        self.assertEqual(len(summary_min["paused"]), 1)
        self.assertEqual(summary_max["checked"], 15)
        formatted = self.bot.format_patrol_tabelog_summary(summary_min)
        self.assertIn("【掲載保留】", formatted)

    def test_natural_chat_routing_and_followup_carry_status_and_hours_filters(self) -> None:
        self.add_shop("新宿口袋拉麵", category="拉麵", area="新宿", visit_status="wishlist", business_hours_text="11:00-22:00")
        for text in ("新宿 想去", "新宿 現在營業中", "週日有開"):
            with self.subTest(text=text), patch.object(self.bot, "send_recommendations", new=AsyncMock()) as rec, patch.object(
                self.bot, "send_search_results", new=AsyncMock()
            ) as search:
                target = SimpleNamespace(reply=AsyncMock())
                asyncio.run(self.bot.route_mention_text(target, text))
                rec.assert_awaited_once()
                search.assert_not_awaited()

        self.assertTrue(self.bot.is_short_followup_answer("想去"))
        self.assertTrue(self.bot.is_short_followup_answer("現在營業中"))
        self.assertTrue(self.bot.is_short_followup_answer("週日有開"))
        self.assertFalse(self.bot.has_recommendation_constraints("謝謝你喔"))

        prior = self.bot.RecommendationContext(
            request="新宿 想去",
            intent={
                "area_terms": ["新宿"],
                "food_terms": [],
                "scene_terms": [],
                "exclude_terms": [],
                "budget": None,
                "visit_status": "wishlist",
                "open_now": False,
                "open_sunday": False,
            },
            bot_message_id=100,
            created_at=0.0,
            last_bot_reply="今天比較想吃哪一種料理？",
            awaiting_followup=True,
        )
        local = self.bot.sanitize_recommendation_intent(
            self.bot.rule_based_recommendation_intent("拉麵 現在營業中")
        )
        _, merged = self.bot.merge_followup_request(prior, "拉麵 現在營業中", local)
        self.assertEqual(merged["area_terms"], ["新宿"])
        self.assertIn("拉麵", merged["food_terms"])
        self.assertEqual(merged["visit_status"], "wishlist")
        self.assertTrue(merged["open_now"])
        self.assertFalse(merged["open_sunday"])


if __name__ == "__main__":
    unittest.main()
