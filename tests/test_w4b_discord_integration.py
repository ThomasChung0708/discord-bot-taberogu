"""Offline Discord entry-point and persistence tests for the merged Wave 4 modules."""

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
from unittest.mock import AsyncMock, Mock, patch

import discord

from db import RestaurantDB
from hours_parser import TOKYO_TZ, serialize_business_hours


class DiscordIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.root = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.stack.enter_context(patch.dict(os.environ, {
            "DB_PATH": str(cls.root / "startup.sqlite3"),
            "DISCORD_TOKEN": "offline-token", "OPENAI_API_KEY": "offline-key",
        }))
        cls.stack.enter_context(patch("dotenv.load_dotenv"))
        cls.stack.enter_context(patch("openai.OpenAI"))
        previous = sys.modules.pop("bot", None)

        def restore():
            sys.modules.pop("bot", None)
            if previous is not None:
                sys.modules["bot"] = previous

        cls.stack.callback(restore)
        cls.bot = importlib.import_module("bot")
        cls.stack.callback(lambda: asyncio.run(cls.bot.client.close()))

    def setUp(self):
        self.stack_case = ExitStack()
        self.addCleanup(self.stack_case.close)
        path = Path(self.stack_case.enter_context(tempfile.TemporaryDirectory(dir=self.root)))
        self.db = RestaurantDB(str(path / "case.sqlite3"))
        for key, value in {
            "db": self.db, "recommendation_contexts": self.bot.OrderedDict(),
            "ALLOWED_TEXT_CHANNEL_IDS": {111}, "PUBLIC_MAP_URL": "https://food.example/map",
            "PUBLIC_WEB_URL": "https://food.example", "CHAT_MEMORY_ENABLED": False,
        }.items():
            self.stack_case.enter_context(patch.object(self.bot, key, value))
        self.bot_user = SimpleNamespace(id=999, bot=True)
        self.stack_case.enter_context(patch.object(self.bot.client._connection, "user", self.bot_user))
        self.create = self.stack_case.enter_context(patch.object(self.bot.openai_client.chat.completions, "create"))
        self.call_threads = []

        def complete(**kwargs):
            self.call_threads.append(threading.get_ident())
            data = json.loads(kwargs["messages"][-1]["content"])
            output = {"recommendations": [
                {"id": r["id"], "reason": "ID 999 資料庫 @everyone <@123456789012345678>"}
                for r in reversed(data["candidates"])
            ]} if "candidates" in data else {}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(output)))])

        self.create.side_effect = complete
        self.geocode = self.stack_case.enter_context(patch("extractor.geocode_place_coordinates", return_value=None))
        self.stack_case.enter_context(patch.object(self.bot, "current_tokyo_now", return_value=dt.datetime(2026, 12, 13, 12, tzinfo=TOKYO_TZ)))

    def shop(self, name, *, latitude=35.681236, longitude=139.767125, **overrides):
        idx = len(self.db.all()) + 1
        values = dict(
            name=name, category="拉麵", area="丸の内", tabelog_url=None, google_maps_url=None,
            comments="湯頭濃厚", keywords=["拉麵"], created_by="private-owner",
            source_channel_id=111, source_message_id=10000 + idx,
            latitude=latitude, longitude=longitude, visit_status="wishlist",
            lunch_budget_min=800, lunch_budget_max=1000,
            lunch_budget_text="800～1000円", business_hours_text="每日 11:00～22:00",
            business_hours_json=serialize_business_hours("每日 11:00～22:00"),
        )
        values.update(overrides)
        return self.db.get(self.db.add_restaurant(**values))

    def message(self, text, *, user=7, channel=111, reference=None):
        status = SimpleNamespace(id=800, edit=AsyncMock())
        return SimpleNamespace(
            id=700, content=f"<@999> {text}", clean_content=text, guild=None,
            channel=SimpleNamespace(id=channel, name="食べログ"),
            author=SimpleNamespace(id=user, bot=False, display_name="visitor"),
            mentions=[self.bot_user], reference=reference,
            reply=AsyncMock(return_value=status), status=status,
        )

    def interaction(self, *, user=7, channel=111, message_id=800):
        response = SimpleNamespace(is_done=Mock(return_value=False), send_message=AsyncMock(), send_modal=AsyncMock())

        async def defer(**kwargs):
            response.is_done.return_value = True

        response.defer = AsyncMock(side_effect=defer)
        return SimpleNamespace(
            response=response, followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=800))),
            edit_original_response=AsyncMock(), guild_id=None, channel_id=channel,
            channel=SimpleNamespace(id=channel, name="食べログ"),
            message=SimpleNamespace(id=message_id),
            user=SimpleNamespace(id=user, name="visitor", display_name="visitor"),
        )

    async def mention(self, request):
        message = self.message(request)
        await self.bot.on_message(message)
        return message.status.edit.call_args.kwargs

    def assert_public(self, text):
        for private in ("ID ", "資料庫", "候選", "private-owner", "source_message_id", "proximity_origin", "@everyone", "<@"):
            self.assertNotIn(private, text)
        self.assertLessEqual(len(text), 1900)

    def assert_no_mentions(self, call):
        self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_nearby_mention_keeps_nearest_order_over_ai_and_area_labels(self):
        far = self.shop("遠店", latitude=35.686)
        near = self.shop("近店", latitude=35.682)
        self.shop("沒座標", latitude=None, longitude=None)
        self.shop("已關閉", tabelog_status="closed")
        result = await self.mention("東京車站附近拉麵")
        self.assertEqual(result["view"].state.current_ids, [near.id, far.id])
        self.assertLess(result["content"].index("近店"), result["content"].index("遠店"))
        self.assertIn("步行約", result["content"])
        self.assertIn(f"https://food.example/map?shop={near.id}", result["content"])
        self.assertNotIn("沒座標", result["content"])
        self.assertNotIn("已關閉", result["content"])
        self.geocode.assert_not_called()
        self.assertEqual(self.create.call_count, 1)
        self.assert_public(result["content"])
        self.assertTrue(all(t != threading.get_ident() for t in self.call_threads))

    async def test_slash_japanese_distance_walk_limit_and_constraints_compose(self):
        wanted = self.shop("対象店", category="ラーメン", keywords=["ラーメン"])
        self.shop("予算超過", lunch_budget_min=5000, lunch_budget_max=6000)
        self.shop("訪問済み店", visit_status="visited")
        self.shop("遠すぎる", latitude=35.69)
        self.shop("別料理", category="壽司", keywords=["壽司"])
        self.shop("日曜休み", business_hours_text="日曜定休", business_hours_json=serialize_business_hours("日曜定休"))
        click = self.interaction()
        await self.bot.recommend.callback(click, "東京駅から徒歩5分以内 500m以内 ラーメン 1500円 行きたい 日曜営業 1軒")
        result = click.followup.send.call_args
        self.assertEqual(result.kwargs["view"].state.candidate_ids, [wanted.id])
        self.assertEqual(result.kwargs["view"].message_id, 800)
        self.assertIn("徒歩約", result.args[0])
        self.assertIn("地図で見る", result.args[0])
        self.assert_public(result.args[0])
        self.assert_no_mentions(result)
        self.assertEqual(self.create.call_count, 1)

    async def test_radius_and_quantity_are_not_treated_as_budget(self):
        wanted = self.shop("千円店")
        result = await self.mention("東京站附近 500公尺 步行10分鐘 拉麵 最近1間")
        self.assertEqual(result["view"].state.current_ids, [wanted.id])
        context = self.bot.load_recommendation_context(7, 111)
        self.assertIsNone(context.intent["budget"])

    async def test_fullwidth_and_metric_unit_forms_keep_budget_separate(self):
        wanted = self.shop("座標店")
        for request in ("東京駅付近 ５００ｍ以内 ラーメン", "東京站附近 500米 拉麵",
                        "東京駅の近く 0.5km以内 ラーメン", "東京駅の近く 500メートル以内 ラーメン"):
            self.bot.recommendation_contexts.clear()
            self.create.reset_mock()
            result = await self.mention(request)
            self.assertEqual(result["view"].state.current_ids, [wanted.id])
            self.assertIsNone(self.bot.load_recommendation_context(7, 111).intent["budget"])

    async def test_explicit_followup_retains_geo_then_new_area_replaces_it(self):
        self.shop("東京千円店")
        wanted = self.shop("東京八百円店", lunch_budget_max=800)
        shinjuku = self.shop("新宿店", area="新宿", latitude=35.689592, longitude=139.700413)
        await self.mention("東京站附近拉麵")
        self.create.reset_mock()
        message = self.message("預算900", reference=SimpleNamespace(message_id=800, resolved=None))
        await self.bot.on_message(message)
        result = message.status.edit.call_args.kwargs
        self.assertEqual(result["view"].state.candidate_ids, [wanted.id])
        self.assertIn("步行約", result["content"])
        self.assertEqual(self.create.call_count, 2)
        message = self.message("新宿 拉麵", reference=SimpleNamespace(message_id=800, resolved=None))
        await self.bot.on_message(message)
        result = message.status.edit.call_args.kwargs
        self.assertEqual(result["view"].state.current_ids, [shinjuku.id])
        self.assertNotIn("步行約", result["content"])

    async def test_geo_exclusions_keywords_open_now_and_radius_filter_before_limit(self):
        self.shop("一般店", keywords=["拉麵"])
        self.shop("最近但有辣", keywords=["拉麵", "家系", "辣"])
        self.shop("打烊店", keywords=["拉麵", "家系"], business_hours_text="每日 17:00～22:00",
                  business_hours_json=serialize_business_hours("每日 17:00～22:00"))
        wanted = self.shop("符合店", latitude=35.683, keywords=["拉麵", "家系"])
        self.shop("更遠店", latitude=35.70, keywords=["拉麵", "家系"])
        result = await self.mention("東京站附近500公尺 最近1間 家系 拉麵 不要辣 現在營業中")
        self.assertEqual(result["view"].state.candidate_ids, [wanted.id])
        self.assertNotIn("打烊店", result["content"])

    async def test_long_fields_leave_every_shown_shop_visible_and_bounded(self):
        for i in range(7):
            self.shop(f"長名店{i}" + "味" * 200, comments="湯頭" * 300,
                      tabelog_url="https://tabelog.com/" + "a" * 900,
                      lunch_budget_text="1000円" * 100)
        result = await self.mention("東京站附近拉麵")
        view = result["view"]
        for rid in view.state.current_ids:
            self.assertIn(self.db.get(rid).name[:30], result["content"])
        self.assert_public(result["content"])
        click = self.interaction()
        await view.reroll_button.callback(click)
        content = click.edit_original_response.call_args.kwargs["content"]
        for rid in view.state.current_ids:
            self.assertIn(self.db.get(rid).name[:30], content)
        self.assert_public(content)

    async def test_public_web_url_fallback_links_to_selected_shop(self):
        shop = self.shop("公開地圖店")
        with patch.object(self.bot, "PUBLIC_MAP_URL", ""):
            result = await self.mention("東京站附近拉麵")
        self.assertIn(f"https://food.example/map?shop={shop.id}", result["content"])

    async def test_unknown_place_uses_fallback_off_loop_and_failure_is_honest(self):
        self.shop("可查店")
        threads = []

        def geocode(query):
            threads.append(threading.get_ident())
            return 35.681236, 139.767125

        self.geocode.side_effect = geocode
        result = await self.mention("測試燈塔四乙附近拉麵")
        self.assertIn("可查店", result["content"])
        self.assertTrue(threads and all(t != threading.get_ident() for t in threads))
        self.bot.recommendation_contexts.clear()
        self.geocode.side_effect = RuntimeError("private service token")
        failed = await self.mention("不存在燈塔九丙附近拉麵")
        self.assertIn("無法確認", failed["content"])
        self.assertIsNone(failed["view"])
        self.assertNotIn("步行約", failed["content"])
        self.assertNotIn("private service", failed["content"])

    async def test_no_coordinate_or_no_eligible_match_has_no_relaxed_suggestion(self):
        self.shop("無座標", latitude=None, longitude=None)
        self.shop("已吃店", visit_status="visited")
        result = await self.mention("東京車站附近還沒去過拉麵")
        self.assertIn("未記錄座標", result["content"])
        self.assertIsNone(result["view"])
        self.assertNotIn("已吃店", result["content"])
        self.assertNotIn("步行約", result["content"])

    async def test_clear_single_turn_enriches_scenes_and_calls_openai_once(self):
        self.shop("午餐店", area="新宿")
        result = await self.mention("推薦 新宿 拉麵 午餐 預算1500")
        self.assertEqual(self.create.call_count, 1)
        payload = json.loads(self.create.call_args.kwargs["messages"][-1]["content"])
        self.assertIn("午餐", payload["interpreted_intent"]["scene_terms"])
        self.assertIn("candidates", payload)
        self.assert_public(result["content"])

    async def test_actual_multiturn_keeps_two_calls_and_previous_exchange_private(self):
        self.shop("拉麵店", area="新宿")
        await self.mention("推薦 新宿 拉麵")
        self.create.reset_mock()
        await self.mention("推薦 新宿 拉麵 午餐")
        self.assertEqual(self.create.call_count, 2)
        inference = json.loads(self.create.call_args_list[0].kwargs["messages"][-1]["content"])
        self.assertEqual(inference["previous_exchange"]["user_request"], "推薦 新宿 拉麵")
        self.create.reset_mock()
        other = self.message("推薦 新宿 拉麵", user=8)
        await self.bot.on_message(other)
        self.assertEqual(self.create.call_count, 1)
        ranking = json.loads(self.create.call_args.kwargs["messages"][-1]["content"])
        self.assertIsNone(ranking["previous_exchange"])

    async def test_unknown_residue_slang_and_memory_dependent_scene_keep_inference(self):
        self.shop("居酒屋", category="居酒屋", area="新宿", keywords=["居酒屋"])
        for request in ("推薦 新宿 喝到吐", "推薦 新宿 靈魂料理"):
            self.bot.recommendation_contexts.clear()
            self.create.reset_mock()
            await self.mention(request)
            self.assertEqual(self.create.call_count, 2, request)
        self.bot.recommendation_contexts.clear()
        self.create.reset_mock()
        click = self.interaction()
        click.guild_id = 1
        with patch.object(self.db, "chat_memory_context", return_value="上次想吃居酒屋"):
            await self.bot.recommend.callback(click, "晚餐")
        self.assertEqual(self.create.call_count, 2)

    async def test_bare_keyword_search_preserves_embeds_and_has_no_openai_calls(self):
        shop = self.shop("普通店")
        message = self.message("拉麵")
        await self.bot.on_message(message)
        calls = message.reply.call_args_list
        self.assertTrue(any("embed" in c.kwargs or "embeds" in c.kwargs for c in calls))
        self.create.assert_not_called()
        embed = next(c.kwargs.get("embed") or c.kwargs["embeds"][0] for c in calls if "embed" in c.kwargs or "embeds" in c.kwargs)
        self.assertTrue(any(f"shop={shop.id}" in str(field.value) for field in embed.fields))

    async def test_unsafe_public_url_does_not_render_a_map_link(self):
        self.shop("安全店")
        with patch.object(self.bot, "PUBLIC_MAP_URL", "javascript:alert(1)"):
            result = await self.mention("東京站附近拉麵")
        self.assertNotIn("javascript:", result["content"])
        self.assertNotIn("地圖查看", result["content"])

    async def action_view(self, count=8, *, japanese=False):
        for i in range(count):
            self.shop(f"店{i}", latitude=35.681236 + i * .0001)
        if japanese:
            click = self.interaction()
            await self.bot.recommend.callback(click, "東京駅の近く ラーメン")
            return click.followup.send.call_args.kwargs["view"]
        return (await self.mention("東京站附近拉麵"))["view"]

    async def test_rerolls_use_original_eligible_pool_then_cycle_without_openai(self):
        view = await self.action_view()
        original = view.state.candidate_ids.copy()
        self.shop("後來新增店")
        self.create.reset_mock()
        render = Mock(wraps=view.render_reroll_fn)
        view.render_reroll_fn = render
        for expected in (original[3:6], original[6:], original[:3]):
            click = self.interaction()
            await view.reroll_button.callback(click)
            self.assertEqual(view.state.current_ids, expected)
            self.assert_no_mentions(click.edit_original_response.call_args)
        shops, japanese, cycled = render.call_args.args
        self.assertEqual([r.id for r in shops], original[:3])
        self.assertIs(japanese, False)
        self.assertIs(cycled, True)
        self.assertIn("重新輪替", click.edit_original_response.call_args.kwargs["content"])
        self.create.assert_not_called()
        self.assertEqual(view.state.candidate_ids, original)

    async def test_failed_reroll_can_retry_without_consuming_shown_ids(self):
        view = await self.action_view()
        before = view.state.shown_ids.copy()
        click = self.interaction()
        click.edit_original_response.side_effect = RuntimeError("private network details")
        await view.reroll_button.callback(click)
        self.assertEqual(view.state.shown_ids, before)
        self.assertTrue(click.followup.send.call_args.kwargs["ephemeral"])
        self.assertNotIn("private network", click.followup.send.call_args.args[0])
        retry = self.interaction()
        await view.reroll_button.callback(retry)
        self.assertEqual(view.state.current_ids, view.state.candidate_ids[3:6])

    async def test_missing_original_reroll_rebinds_provenance_to_replacement(self):
        view = await self.action_view()
        click = self.interaction()
        click.edit_original_response.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), {"code": 10008, "message": "Unknown Message"},
        )
        click.followup.send.return_value = SimpleNamespace(id=802)
        await view.reroll_button.callback(click)
        self.assertEqual(view.message_id, 802)
        self.assertEqual(view.state.current_ids, view.state.candidate_ids[3:6])
        retry = self.interaction(message_id=802)
        await view.reroll_button.callback(retry)
        retry.edit_original_response.assert_awaited_once()

    async def test_random_draw_is_public_localized_safe_and_inside_original_pool(self):
        view = await self.action_view(japanese=True)
        self.create.reset_mock()
        click = self.interaction()
        await view.lucky_draw_button.callback(click)
        sent = click.followup.send.call_args
        self.assertIn("おすすめ", sent.args[0])
        self.assertIn("徒歩約", sent.args[0])
        self.assertFalse(sent.kwargs["ephemeral"])
        self.assertIn(view.state.last_drawn_id, view.state.candidate_ids)
        self.assert_no_mentions(sent)
        self.assert_public(sent.args[0])
        self.create.assert_not_called()

    async def test_action_access_checks_owner_channel_provenance_and_timeout(self):
        view = await self.action_view()
        original = view.state.shown_ids.copy()
        for overrides in ({"user": 8}, {"channel": 222}, {"message_id": 900}):
            click = self.interaction(**overrides)
            await view.reroll_button.callback(click)
            self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])
            self.assertEqual(view.state.shown_ids, original)
        await view.on_timeout()
        click = self.interaction()
        await view.quick_visit_button.callback(click)
        click.response.send_modal.assert_not_awaited()
        self.assertTrue(all(item.disabled for item in view.children))

    async def open_modal(self, view, index=0):
        click = self.interaction()
        await view.quick_visit_button.callback(click)
        if len(view.state.current_ids) == 1:
            return click.response.send_modal.call_args.args[0]
        select_view = click.response.send_message.call_args.kwargs["view"]
        chosen = view.state.current_ids[index]
        select_view.select._values = [str(chosen)]
        selection = self.interaction(message_id=801)
        await select_view.select.callback(selection)
        return selection.response.send_modal.call_args.args[0]

    async def test_visit_select_review_persists_once_with_original_message_and_offloads(self):
        view = await self.action_view(count=3)
        modal = await self.open_modal(view, index=1)
        rid = view.state.current_ids[1]
        modal.note._value = "好吃 @everyone"
        threads = []
        original = self.db.append_comment

        def append(**kwargs):
            threads.append(threading.get_ident())
            return original(**kwargs)

        with patch.object(self.db, "append_comment", side_effect=append):
            await asyncio.gather(modal.on_submit(self.interaction(message_id=9999)), modal.on_submit(self.interaction()))
        stored = self.db.get(rid)
        self.assertEqual(stored.visit_status, "visited")
        notes = [c for c in self.db.comments_for(rid) if c.comment == "好吃 @everyone"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].source_message_id, 800)
        self.assertEqual(notes[0].created_by, "visitor")
        self.assertTrue(threads and all(t != threading.get_ident() for t in threads))
        self.assertEqual(stored.latitude, modal.restaurant.latitude)

    async def test_blank_visit_note_marks_visited_without_comment_and_spoof_is_denied(self):
        view = await self.action_view(count=1)
        modal = await self.open_modal(view)
        count = len(self.db.comments_for(modal.restaurant.id))
        denied = self.interaction(user=9)
        await modal.on_submit(denied)
        self.assertEqual(self.db.get(modal.restaurant.id).visit_status, "wishlist")
        await modal.on_submit(self.interaction())
        self.assertEqual(self.db.get(modal.restaurant.id).visit_status, "visited")
        self.assertEqual(len(self.db.comments_for(modal.restaurant.id)), count)

    async def test_review_storage_failure_is_private_and_retry_is_idempotent(self):
        view = await self.action_view(count=1)
        modal = await self.open_modal(view)
        modal.note._value = "また来たい"
        failed = self.interaction()
        with patch.object(self.db, "append_comment", side_effect=RuntimeError("secret database file")):
            await modal.on_submit(failed)
        self.assertIn("失敗", failed.followup.send.call_args.args[0])
        self.assertNotIn("secret", failed.followup.send.call_args.args[0])
        await modal.on_submit(self.interaction())
        await modal.on_submit(self.interaction())
        self.assertEqual(len([c for c in self.db.comments_for(modal.restaurant.id) if c.comment == "また来たい"]), 1)

    async def test_deleted_shop_is_reported_without_recreating_or_writing(self):
        view = await self.action_view(count=1)
        modal = await self.open_modal(view)
        self.db.delete_restaurant(modal.restaurant.id)
        click = self.interaction()
        await modal.on_submit(click)
        self.assertIn("找不到", click.followup.send.call_args.args[0])
        self.assertEqual(self.db.all(), [])

    async def test_deleted_draw_and_visit_candidates_do_not_render_stale_shops(self):
        view = await self.action_view(count=1)
        self.db.delete_restaurant(view.state.current_ids[0])
        draw = self.interaction()
        await view.lucky_draw_button.callback(draw)
        self.assertIn("找不到", draw.followup.send.call_args.args[0])
        visit = self.interaction()
        await view.quick_visit_button.callback(visit)
        self.assertIn("找不到", visit.response.send_message.call_args.args[0])
        visit.response.send_modal.assert_not_awaited()

    async def test_other_channels_cannot_trigger_mentions_or_see_previous_exchange(self):
        self.shop("新宿店", area="新宿")
        await self.mention("推薦 新宿 拉麵")
        self.create.reset_mock()
        disallowed = self.message("推薦 新宿 拉麵", channel=222)
        await self.bot.on_message(disallowed)
        disallowed.reply.assert_not_awaited()
        self.create.assert_not_called()
        with patch.object(self.bot, "ALLOWED_TEXT_CHANNEL_IDS", {111, 222}):
            allowed = self.message("推薦 新宿 拉麵", channel=222)
            await self.bot.on_message(allowed)
        payload = json.loads(self.create.call_args.kwargs["messages"][-1]["content"])
        self.assertIsNone(payload["previous_exchange"])

    async def test_model_failure_falls_back_to_stored_facts_without_extra_calls(self):
        shop = self.shop("離線店")
        self.create.side_effect = RuntimeError("private api credential")
        result = await self.mention("東京站附近拉麵")
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(result["view"].state.current_ids, [shop.id])
        self.assertNotIn("private api", result["content"])
        self.assert_public(result["content"])


if __name__ == "__main__":
    unittest.main()
