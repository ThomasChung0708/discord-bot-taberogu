"""Offline Wave 8 behavioral tests for saved-card quick actions, shortlist map links, and unfurl events."""

from __future__ import annotations

import ast
import asyncio
from contextlib import ExitStack
import importlib
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

import bot_views
from db import RestaurantDB
from hours_parser import serialize_business_hours
import recommend_views

ROOT = Path(__file__).resolve().parents[1]


def make_interaction(
    *,
    user_id: int = 7,
    user_name: str = "小明",
    channel_id: int = 111,
    channel_name: str = "食べログ",
    message: SimpleNamespace | None = None,
    done: bool = False,
) -> SimpleNamespace:
    response = SimpleNamespace(
        is_done=Mock(return_value=done),
        send_message=AsyncMock(),
        send_modal=AsyncMock(),
        edit_message=AsyncMock(),
    )

    async def _defer(**kwargs) -> None:
        response.is_done.return_value = True

    response.defer = AsyncMock(side_effect=_defer)
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, display_name=user_name, name="xiaoming"),
        channel_id=channel_id,
        channel=SimpleNamespace(id=channel_id, name=channel_name),
        message=message,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class Wave8DiscordUxAndUnfurlTests(unittest.IsolatedAsyncioTestCase):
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
                    "DISCORD_TOKEN": "offline-w8-token",
                    "OPENAI_API_KEY": "offline-w8-key",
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
        self.db = RestaurantDB(str(Path(case.name) / "case.sqlite3"))
        self.case_stack = ExitStack()
        self.addCleanup(self.case_stack.close)
        self.case_stack.enter_context(patch.object(self.bot, "db", self.db))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_IDS", {111}))
        self.case_stack.enter_context(patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_NAMES", {"食べログ"}))
        self.case_stack.enter_context(patch.object(self.bot, "PUBLIC_MAP_URL", "https://food.example/map"))
        self.case_stack.enter_context(patch.object(self.bot, "PUBLIC_WEB_URL", "https://food.example"))
        self.bot._pending_unfurl_events.clear()

    def add_full_shop(self, *, name: str = "麵屋測試", visit_status: str = "wishlist"):
        hours_text = "月〜土 11:00～22:00"
        hours_json = serialize_business_hours(hours_text)
        rid = self.db.add_restaurant(
            name=name,
            category="拉麵",
            area="新宿",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/13000001/",
            google_maps_url="https://maps.google.com/?q=ramen",
            image_url="/uploads/restaurants/ramen.jpg",
            comments="濃厚魚介豚骨",
            keywords=["魚介", "沾麵"],
            source_channel_id=111,
            source_message_id=2001,
            created_by="auto-save",
            recommended_by="小林",
            lunch_budget_text="￥1,000～￥1,999",
            lunch_budget_min=1000,
            lunch_budget_max=1999,
            dinner_budget_text="￥2,000～￥2,999",
            dinner_budget_min=2000,
            dinner_budget_max=2999,
            price_updated_at="2026-12-01T10:00:00+00:00",
            business_hours_text=hours_text,
            business_hours_updated_at="2026-12-01T10:00:00+00:00",
            business_hours_json=hours_json,
            visit_status=visit_status,
            latitude=35.689592,
            longitude=139.700413,
            tabelog_status="paused",
            tabelog_status_checked_at="2026-12-10T08:00:00+00:00",
        )
        shop = self.db.get(rid)
        assert shop is not None
        return shop

    def test_module_import_boundaries_and_shortlist_url_builder(self) -> None:
        for filename in ("bot_views.py", "recommend_views.py"):
            tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertNotIn("bot", imported)
            self.assertNotIn("dotenv", imported)

        self.assertEqual(
            recommend_views.build_shortlist_map_url("https://food.example/map", [12, 35, 12, 63]),
            "https://food.example/map?ids=12,35,63",
        )
        self.assertEqual(
            recommend_views.build_shortlist_map_url("https://food.example/map?shop=9&view=all", [0, -1, True, 7, 9]),
            "https://food.example/map?view=all&ids=7,9",
        )
        self.assertIsNone(recommend_views.build_shortlist_map_url("javascript:alert(1)", [1, 2]))
        self.assertIsNone(recommend_views.build_shortlist_map_url("", [1, 2]))
        self.assertIsNone(recommend_views.build_shortlist_map_url("https://food.example/map", [0, -5, False]))

    async def test_1_raw_message_edit_wakes_unfurl_immediately_and_cleans_up_on_all_outcomes(self) -> None:
        msg_id = 777001
        unfurled_embed = SimpleNamespace(title="台湾茶房 e～one (大宮/台湾料理)")
        refetched_msg = SimpleNamespace(id=msg_id, embeds=[unfurled_embed])
        fetch_mock = AsyncMock(return_value=refetched_msg)
        initial_msg = SimpleNamespace(
            id=msg_id,
            embeds=[],
            channel=SimpleNamespace(fetch_message=fetch_mock),
        )

        async def trigger_edit() -> None:
            await asyncio.sleep(0.02)
            # Empty embeds payload should NOT wake the waiter early.
            await self.bot.on_raw_message_edit(SimpleNamespace(message_id=msg_id, data={"embeds": []}))
            self.assertIn(msg_id, self.bot._pending_unfurl_events)
            self.assertFalse(self.bot._pending_unfurl_events[msg_id].is_set())
            await asyncio.sleep(0.01)
            await self.bot.on_raw_message_edit(
                SimpleNamespace(message_id=msg_id, data={"embeds": [{"title": "台湾茶房 e～one"}]})
            )

        started = time.monotonic()
        edit_task = asyncio.create_task(trigger_edit())
        try:
            result = await self.bot._refetch_message_with_embeds(initial_msg, delays=(10.0,))
        finally:
            await edit_task
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.2, f"Expected immediate wakeup under 0.2s, took {elapsed:.3f}s")
        self.assertIs(result, refetched_msg)
        fetch_mock.assert_awaited_once_with(msg_id)
        self.assertNotIn(msg_id, self.bot._pending_unfurl_events)

        # Timeout path cleans up pending event map.
        timeout_id = 777002
        empty_fetch = AsyncMock(return_value=SimpleNamespace(id=timeout_id, embeds=[]))
        timeout_msg = SimpleNamespace(id=timeout_id, embeds=[], channel=SimpleNamespace(fetch_message=empty_fetch))
        timeout_res = await self.bot._refetch_message_with_embeds(timeout_msg, delays=(0.01, 0.01))
        self.assertEqual(empty_fetch.await_count, 2)
        self.assertEqual(timeout_res.embeds, [])
        self.assertNotIn(timeout_id, self.bot._pending_unfurl_events)

        # Caught HTTP/OS exception path cleans up pending event map.
        err_id = 777003
        oserr_fetch = AsyncMock(side_effect=OSError("network down"))
        err_msg = SimpleNamespace(id=err_id, embeds=[], channel=SimpleNamespace(fetch_message=oserr_fetch))
        err_res = await self.bot._refetch_message_with_embeds(err_msg, delays=(0.01,))
        self.assertIs(err_res, err_msg)
        self.assertNotIn(err_id, self.bot._pending_unfurl_events)

        # Uncaught exception path also cleans up pending event map.
        crash_id = 777004
        crash_fetch = AsyncMock(side_effect=RuntimeError("boom"))
        crash_msg = SimpleNamespace(id=crash_id, embeds=[], channel=SimpleNamespace(fetch_message=crash_fetch))
        with self.assertRaises(RuntimeError):
            await self.bot._refetch_message_with_embeds(crash_msg, delays=(0.01,))
        self.assertNotIn(crash_id, self.bot._pending_unfurl_events)

    async def test_2_store_persists_visit_status_and_attaches_saved_action_view_to_replies(self) -> None:
        visited_result = SimpleNamespace(
            name="已踩點拉麵",
            category="拉麵",
            area="渋谷",
            tabelog_url="https://tabelog.com/tokyo/A1303/A130301/13000010/",
            google_maps_url=None,
            image_url=None,
            comments="剛剛吃完超滿足",
            keywords=["拉麵"],
            post_kind="single_restaurant",
            reason="",
            visit_status="visited",
        )
        rid, stored = self.bot._store_extracted_restaurant(
            visited_result,
            source_channel_id=111,
            source_message_id=3001,
            created_by="auto-save",
            recommended_by="Alice",
        )
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.id, rid)
        self.assertEqual(stored.visit_status, "visited")

        # Default fallback when result lacks visit_status attribute.
        minimal_result = SimpleNamespace(
            name="口袋咖哩",
            category="咖哩",
            area="池袋",
            tabelog_url=None,
            google_maps_url=None,
            image_url=None,
            comments="想去試試",
            keywords=["咖哩"],
            post_kind="single_restaurant",
            reason="",
        )
        _, default_stored = self.bot._store_extracted_restaurant(
            minimal_result,
            source_channel_id=111,
            source_message_id=3002,
            created_by="auto-save",
            recommended_by="Bob",
        )
        assert default_stored is not None
        self.assertEqual(default_stored.visit_status, "wishlist")

        # auto_save_restaurant_from_message attaches SavedRestaurantActionView and binds reply message_id.
        sent_auto = SimpleNamespace(id=9101, edit=AsyncMock())
        msg = SimpleNamespace(
            id=4001,
            content="https://tabelog.com/tokyo/A1303/A130301/13000010/",
            channel=SimpleNamespace(id=111, name="食べログ"),
            author=SimpleNamespace(id=10, display_name="Alice", bot=False),
            embeds=[],
            attachments=[],
            reference=None,
            reply=AsyncMock(return_value=sent_auto),
        )
        with patch.object(self.bot, "snippets_for_target_message", AsyncMock(return_value=[SimpleNamespace(author="Alice", content=msg.content, attachment_urls=[])])), \
             patch.object(self.bot, "extract_restaurant", return_value=visited_result):
            await self.bot.auto_save_restaurant_from_message(msg)

        msg.reply.assert_awaited_once()
        auto_view = msg.reply.call_args.kwargs["view"]
        self.assertIsInstance(auto_view, bot_views.SavedRestaurantActionView)
        self.assertEqual(auto_view.message_id, 9101)
        self.assertEqual(auto_view.visit_button.label, "📌 改回想去")
        self.assertIsNotNone(auto_view.add_note_button)
        self.assertEqual(auto_view.map_link_button.url, f"https://food.example/map?shop={rid}")

        # save_extracted_restaurant also attaches SavedRestaurantActionView.
        sent_manual = SimpleNamespace(id=9102, edit=AsyncMock())
        interaction = make_interaction(user_name="Bob")
        interaction.followup.send = AsyncMock(return_value=sent_manual)
        with patch.object(self.bot, "extract_restaurant", return_value=minimal_result):
            await self.bot.save_extracted_restaurant(
                interaction=interaction,
                snippets=[SimpleNamespace(author="Bob", content="口袋咖哩", attachment_urls=[])],
                source_message_id=4002,
                recommended_by="Bob",
            )
        interaction.followup.send.assert_awaited_once()
        manual_view = interaction.followup.send.call_args.kwargs["view"]
        self.assertIsInstance(manual_view, bot_views.SavedRestaurantActionView)
        self.assertEqual(manual_view.message_id, 9102)
        self.assertEqual(manual_view.visit_button.label, "✅ 改標已吃過／留評")

    async def test_3_saved_action_view_visit_toggle_edit_preserves_fields_and_channel_guard(self) -> None:
        shop = self.add_full_shop(name="麵屋保存", visit_status="wishlist")
        saved_message = SimpleNamespace(id=8801, edit=AsyncMock(), flags=SimpleNamespace(ephemeral=False))
        view = self.bot.SavedRestaurantActionView(shop, message_id=8801)
        view.attach_message(saved_message)

        self.assertEqual(view.visit_button.label, "✅ 改標已吃過／留評")
        self.assertEqual(view.visit_button.style, discord.ButtonStyle.success)
        self.assertIsNone(view.add_note_button)
        self.assertEqual(view.edit_button.label, "✏️ 改分類／地區")
        self.assertEqual(view.map_link_button.label, "🗺️ 查看地圖")
        self.assertEqual(view.map_link_button.url, f"https://food.example/map?shop={shop.id}")

        # Disallowed channel rejected ephemerally across buttons.
        disallowed = make_interaction(channel_id=999, channel_name="general", message=saved_message)
        await view.visit_button.callback(disallowed)
        disallowed.response.send_modal.assert_not_awaited()
        self.assertTrue(disallowed.response.send_message.call_args.kwargs["ephemeral"])

        disallowed_edit = make_interaction(channel_id=999, channel_name="general", message=saved_message)
        await view.edit_button.callback(disallowed_edit)
        disallowed_edit.response.send_modal.assert_not_awaited()
        self.assertTrue(disallowed_edit.response.send_message.call_args.kwargs["ephemeral"])

        # Click "改標已吃過／留評" -> opens QuickVisitReviewModal -> submits with note (deduplicated).
        click_visit = make_interaction(user_name="阿華", message=saved_message)
        await view.visit_button.callback(click_visit)
        visit_modal = click_visit.response.send_modal.call_args.args[0]
        self.assertIsInstance(visit_modal, recommend_views.QuickVisitReviewModal)
        visit_modal.note._value = "湯頭濃郁，叉燒軟嫩"

        submit_1 = make_interaction(user_name="阿華", message=saved_message)
        submit_2 = make_interaction(user_name="阿華", message=saved_message)
        await visit_modal.on_submit(submit_1)
        await visit_modal.on_submit(submit_2)

        updated = self.db.get(shop.id)
        assert updated is not None
        self.assertEqual(updated.visit_status, "visited")
        matching_comments = [
            c for c in self.db.comments_for(shop.id)
            if c.comment == "湯頭濃郁，叉燒軟嫩" and c.created_by == "阿華" and c.source_message_id == 8801
        ]
        self.assertEqual(len(matching_comments), 1)
        self.assertEqual(view.visit_button.label, "📌 改回想去")
        self.assertEqual(view.visit_button.style, discord.ButtonStyle.secondary)
        self.assertIsNotNone(view.add_note_button)
        self.assertEqual(view.add_note_button.label, "💬 追加心得")
        saved_message.edit.assert_awaited()
        refreshed_embed = saved_message.edit.call_args.kwargs["embed"]
        self.assertIn("[已吃過]", refreshed_embed.title)

        # Click "💬 追加心得" while visited appends a second distinct note and keeps visited status.
        add_note_click = make_interaction(user_name="阿華", message=saved_message)
        await view.add_note_button.callback(add_note_click)
        note_modal = add_note_click.response.send_modal.call_args.args[0]
        note_modal.note._value = "加點味玉超讚"
        await note_modal.on_submit(make_interaction(user_name="阿華", message=saved_message))
        self.assertEqual(self.db.get(shop.id).visit_status, "visited")
        self.assertTrue(
            any(c.comment == "加點味玉超讚" and c.created_by == "阿華" for c in self.db.comments_for(shop.id))
        )

        # Click "改分類／地區" -> opens SavedRestaurantEditModal -> preserves all other fields & offloads DB.
        saved_message.edit.reset_mock()
        click_edit = make_interaction(user_name="阿華", message=saved_message)
        await view.edit_button.callback(click_edit)
        edit_modal = click_edit.response.send_modal.call_args.args[0]
        self.assertIsInstance(edit_modal, bot_views.SavedRestaurantEditModal)
        self.assertEqual(edit_modal.category_input.default, shop.category)
        self.assertEqual(edit_modal.area_input.default, "新宿")
        self.assertEqual(edit_modal.category_input.max_length, 60)
        self.assertEqual(edit_modal.area_input.max_length, 60)
        self.assertTrue(edit_modal.category_input.required)
        self.assertFalse(edit_modal.area_input.required)

        edit_modal.category_input._value = "居酒屋"
        edit_modal.area_input._value = "高田馬場"

        # Submitting edit modal from a disallowed channel must be rejected without DB changes.
        bad_modal_submit = make_interaction(channel_id=999, channel_name="general", message=saved_message)
        await edit_modal.on_submit(bad_modal_submit)
        self.assertTrue(bad_modal_submit.response.send_message.call_args.kwargs["ephemeral"])
        self.assertEqual(self.db.get(shop.id).category, shop.category)

        # Valid edit modal submission runs off the event loop and preserves all fields.
        loop_thread = threading.get_ident()
        call_threads: list[int] = []
        orig_update = self.bot.update_restaurant_category_area

        def tracked_update(rid: int, cat: str, area: str | None):
            call_threads.append(threading.get_ident())
            return orig_update(rid, cat, area)

        view._update_category_area_fn = tracked_update
        good_edit_submit = make_interaction(user_name="阿華", message=saved_message)
        await edit_modal.on_submit(good_edit_submit)

        self.assertTrue(call_threads and all(t != loop_thread for t in call_threads))
        after_edit = self.db.get(shop.id)
        assert after_edit is not None
        self.assertEqual(after_edit.category, "居酒屋・バー")
        self.assertEqual(after_edit.area, "高田馬場")
        self.assertEqual(after_edit.lunch_budget_text, shop.lunch_budget_text)
        self.assertEqual(after_edit.lunch_budget_min, shop.lunch_budget_min)
        self.assertEqual(after_edit.lunch_budget_max, shop.lunch_budget_max)
        self.assertEqual(after_edit.dinner_budget_text, shop.dinner_budget_text)
        self.assertEqual(after_edit.dinner_budget_min, shop.dinner_budget_min)
        self.assertEqual(after_edit.dinner_budget_max, shop.dinner_budget_max)
        self.assertEqual(after_edit.price_updated_at, shop.price_updated_at)
        self.assertEqual(after_edit.business_hours_text, shop.business_hours_text)
        self.assertEqual(after_edit.business_hours_json, shop.business_hours_json)
        self.assertEqual(after_edit.business_hours_updated_at, shop.business_hours_updated_at)
        self.assertEqual((after_edit.latitude, after_edit.longitude), (shop.latitude, shop.longitude))
        self.assertEqual(after_edit.visit_status, "visited")
        self.assertEqual(after_edit.tabelog_status, "paused")
        self.assertEqual(after_edit.tabelog_status_checked_at, "2026-12-10T08:00:00+00:00")
        self.assertEqual(after_edit.recommended_by, "小林")
        self.assertEqual(after_edit.image_url, "/uploads/restaurants/ramen.jpg")
        self.assertIn("魚介", after_edit.keywords)
        self.assertIn("魚介", after_edit.tags)
        self.assertIn("湯頭濃郁，叉燒軟嫩", after_edit.comments)

        good_edit_submit.followup.send.assert_awaited_once()
        self.assertEqual(
            good_edit_submit.followup.send.call_args.args[0],
            "已更新 **麵屋保存** 的分類與地區。",
        )
        self.assertTrue(good_edit_submit.followup.send.call_args.kwargs["ephemeral"])
        saved_message.edit.assert_awaited_once()
        edit_embed_fields = {f.name: f.value for f in saved_message.edit.call_args.kwargs["embed"].fields}
        self.assertEqual(edit_embed_fields["分類"], "居酒屋・バー")
        self.assertEqual(edit_embed_fields["地區"], "高田馬場")

        # Click "改回想去" -> toggles back to wishlist and updates button & embed.
        toggle_click = make_interaction(user_name="阿華", message=saved_message)
        await view.visit_button.callback(toggle_click)
        toggled = self.db.get(shop.id)
        assert toggled is not None
        self.assertEqual(toggled.visit_status, "wishlist")
        self.assertEqual(view.visit_button.label, "✅ 改標已吃過／留評")
        self.assertIsNone(view.add_note_button)
        toggle_click.response.edit_message.assert_awaited_once()
        toggled_embed = toggle_click.response.edit_message.call_args.kwargs["embed"]
        self.assertNotIn("[已吃過]", toggled_embed.title)

        # Timeout disables all buttons.
        await view.on_timeout()
        self.assertTrue(all(item.disabled for item in view.children))

    async def test_4_recommendation_action_view_renders_and_updates_shortlist_map_link(self) -> None:
        shops = [self.add_full_shop(name=f"候選店{i}") for i in range(1, 6)]
        reply = bot_views.RecommendationReply(
            content="初始推薦",
            candidates=shops,
            shown=shops[:3],
            japanese=False,
            cards={s.id: f"卡片 {s.name}" for s in shops},
        )
        _, view = self.bot.recommendation_delivery(
            reply,
            "新宿 拉麵",
            owner_id=7,
            channel_id=111,
            public_map_url="https://food.example/map",
        )
        self.assertIsInstance(view, bot_views.BotRecommendationActionView)
        assert view is not None
        view.message_id = 5501

        expected_first = f"https://food.example/map?ids={shops[0].id},{shops[1].id},{shops[2].id}"
        self.assertIsNotNone(view.shortlist_map_button)
        self.assertEqual(view.shortlist_map_button.label, "🗺️ 開啟推薦地圖")
        self.assertEqual(view.shortlist_map_button.style, discord.ButtonStyle.link)
        self.assertEqual(view.shortlist_map_button.url, expected_first)

        # Reroll updates ?ids= URL to the next batch.
        reroll_click = make_interaction(user_id=7, channel_id=111, message=SimpleNamespace(id=5501))
        await view.reroll_button.callback(reroll_click)
        expected_second = f"https://food.example/map?ids={shops[3].id},{shops[4].id}"
        self.assertEqual(view.state.current_ids, [shops[3].id, shops[4].id])
        self.assertEqual(view.shortlist_map_button.url, expected_second)
        reroll_click.edit_original_response.assert_awaited_once()
        self.assertIs(reroll_click.edit_original_response.call_args.kwargs["view"], view)

        # Japanese label check.
        ja_reply = bot_views.RecommendationReply(
            content="おすすめ",
            candidates=shops[:2],
            shown=shops[:2],
            japanese=True,
            cards={s.id: f"カード {s.name}" for s in shops[:2]},
        )
        _, ja_view = self.bot.recommendation_delivery(
            ja_reply,
            "新宿 ラーメン",
            owner_id=7,
            channel_id=111,
            public_map_url="https://food.example/map",
        )
        assert ja_view is not None
        self.assertEqual(ja_view.shortlist_map_button.label, "🗺️ 候補を地図で見る")
        self.assertEqual(
            ja_view.shortlist_map_button.url,
            f"https://food.example/map?ids={shops[0].id},{shops[1].id}",
        )

        # Unsafe URL omits the shortlist button.
        _, unsafe_view = self.bot.recommendation_delivery(
            reply,
            "新宿 拉麵",
            owner_id=7,
            channel_id=111,
            public_map_url="javascript:alert(1)",
        )
        assert unsafe_view is not None
        self.assertIsNone(unsafe_view.shortlist_map_button)


if __name__ == "__main__":
    unittest.main()
