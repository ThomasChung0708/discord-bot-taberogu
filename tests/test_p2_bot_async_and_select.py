"""Behavior tests for async offloading in bot.py and >25 restaurant UI pagination."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import importlib
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

from db import RestaurantDB
from extractor import ExtractionResult, MessageSnippet


class BotAsyncAndSelectTests(unittest.TestCase):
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
        self.bot_user = SimpleNamespace(id=999, bot=True)
        self.case_stack.enter_context(
            patch.object(self.bot.client._connection, "user", self.bot_user)
        )

    def add_restaurant(self, index: int, **overrides) -> int:
        values = dict(
            name=f"測試名店{index:02d}",
            category="拉麵" if index % 2 else "燒肉",
            area=f"地區{index:02d}",
            tabelog_url=f"https://tabelog.com/tokyo/{index}/",
            google_maps_url=f"https://maps.google.com/?q=shop{index}",
            comments=f"原始評論 {index}",
            keywords=[f"kw{index:02d}"],
            source_channel_id=111,
            source_message_id=1000 + index,
            created_by="tester",
            recommended_by="推薦人",
        )
        values.update(overrides)
        return self.db.add_restaurant(**values)

    def seed_restaurants(self, count: int, **overrides) -> list[int]:
        return [self.add_restaurant(i, **overrides) for i in range(1, count + 1)]

    def run_blocking_offload_check(self, coroutine_factory, patch_target: str, return_value):
        """Assert a handler runs patch_target off the event-loop thread without blocking ticks."""

        async def scenario():
            loop_thread = threading.get_ident()
            entered = threading.Event()
            release = threading.Event()
            worker_threads: list[int] = []

            def blocking_stub(*args, **kwargs):
                worker_threads.append(threading.get_ident())
                entered.set()
                released = release.wait(timeout=3.0)
                if not released:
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

    def test_save_extracted_restaurant_offloads_extract_restaurant(self) -> None:
        result = ExtractionResult(
            name="非同步拉麵",
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/async1/",
            google_maps_url="https://maps.google.com/?q=async1",
            image_url=None,
            comments="不卡事件迴圈",
            keywords=["拉麵"],
            reason="",
        )
        interaction = SimpleNamespace(
            channel_id=123,
            user=SimpleNamespace(display_name="tester"),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        snippets = [MessageSnippet(author="tester", content="https://tabelog.com/tokyo/async1/", attachment_urls=[])]

        mocked = self.run_blocking_offload_check(
            lambda: self.bot.save_extracted_restaurant(
                interaction=interaction,
                snippets=snippets,
                source_message_id=456,
                recommended_by="tester",
            ),
            "extract_restaurant",
            result,
        )

        mocked.assert_called_once()
        interaction.followup.send.assert_awaited_once()
        saved = self.db.search("非同步拉麵")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].area, "新宿")

    def test_save_extracted_restaurant_timeout_error_preserved_across_thread(self) -> None:
        interaction = SimpleNamespace(
            channel_id=123,
            user=SimpleNamespace(display_name="tester"),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        snippets = [MessageSnippet(author="tester", content="https://tabelog.com/tokyo/slow/", attachment_urls=[])]

        with patch.object(self.bot, "extract_restaurant", side_effect=TimeoutError("slow")):
            asyncio.run(
                self.bot.save_extracted_restaurant(
                    interaction=interaction,
                    snippets=snippets,
                    source_message_id=456,
                )
            )

        interaction.followup.send.assert_awaited_once()
        self.assertIn("逾時", interaction.followup.send.call_args.args[0])
        self.assertTrue(interaction.followup.send.call_args.kwargs["ephemeral"])

    def test_send_recommendation_interaction_offloads_intent_and_response(self) -> None:
        fake_intent = {"area_terms": ["新宿"], "food_terms": ["拉麵"], "scene_terms": [], "exclude_terms": [], "budget": None}

        for target_name, other_name, other_val, target_val in [
            ("infer_recommendation_intent", "build_recommendation_response", "推薦結果 A", fake_intent),
            ("build_recommendation_response", "infer_recommendation_intent", fake_intent, "推薦結果 B"),
        ]:
            with self.subTest(offloaded=target_name):
                interaction = SimpleNamespace(
                    guild_id=None,
                    channel_id=10,
                    user=SimpleNamespace(id=1),
                    response=SimpleNamespace(defer=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=501))),
                )
                with patch.object(self.bot, other_name, return_value=other_val):
                    self.run_blocking_offload_check(
                        lambda: self.bot.send_recommendation_interaction(interaction, "新宿 拉麵"),
                        target_name,
                        target_val,
                    )
                expected_reply = target_val if target_name == "build_recommendation_response" else other_val
                self.assertEqual(interaction.followup.send.call_args.args[0], expected_reply)
                ctx = self.bot.load_recommendation_context(1, 10)
                self.assertIsNotNone(ctx)
                self.assertEqual(ctx.last_bot_reply, expected_reply)

    def test_send_recommendations_offloads_fresh_and_followup_paths(self) -> None:
        fake_intent = {
            "area_terms": ["池袋"],
            "food_terms": ["拉麵"],
            "scene_terms": [],
            "exclude_terms": [],
            "budget": None,
            "expanded_terms": ["拉麵"],
        }
        prior = self.bot.RecommendationContext(
            request="找 池袋 晚餐",
            intent={"area_terms": ["池袋"], "food_terms": [], "scene_terms": ["晚餐"], "exclude_terms": [], "budget": None},
            bot_message_id=100,
            created_at=0.0,
            last_bot_reply="今天比較想吃哪一種料理？",
            awaiting_followup=True,
        )

        for use_context in (False, True):
            for target_name, other_name, other_val, target_val in [
                ("infer_recommendation_intent", "build_recommendation_response", "推薦清單 1", fake_intent),
                ("build_recommendation_response", "infer_recommendation_intent", fake_intent, "推薦清單 2"),
            ]:
                with self.subTest(use_context=use_context, offloaded=target_name):
                    status = SimpleNamespace(id=200, edit=AsyncMock())
                    message = SimpleNamespace(
                        author=SimpleNamespace(id=7),
                        channel=SimpleNamespace(id=20),
                        guild=None,
                        content="<@999> 想吃拉麵",
                        reply=AsyncMock(return_value=status),
                    )
                    kwargs = {"context": prior} if use_context else {}
                    with patch.object(self.bot, other_name, return_value=other_val):
                        self.run_blocking_offload_check(
                            lambda: self.bot.send_recommendations(message, "想吃拉麵", **kwargs),
                            target_name,
                            target_val,
                        )
                    expected_reply = target_val if target_name == "build_recommendation_response" else other_val
                    status.edit.assert_awaited_once()
                    self.assertEqual(status.edit.call_args.kwargs["content"], expected_reply)

    def test_enrich_prices_handlers_offload_enrich_prices_data(self) -> None:
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        mocked = self.run_blocking_offload_check(
            lambda: self.bot.enrich_prices.callback(interaction, limit=7),
            "enrich_prices_data",
            "價格補抓完成",
        )
        mocked.assert_called_once_with(7)
        interaction.followup.send.assert_awaited_once_with("價格補抓完成", ephemeral=True)

        status = SimpleNamespace(edit=AsyncMock())
        message = SimpleNamespace(reply=AsyncMock(return_value=status))
        mocked_msg = self.run_blocking_offload_check(
            lambda: self.bot.enrich_prices_from_message(message, "補價格 3"),
            "enrich_prices_data",
            "訊息價格補抓完成",
        )
        mocked_msg.assert_called_once_with(3)
        status.edit.assert_awaited_once_with(content="訊息價格補抓完成")

    def test_sync_google_sheet_handlers_offload_sync_google_sheet_data(self) -> None:
        status = SimpleNamespace(edit=AsyncMock())
        message = SimpleNamespace(reply=AsyncMock(return_value=status))
        self.run_blocking_offload_check(
            lambda: self.bot.sync_google_sheet_from_message(message),
            "sync_google_sheet_data",
            "已同步 30 筆餐廳",
        )
        status.edit.assert_awaited_once_with(content="已同步 30 筆餐廳")

        interaction = SimpleNamespace(followup=SimpleNamespace(send=AsyncMock()))
        self.run_blocking_offload_check(
            lambda: self.bot.sync_google_sheet_to_discord(interaction),
            "sync_google_sheet_data",
            "已同步 30 筆餐廳 (slash)",
        )
        interaction.followup.send.assert_awaited_once_with("已同步 30 筆餐廳 (slash)", ephemeral=False)

    def test_backup_db_offloads_create_database_backup_and_cleans_temp_file(self) -> None:
        temp_backup = self.case_path / "temp_backup.sqlite3"
        temp_backup.write_bytes(b"sqlite-backup-bytes")
        interaction = SimpleNamespace(
            guild=object(),
            user=SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=True, administrator=False)),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
            self.run_blocking_offload_check(
                lambda: self.bot.backup_db.callback(interaction),
                "create_database_backup",
                temp_backup,
            )

        interaction.followup.send.assert_awaited_once()
        sent_file = interaction.followup.send.call_args.kwargs["file"]
        self.assertIsInstance(sent_file, discord.File)
        self.assertTrue(sent_file.filename.startswith("restaurants_backup_"))
        sent_file.close()
        self.assertFalse(temp_backup.exists())

    def test_comment_select_view_paginates_and_appends_to_restaurant_past_25(self) -> None:
        self.seed_restaurants(32)
        ordered_ids = [r.id for r in self.db.all()]
        target_id = ordered_ids[29]  # 30th item in db.all() order (past Discord's 25-option cap)
        comment_message = SimpleNamespace(
            id=88888,
            content="第 30 間超好吃！",
            attachments=[],
            author=SimpleNamespace(display_name="評論者"),
        )
        open_interaction = SimpleNamespace(
            user=SimpleNamespace(display_name="操作者"),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        async def scenario() -> None:
            with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
                await self.bot.save_comment_from_message.callback(open_interaction, comment_message)

            open_interaction.response.send_message.assert_awaited_once()
            view = open_interaction.response.send_message.call_args.kwargs["view"]
            self.assertIsInstance(view, self.bot.CommentRestaurantSelectView)
            self.assertEqual(len(view.select.options), 25)
            self.assertEqual([int(option.value) for option in view.select.options], ordered_ids[:25])
            self.assertTrue(view.previous_button.disabled)
            self.assertFalse(view.next_button.disabled)
            self.assertIn("第 1/2 頁", open_interaction.response.send_message.call_args.args[0])

            next_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await view.next_button.callback(next_interaction)
            next_interaction.response.edit_message.assert_awaited_once()
            self.assertEqual(view.page, 1)
            self.assertEqual(len(view.select.options), 7)
            self.assertFalse(view.previous_button.disabled)
            self.assertTrue(view.next_button.disabled)
            page2_values = [int(option.value) for option in view.select.options]
            self.assertEqual(page2_values, ordered_ids[25:])
            self.assertIn(target_id, page2_values)

            prev_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await view.previous_button.callback(prev_interaction)
            self.assertEqual(view.page, 0)
            self.assertEqual(len(view.select.options), 25)
            await view.next_button.callback(next_interaction)

            select_interaction = SimpleNamespace(
                response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            with patch.object(view.select, "_values", [str(target_id)]):
                await view.select.callback(select_interaction)

            select_interaction.response.edit_message.assert_awaited_once_with(content="已追加評論。", view=None)
            select_interaction.followup.send.assert_awaited_once()
            comments = [item.comment for item in self.db.comments_for(target_id)]
            self.assertTrue(any("第 30 間超好吃！" in comment for comment in comments))

        asyncio.run(scenario())

    def test_comment_select_view_search_modal_filters_and_resets_safely(self) -> None:
        self.seed_restaurants(32)
        restaurants = self.db.all()
        target = restaurants[30]  # 31st item in db.all() order (not on page 1)

        async def scenario() -> None:
            view = self.bot.CommentRestaurantSelectView(restaurants, "評論者: 隱藏名店", "操作者", 99999)

            search_interaction = SimpleNamespace(response=SimpleNamespace(send_modal=AsyncMock()))
            await view.search_button.callback(search_interaction)
            search_interaction.response.send_modal.assert_awaited_once()
            modal = search_interaction.response.send_modal.call_args.args[0]
            self.assertIsInstance(modal, self.bot.CommentRestaurantSearchModal)

            modal.keyword._value = target.area
            submit_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await modal.on_submit(submit_interaction)
            submit_interaction.response.edit_message.assert_awaited_once()
            self.assertIsNotNone(view.select)
            self.assertEqual([int(opt.value) for opt in view.select.options], [target.id])
            self.assertIsNotNone(view.clear_button)

            modal_miss = self.bot.CommentRestaurantSearchModal(view)
            modal_miss.keyword._value = "完全不存在的店名XYZ"
            miss_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await modal_miss.on_submit(miss_interaction)
            self.assertIsNone(view.select)
            self.assertIn("找不到符合", miss_interaction.response.edit_message.call_args.kwargs["content"])
            self.assertIsNotNone(view.clear_button)

            clear_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await view.clear_button.callback(clear_interaction)
            self.assertIsNotNone(view.select)
            self.assertEqual(len(view.filtered_restaurants), 32)
            self.assertEqual(len(view.select.options), 25)
            self.assertIsNone(view.clear_button)

        asyncio.run(scenario())

    def test_comment_select_view_small_list_stays_minimal(self) -> None:
        self.seed_restaurants(5)

        async def scenario() -> None:
            view = self.bot.CommentRestaurantSelectView(self.db.all(), "評論", "操作者", 123)
            self.assertEqual(view.prompt_content(), "要把這則評論追加到哪間餐廳？")
            self.assertIsNotNone(view.select)
            self.assertEqual(len(view.select.options), 5)
            self.assertIsNone(view.previous_button)
            self.assertIsNone(view.next_button)

        asyncio.run(scenario())

    def test_list_restaurants_paginates_past_25_and_respects_2000_char_limit(self) -> None:
        self.seed_restaurants(32)
        ordered_ids = [r.id for r in self.db.all()]
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))

        async def scenario() -> None:
            with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
                await self.bot.list_restaurants.callback(interaction)

            interaction.response.send_message.assert_awaited_once()
            page1_text = interaction.response.send_message.call_args.args[0]
            view = interaction.response.send_message.call_args.kwargs["view"]
            self.assertIsInstance(view, self.bot.RestaurantListView)
            self.assertLessEqual(len(page1_text), 2000)
            self.assertTrue(view.previous_page.disabled)
            self.assertFalse(view.next_page.disabled)
            self.assertIn(f"ID {ordered_ids[0]}:", page1_text)
            self.assertNotIn(f"ID {ordered_ids[25]}:", page1_text)

            next_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await view.next_page.callback(next_interaction)
            page2_text = next_interaction.response.edit_message.call_args.kwargs["content"]
            self.assertLessEqual(len(page2_text), 2000)
            self.assertFalse(view.previous_page.disabled)
            self.assertTrue(view.next_page.disabled)
            for rid in ordered_ids[25:]:
                self.assertIn(f"ID {rid}:", page2_text)

            prev_interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
            await view.previous_page.callback(prev_interaction)
            self.assertEqual(prev_interaction.response.edit_message.call_args.kwargs["content"], page1_text)

        asyncio.run(scenario())

    def test_list_restaurants_splits_long_names_under_2000_chars(self) -> None:
        ids = [
            self.add_restaurant(i, name=f"超長店名{i:02d}_" + ("美味拉麵專門店" * 16), area="東京都新宿區西新宿一丁目")
            for i in range(1, 31)
        ]
        pages = self.bot.paginate_restaurant_list(self.db.all())
        self.assertGreater(len(pages), 2)
        combined = "\n".join(pages)
        for page in pages:
            self.assertLessEqual(len(page), 2000)
        for rid in ids:
            self.assertIn(f"ID {rid}:", combined)

    def test_list_restaurants_small_list_sends_single_message_without_view(self) -> None:
        ids = self.seed_restaurants(3)
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))

        async def scenario() -> None:
            with patch.object(self.bot, "reject_disallowed_interaction_channel", AsyncMock(return_value=False)):
                await self.bot.list_restaurants.callback(interaction)

            interaction.response.send_message.assert_awaited_once()
            self.assertNotIn("view", interaction.response.send_message.call_args.kwargs)
            content = interaction.response.send_message.call_args.args[0]
            for rid in ids:
                self.assertIn(f"ID {rid}:", content)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
