from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from db import Restaurant
from recommend_views import (
    QuickVisitReviewModal,
    QuickVisitShopSelectView,
    RecommendationActionState,
    RecommendationActionView,
    default_lucky_draw_message,
    next_reroll_ids,
    pick_lucky_draw_id,
)


def restaurant(rid: int) -> Restaurant:
    return Restaurant(
        id=rid, name=f"餐廳{rid}", category="拉麵", area="新宿",
        tabelog_url=None, google_maps_url=None, image_url=None, comments="",
        keywords=[], tags=[], source_channel_id=12, source_message_id=34,
        created_by="原推薦者", recommended_by=None, created_at="2026-12-15",
    )


def interaction(*, done: bool = False, message_id: int | None = 456):
    response = SimpleNamespace(
        is_done=Mock(return_value=done), send_message=AsyncMock(),
        send_modal=AsyncMock(),
    )

    async def defer(**kwargs):
        response.is_done.return_value = True

    response.defer = AsyncMock(side_effect=defer)
    return SimpleNamespace(
        response=response, followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        user=SimpleNamespace(id=99, display_name="到訪者", name="visitor"),
        message=SimpleNamespace(id=message_id) if message_id is not None else None,
    )


class RecommendationViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.shops = {rid: restaurant(rid) for rid in range(1, 9)}
        self.state = RecommendationActionState(
            request="新宿拉麵", candidate_ids=list(range(1, 9)),
            current_ids=[1, 2, 3], shown_ids=[1, 2, 3],
            owner_user_id=10, channel_id=12,
        )
        self.resolve = Mock(side_effect=lambda ids: [self.shops[rid] for rid in ids if rid in self.shops])
        self.render = Mock(side_effect=lambda shops, ja, cycled: ", ".join(r.name for r in shops))
        self.save = AsyncMock(return_value=replace(self.shops[1], visit_status="visited"))

    def view(self, **kwargs):
        return RecommendationActionView(
            self.state, resolve_restaurants_fn=self.resolve,
            render_reroll_fn=kwargs.pop("render_reroll_fn", self.render),
            on_visit_review_fn=self.save, **kwargs,
        )

    def assert_no_mentions(self, call):
        mentions = call.kwargs["allowed_mentions"]
        self.assertEqual(mentions.to_dict(), {"parse": []})
        for flag in (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user):
            self.assertFalse(flag)

    async def test_reroll_helper_advances_unseen_ids(self):
        self.assertEqual(next_reroll_ids(self.state), ([4, 5, 6], False))
        self.assertEqual(self.state.current_ids, [4, 5, 6])
        self.assertEqual(self.state.shown_ids, [1, 2, 3, 4, 5, 6])
        self.assertEqual(next_reroll_ids(self.state), ([7, 8], False))

    async def test_reroll_wraparound_avoids_previous_batch(self):
        self.state.current_ids = [7, 8]
        self.state.shown_ids = list(range(1, 9))
        self.assertEqual(next_reroll_ids(self.state), ([1, 2, 3], True))
        self.assertEqual(self.state.shown_ids, [7, 8, 1, 2, 3])
        self.assertEqual(next_reroll_ids(self.state), ([4, 5, 6], False))

    async def test_reroll_no_alternative_leaves_state_unchanged(self):
        for count in range(4):
            with self.subTest(count=count):
                state = RecommendationActionState("", list(range(count)), list(range(count)), list(range(count)))
                self.assertEqual(next_reroll_ids(state), ([], False))
                self.assertEqual(state.current_ids, list(range(count)))
                self.assertEqual(state.shown_ids, list(range(count)))

    async def test_reroll_respects_batch_size_and_zero_is_noop(self):
        self.assertEqual(next_reroll_ids(self.state, batch_size=0), ([], False))
        self.assertEqual(self.state.current_ids, [1, 2, 3])
        self.assertEqual(next_reroll_ids(self.state, batch_size=1), ([4], False))

    async def test_small_candidate_sets_disable_reroll(self):
        for count in range(4):
            with self.subTest(count=count):
                self.state.candidate_ids = list(range(1, count + 1))
                self.state.current_ids = self.state.candidate_ids.copy()
                view = self.view()
                self.assertTrue(view.children[0].disabled)
                self.assertEqual(view.children[1].disabled, count == 0)
                self.assertEqual(view.children[2].disabled, count == 0)
                self.assertEqual([b.row for b in view.children], [0, 0, 0])
                self.assertEqual([b.style for b in view.children], [
                    discord.ButtonStyle.secondary, discord.ButtonStyle.primary, discord.ButtonStyle.success,
                ])

    async def test_reroll_button_edits_message_with_sync_render(self):
        view = self.view()
        click = interaction()
        await view.children[0].callback(click)
        self.assertEqual(self.state.current_ids, [4, 5, 6])
        self.assertEqual(self.state.shown_ids, [1, 2, 3, 4, 5, 6])
        self.render.assert_called_once_with([self.shops[i] for i in [4, 5, 6]], False, False)
        edit = click.edit_original_response.call_args
        self.assertEqual(edit.kwargs["content"], "餐廳4, 餐廳5, 餐廳6")
        self.assertIs(edit.kwargs["view"], view)
        self.assert_no_mentions(edit)
        click.followup.send.assert_not_awaited()

    async def test_async_renderer_is_deferred_and_receives_language_cycle(self):
        self.state.japanese = True
        self.state.shown_ids = list(range(1, 9))

        async def render(shops, japanese, cycled):
            self.assertTrue(click.response.is_done())
            self.assertTrue(japanese)
            self.assertTrue(cycled)
            await asyncio.sleep(0)
            return "新しいお店"

        view = self.view(render_reroll_fn=render)
        click = interaction()
        await view.children[0].callback(click)
        self.assertEqual(click.edit_original_response.call_args.kwargs["content"], "新しいお店")
        self.assert_no_mentions(click.edit_original_response.call_args)

    async def test_already_deferred_reroll_does_not_acknowledge_twice(self):
        click = interaction(done=True)
        await self.view().children[0].callback(click)
        click.response.defer.assert_not_awaited()
        self.assert_no_mentions(click.edit_original_response.call_args)

    async def test_missing_original_message_uses_public_followup(self):
        click = interaction()
        click.edit_original_response.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), {"code": 10008, "message": "Unknown Message"},
        )
        view = self.view()
        await view.children[0].callback(click)
        sent = click.followup.send.call_args
        self.assertFalse(sent.kwargs["ephemeral"])
        self.assertIs(sent.kwargs["view"], view)
        self.assert_no_mentions(sent)
        self.assertEqual(self.state.current_ids, [4, 5, 6])

    async def test_render_failure_does_not_consume_unseen_shops(self):
        render = AsyncMock(side_effect=RuntimeError("render failed"))
        with self.assertRaises(RuntimeError):
            await self.view(render_reroll_fn=render).children[0].callback(interaction())
        self.assertEqual(self.state.current_ids, [1, 2, 3])
        self.assertEqual(self.state.shown_ids, [1, 2, 3])

    async def test_failed_message_edit_keeps_current_batch(self):
        click = interaction()
        click.edit_original_response.side_effect = RuntimeError("connection failed")
        with self.assertRaises(RuntimeError):
            await self.view().children[0].callback(click)
        self.assertEqual(self.state.current_ids, [1, 2, 3])
        self.assertEqual(self.state.shown_ids, [1, 2, 3])

    async def test_concurrent_rerolls_display_successive_batches(self):
        async def render(shops, japanese, cycled):
            await asyncio.sleep(0)
            return ", ".join(r.name for r in shops)

        view = self.view(render_reroll_fn=render)
        first, second = interaction(), interaction()
        await asyncio.gather(view.children[0].callback(first), view.children[0].callback(second))
        self.assertEqual(first.edit_original_response.call_args.kwargs["content"], "餐廳4, 餐廳5, 餐廳6")
        self.assertEqual(second.edit_original_response.call_args.kwargs["content"], "餐廳7, 餐廳8")
        self.assertEqual(self.state.current_ids, [7, 8])
        self.assert_no_mentions(first.edit_original_response.call_args)
        self.assert_no_mentions(second.edit_original_response.call_args)

    async def test_visit_uses_displayed_batch_until_message_edit_completes(self):
        view = self.view()
        editing, finish = asyncio.Event(), asyncio.Event()

        async def edit(**kwargs):
            editing.set()
            await finish.wait()

        reroll_click = interaction()
        reroll_click.edit_original_response.side_effect = edit
        task = asyncio.create_task(view.children[0].callback(reroll_click))
        try:
            await asyncio.wait_for(editing.wait(), timeout=1)
            visit_click = interaction()
            await view.children[2].callback(visit_click)
            select = visit_click.response.send_message.call_args.kwargs["view"].children[0]
            self.assertEqual([o.value for o in select.options], ["1", "2", "3"])
            self.assert_no_mentions(visit_click.response.send_message.call_args)
        finally:
            finish.set()
            await task
        visit_click = interaction()
        await view.children[2].callback(visit_click)
        select = visit_click.response.send_message.call_args.kwargs["view"].children[0]
        self.assertEqual([o.value for o in select.options], ["4", "5", "6"])
        self.assert_no_mentions(visit_click.response.send_message.call_args)

    async def test_reroll_without_alternatives_returns_private_notice(self):
        self.state.candidate_ids = [1, 2, 3]
        click = interaction()
        await self.view().children[0].callback(click)
        self.assertTrue(click.followup.send.call_args.kwargs["ephemeral"])
        self.assert_no_mentions(click.followup.send.call_args)
        click.edit_original_response.assert_not_awaited()

    async def test_lucky_draw_helper_never_repeats_previous_shop(self):
        rng = random.Random(10)
        previous = None
        for _ in range(30):
            rid = pick_lucky_draw_id(self.state, rng=rng)
            self.assertIn(rid, self.state.candidate_ids)
            self.assertNotEqual(rid, previous)
            self.assertEqual(self.state.last_drawn_id, rid)
            previous = rid
        self.assertEqual(self.state.current_ids, [1, 2, 3])

    async def test_lucky_draw_empty_and_single_shop(self):
        self.state.candidate_ids = []
        self.assertIsNone(pick_lucky_draw_id(self.state))
        self.state.candidate_ids = [2]
        self.assertEqual(pick_lucky_draw_id(self.state), 2)
        self.assertEqual(pick_lucky_draw_id(self.state), 2)

    async def test_lucky_draw_posts_public_clean_default_message(self):
        self.state.candidate_ids = [1]
        click = interaction()
        await self.view().children[1].callback(click)
        sent = click.response.send_message.call_args
        self.assertIn("**餐廳1**", sent.args[0])
        self.assertFalse(sent.kwargs["ephemeral"])
        self.assert_no_mentions(sent)
        self.assertEqual(self.state.current_ids, [1, 2, 3])

    async def test_lucky_draw_custom_formatter_after_defer(self):
        self.state.candidate_ids = [2]
        self.state.japanese = True
        formatter = Mock(return_value="選んだお店")
        click = interaction(done=True)
        await self.view(format_lucky_draw_fn=formatter).children[1].callback(click)
        formatter.assert_called_once_with(self.shops[2], True)
        self.assertEqual(click.followup.send.call_args.args[0], "選んだお店")
        self.assertFalse(click.followup.send.call_args.kwargs["ephemeral"])
        self.assert_no_mentions(click.followup.send.call_args)

    async def test_missing_shop_responses_disable_mentions(self):
        self.resolve.side_effect = lambda ids: []
        for index in range(3):
            with self.subTest(button=index):
                click = interaction()
                await self.view().children[index].callback(click)
                sent = (
                    click.followup.send.call_args if click.response.is_done()
                    else click.response.send_message.call_args
                )
                self.assertTrue(sent.kwargs["ephemeral"])
                self.assert_no_mentions(sent)
        self.assertEqual(self.state.current_ids, [1, 2, 3])

    async def test_single_shop_opens_modal_for_any_group_member(self):
        self.state.current_ids = [2]
        click = interaction()
        self.assertNotEqual(click.user.id, self.state.owner_user_id)
        await self.view().children[2].callback(click)
        modal = click.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal, QuickVisitReviewModal)
        self.assertEqual(modal.restaurant.id, 2)
        self.assertEqual(modal.source_message_id, 456)
        click.response.defer.assert_not_awaited()

    async def test_multi_shop_select_immediately_opens_matching_modal(self):
        click = interaction()
        await self.view().children[2].callback(click)
        sent = click.response.send_message.call_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assert_no_mentions(sent)
        chooser = sent.kwargs["view"]
        self.assertIsInstance(chooser, QuickVisitShopSelectView)
        select = chooser.children[0]
        self.assertEqual([o.label for o in select.options], ["餐廳1", "餐廳2", "餐廳3"])
        select._values = ["2"]
        chosen = interaction(message_id=789)
        await select.callback(chosen)
        modal = chosen.response.send_modal.call_args.args[0]
        self.assertEqual(modal.restaurant.id, 2)
        self.assertEqual(modal.source_message_id, 456)
        chosen.response.defer.assert_not_awaited()

    async def test_two_shops_still_offer_a_select(self):
        self.state.current_ids = [1, 3]
        click = interaction()
        await self.view().children[2].callback(click)
        select = click.response.send_message.call_args.kwargs["view"].children[0]
        self.assertEqual([o.value for o in select.options], ["1", "3"])
        self.assert_no_mentions(click.response.send_message.call_args)

    async def test_modal_has_one_optional_paragraph_note(self):
        modal = QuickVisitReviewModal(self.shops[1], on_submit_fn=self.save)
        self.assertEqual(len(modal.children), 1)
        note = modal.children[0]
        self.assertIsInstance(note, discord.ui.TextInput)
        self.assertFalse(note.required)
        self.assertEqual(note.max_length, 500)
        self.assertEqual(note.style, discord.TextStyle.paragraph)

    async def test_blank_review_updates_visit_without_comment_confirmation(self):
        modal = QuickVisitReviewModal(self.shops[1], on_submit_fn=self.save)
        modal.children[0]._value = " \n "
        click = interaction()
        await modal.on_submit(click)
        self.save.assert_awaited_once_with(1, "", "到訪者", 456)
        sent = click.followup.send.call_args
        self.assertIn("**餐廳1**", sent.args[0])
        self.assertIn("已造訪", sent.args[0])
        self.assertNotIn("已追加心得", sent.args[0])
        self.assert_no_mentions(sent)

    async def test_populated_review_preserves_author_source_and_shows_note(self):
        modal = QuickVisitReviewModal(self.shops[1], on_submit_fn=self.save)
        modal.source_message_id = 123
        modal.children[0]._value = "  湯頭很棒 @everyone  "
        click = interaction(message_id=None)
        await modal.on_submit(click)
        self.save.assert_awaited_once_with(1, "湯頭很棒 @everyone", "到訪者", 123)
        sent = click.followup.send.call_args
        self.assertIn("已追加心得：\n湯頭很棒 @everyone", sent.args[0])
        self.assertNotRegex(sent.args[0], r"ID\s+\d+")
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assert_no_mentions(sent)

    async def test_modal_uses_username_without_display_name_and_optional_source(self):
        modal = QuickVisitReviewModal(self.shops[1], on_submit_fn=self.save)
        click = interaction(message_id=None)
        click.user = SimpleNamespace(name="visitor")
        await modal.on_submit(click)
        self.save.assert_awaited_once_with(1, "", "visitor", None)
        self.assert_no_mentions(click.followup.send.call_args)

    async def test_missing_shop_on_submit_does_not_claim_visit_saved(self):
        self.save.return_value = None
        modal = QuickVisitReviewModal(self.shops[1], on_submit_fn=self.save)
        click = interaction()
        await modal.on_submit(click)
        self.assertIn("找不到", click.followup.send.call_args.args[0])
        self.assertNotIn("已造訪", click.followup.send.call_args.args[0])
        self.assert_no_mentions(click.followup.send.call_args)

    async def test_japanese_labels_select_modal_and_confirmation(self):
        self.state.japanese = True
        view = self.view()
        self.assertEqual([b.label for b in view.children], ["🔄 次の候補", "🎲 おまかせ1軒", "✅ 訪問済みにする"])
        click = interaction()
        await view.children[2].callback(click)
        sent = click.response.send_message.call_args
        self.assertIn("訪問", sent.args[0])
        self.assert_no_mentions(sent)
        select = sent.kwargs["view"].children[0]
        select._values = ["1"]
        chosen = interaction(message_id=789)
        await select.callback(chosen)
        modal = chosen.response.send_modal.call_args.args[0]
        self.assertIn("任意", modal.children[0].label)
        modal.children[0]._value = "おいしい"
        submitted = interaction(message_id=None)
        await modal.on_submit(submitted)
        self.save.assert_awaited_once_with(1, "おいしい", "到訪者", 456)
        self.assertIn("訪問済み", submitted.followup.send.call_args.args[0])
        self.assertIn("感想", submitted.followup.send.call_args.args[0])
        self.assert_no_mentions(submitted.followup.send.call_args)

    async def test_default_draw_formatter_has_facts_and_no_internal_metadata(self):
        for japanese in (False, True):
            with self.subTest(japanese=japanese):
                content = default_lucky_draw_message(self.shops[1], japanese=japanese)
                for value in ("**餐廳1**", "新宿", "拉麵"):
                    self.assertIn(value, content)
                for phrase in ("ID ", "我理解成", "從 DB", "候選", "資料庫", "source_message_id"):
                    self.assertNotIn(phrase, content)


if __name__ == "__main__":
    unittest.main()
