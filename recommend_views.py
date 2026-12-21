from __future__ import annotations

import asyncio
import inspect
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import discord

from db import Restaurant
from url_utils import sanitize_url


VisitReviewFn = Callable[[int, str, str, int | None], Awaitable[Restaurant | None]]


@dataclass
class RecommendationActionState:
    request: str
    candidate_ids: list[int]
    current_ids: list[int]
    shown_ids: list[int]
    japanese: bool = False
    owner_user_id: int | None = None
    channel_id: int | None = None
    last_drawn_id: int | None = None


def next_reroll_ids(
    state: RecommendationActionState, *, batch_size: int = 3
) -> tuple[list[int], bool]:
    if batch_size <= 0 or len(state.candidate_ids) <= len(state.current_ids):
        return [], False
    shown = set(state.shown_ids)
    remaining = [rid for rid in state.candidate_ids if rid not in shown]
    cycled = not remaining
    if cycled:
        state.shown_ids = list(state.current_ids)
        remaining = [rid for rid in state.candidate_ids if rid not in state.shown_ids]
    selected = remaining[:batch_size]
    state.current_ids = selected
    state.shown_ids.extend(selected)
    return selected, cycled


def pick_lucky_draw_id(
    state: RecommendationActionState, *, rng: random.Random | None = None
) -> int | None:
    if not state.candidate_ids:
        return None
    choices = [rid for rid in state.candidate_ids if rid != state.last_drawn_id]
    state.last_drawn_id = (rng or random).choice(choices or state.candidate_ids)
    return state.last_drawn_id


def build_shortlist_map_url(public_map_url: str | None, ids: Sequence[int]) -> str | None:
    """Build a safe http/https map URL with deduplicated positive ?ids=12,35,63."""
    raw_map = public_map_url.strip() if isinstance(public_map_url, str) else ""
    safe_base = sanitize_url(raw_map) if raw_map else None
    if not safe_base:
        return None
    clean_ids: list[str] = []
    seen: set[int] = set()
    for rid in ids:
        if isinstance(rid, bool) or not isinstance(rid, int) or rid <= 0 or rid in seen:
            continue
        seen.add(rid)
        clean_ids.append(str(rid))
    if not clean_ids:
        return None
    parsed = urlsplit(safe_base)
    path = parsed.path or "/map"
    pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in {"ids", "shop"}
    ]
    pairs.append(("ids", ",".join(clean_ids)))
    return sanitize_url(
        urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(pairs, safe=","), parsed.fragment))
    )


def default_lucky_draw_message(restaurant: Restaurant, *, japanese: bool = False) -> str:
    name = discord.utils.escape_markdown(restaurant.name)
    lead = "今日はここにしましょう！" if japanese else "今天就吃這間吧！"
    details = " · ".join(filter(None, (restaurant.category, restaurant.area)))
    return f"{lead}\n**{name}**" + (f"\n{details}" if details else "")


async def _send_message(
    interaction: discord.Interaction, content: str, *, ephemeral: bool = True, **kwargs
) -> None:
    send = (
        interaction.followup.send
        if interaction.response.is_done()
        else interaction.response.send_message
    )
    await send(
        content, ephemeral=ephemeral,
        allowed_mentions=discord.AllowedMentions.none(), **kwargs,
    )


def _missing_shop_message(japanese: bool) -> str:
    return "このお店は見つかりませんでした。" if japanese else "找不到這間餐廳，可能已被刪除了。"


class QuickVisitReviewModal(discord.ui.Modal):
    def __init__(
        self, restaurant: Restaurant, *, on_submit_fn: VisitReviewFn,
        japanese: bool = False,
    ) -> None:
        super().__init__(title="訪問の記録" if japanese else "記錄到訪心得", timeout=300)
        self.restaurant = restaurant
        self.on_submit_fn = on_submit_fn
        self.japanese = japanese
        self.source_message_id: int | None = None
        self.note = discord.ui.TextInput(
            label="ひとこと感想（任意）" if japanese else "簡短心得（可留空）",
            required=False, max_length=500, style=discord.TextStyle.paragraph,
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        note = self.note.value.strip()
        source_message_id = self.source_message_id
        if source_message_id is None:
            source_message_id = getattr(interaction.message, "id", None)
        author = getattr(interaction.user, "display_name", None) or interaction.user.name
        await interaction.response.defer(thinking=True, ephemeral=True)
        restaurant = await self.on_submit_fn(
            self.restaurant.id, note, author, source_message_id,
        )
        if restaurant is None:
            await _send_message(interaction, _missing_shop_message(self.japanese))
            return
        name = discord.utils.escape_markdown(restaurant.name)
        content = (
            f"**{name}** を訪問済みにしました。"
            if self.japanese else f"已將 **{name}** 標記為已造訪。"
        )
        if note:
            content += ("\n感想を追加しました：\n" if self.japanese else "\n已追加心得：\n") + note
        await _send_message(interaction, content)


class QuickVisitShopSelectView(discord.ui.View):
    def __init__(
        self, current_restaurants: Sequence[Restaurant], *,
        on_visit_review_fn: VisitReviewFn, japanese: bool = False,
        source_message_id: int | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.current_restaurants = list(current_restaurants)
        self.on_visit_review_fn = on_visit_review_fn
        self.japanese = japanese
        self.source_message_id = source_message_id
        self.select = discord.ui.Select(
            placeholder="訪問したお店を選んでください" if japanese else "選擇你到訪的餐廳",
            options=[
                discord.SelectOption(label=r.name[:100], value=str(r.id))
                for r in self.current_restaurants
            ],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        restaurant = next(
            (r for r in self.current_restaurants if str(r.id) == self.select.values[0]),
            None,
        )
        if restaurant is None:
            await _send_message(interaction, _missing_shop_message(self.japanese))
            return
        modal = QuickVisitReviewModal(
            restaurant, on_submit_fn=self.on_visit_review_fn, japanese=self.japanese,
        )
        modal.source_message_id = self.source_message_id
        await interaction.response.send_modal(modal)


class RecommendationActionView(discord.ui.View):
    def __init__(
        self, state: RecommendationActionState, *,
        resolve_restaurants_fn: Callable[[Sequence[int]], Sequence[Restaurant]],
        render_reroll_fn: Callable[[Sequence[Restaurant], bool, bool], Awaitable[str] | str],
        format_lucky_draw_fn: Callable[[Restaurant, bool], str] | None = None,
        on_visit_review_fn: VisitReviewFn,
        shortlist_map_url_fn: Callable[[Sequence[int]], str | None] | None = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.state = state
        self.resolve_restaurants_fn = resolve_restaurants_fn
        self.render_reroll_fn = render_reroll_fn
        self.format_lucky_draw_fn = format_lucky_draw_fn
        self.on_visit_review_fn = on_visit_review_fn
        self.shortlist_map_url_fn = shortlist_map_url_fn
        self._reroll_lock = asyncio.Lock()
        self.shortlist_map_button: discord.ui.Button | None = None
        self.reroll_button = discord.ui.Button(
            label="🔄 次の候補" if state.japanese else "🔄 換一批",
            style=discord.ButtonStyle.secondary, row=0,
        )
        self.lucky_draw_button = discord.ui.Button(
            label="🎲 おまかせ1軒" if state.japanese else "🎲 幫我抽一間",
            style=discord.ButtonStyle.primary, row=0,
        )
        self.quick_visit_button = discord.ui.Button(
            label="✅ 訪問済みにする" if state.japanese else "✅ 就吃這間",
            style=discord.ButtonStyle.success, row=0,
        )
        self.reroll_button.callback = self._on_reroll
        self.lucky_draw_button.callback = self._on_lucky_draw
        self.quick_visit_button.callback = self._on_quick_visit
        for button in (self.reroll_button, self.lucky_draw_button, self.quick_visit_button):
            self.add_item(button)
        self._update_buttons()

    def _update_buttons(self, state: RecommendationActionState | None = None) -> None:
        state = state if state is not None else self.state
        self.reroll_button.disabled = len(state.candidate_ids) <= len(state.current_ids)
        self.lucky_draw_button.disabled = not state.candidate_ids
        self.quick_visit_button.disabled = not state.current_ids
        if self.shortlist_map_url_fn is None:
            return
        raw_url = self.shortlist_map_url_fn(state.current_ids)
        safe_url = sanitize_url(raw_url) if raw_url else None
        if safe_url:
            label = "🗺️ 候補を地図で見る" if state.japanese else "🗺️ 開啟推薦地圖"
            if self.shortlist_map_button is None:
                self.shortlist_map_button = discord.ui.Button(
                    style=discord.ButtonStyle.link, label=label, url=safe_url, row=0,
                )
                self.add_item(self.shortlist_map_button)
            else:
                self.shortlist_map_button.url = safe_url
                self.shortlist_map_button.label = label
                if self.shortlist_map_button not in self.children:
                    self.add_item(self.shortlist_map_button)
        elif self.shortlist_map_button is not None:
            self.remove_item(self.shortlist_map_button)
            self.shortlist_map_button = None

    async def _on_reroll(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        async with self._reroll_lock:
            next_state = replace(
                self.state, current_ids=list(self.state.current_ids),
                shown_ids=list(self.state.shown_ids),
            )
            ids, cycled = next_reroll_ids(next_state)
            if not ids:
                content = "ほかのお店はありません。" if self.state.japanese else "目前沒有其他餐廳可換。"
                await _send_message(interaction, content)
                return
            restaurants = self.resolve_restaurants_fn(ids)
            if not restaurants:
                await _send_message(interaction, _missing_shop_message(self.state.japanese))
                return
            next_state.current_ids = [r.id for r in restaurants]
            content = self.render_reroll_fn(restaurants, self.state.japanese, cycled)
            if inspect.isawaitable(content):
                content = await content
            self._update_buttons(next_state)
            try:
                try:
                    await interaction.edit_original_response(
                        content=content, view=self, allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.NotFound:
                    await _send_message(interaction, content, ephemeral=False, view=self)
            except Exception:
                self._update_buttons()
                raise
            self.state.current_ids = next_state.current_ids
            self.state.shown_ids = next_state.shown_ids

    async def _on_lucky_draw(self, interaction: discord.Interaction) -> None:
        rid = pick_lucky_draw_id(self.state)
        restaurants = self.resolve_restaurants_fn([rid]) if rid is not None else []
        if not restaurants:
            await _send_message(interaction, _missing_shop_message(self.state.japanese))
            return
        restaurant = restaurants[0]
        content = (
            self.format_lucky_draw_fn(restaurant, self.state.japanese)
            if self.format_lucky_draw_fn is not None
            else default_lucky_draw_message(restaurant, japanese=self.state.japanese)
        )
        await _send_message(interaction, content, ephemeral=False)

    async def _on_quick_visit(self, interaction: discord.Interaction) -> None:
        restaurants = self.resolve_restaurants_fn(self.state.current_ids)
        if not restaurants:
            await _send_message(interaction, _missing_shop_message(self.state.japanese))
            return
        source_message_id = getattr(interaction.message, "id", None)
        if len(restaurants) == 1:
            modal = QuickVisitReviewModal(
                restaurants[0], on_submit_fn=self.on_visit_review_fn,
                japanese=self.state.japanese,
            )
            modal.source_message_id = source_message_id
            await interaction.response.send_modal(modal)
            return
        view = QuickVisitShopSelectView(
            restaurants, on_visit_review_fn=self.on_visit_review_fn,
            japanese=self.state.japanese, source_message_id=source_message_id,
        )
        prompt = "訪問したお店はどちらですか？" if self.state.japanese else "你到訪的是哪一間？"
        await _send_message(interaction, prompt, view=view)
