from __future__ import annotations

"""Discord UI views, modals, embed builders, and list pagination helpers."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re

import discord

from db import Restaurant, normalize_search_text
from geo_search import build_shop_map_url
from recommend_views import (
    QuickVisitReviewModal,
    QuickVisitShopSelectView,
    RecommendationActionState,
    RecommendationActionView,
    build_shortlist_map_url,
)

DISCORD_SELECT_PAGE_SIZE = 25
DISCORD_MESSAGE_SAFE_LIMIT = 1900

VISIT_STATUS_LABELS = {
    "wishlist": "想去（口袋名單）",
    "visited": "已吃過（踩點）",
}
TABELOG_STATUS_BADGES = {
    "closed": "[閉店]",
    "relocated": "[移転]",
    "paused": "[掲載保留]",
}


def _default_is_recommendable(restaurant: Restaurant) -> bool:
    return (getattr(restaurant, "tabelog_status", "open") or "open") != "closed"


def format_restaurant_status_tags(restaurant: Restaurant) -> str:
    tags: list[str] = []
    if getattr(restaurant, "visit_status", "wishlist") == "visited":
        tags.append("[已吃過]")
    tabelog_badge = TABELOG_STATUS_BADGES.get(
        getattr(restaurant, "tabelog_status", "open") or "open"
    )
    if tabelog_badge:
        tags.append(tabelog_badge)
    return " ".join(tags)


def filter_restaurants_by_keyword(restaurants: list[Restaurant], keyword: str) -> list[Restaurant]:
    """Filter restaurants by ID, name, category, area, keywords, or tags."""
    query = keyword.strip()
    if not query:
        return list(restaurants)
    tokens = [
        normalize_search_text(part)
        for part in re.split(r"\s+", query)
        if normalize_search_text(part)
    ]
    if not tokens:
        return list(restaurants)
    matches: list[Restaurant] = []
    for restaurant in restaurants:
        haystack = normalize_search_text(
            " ".join(
                [
                    str(restaurant.id),
                    restaurant.name,
                    restaurant.category,
                    restaurant.area or "",
                    *restaurant.keywords,
                    *restaurant.tags,
                ]
            )
        )
        if all(token in haystack for token in tokens):
            matches.append(restaurant)
    return matches


def format_restaurant_list_line(restaurant: Restaurant, *, max_len: int = 200) -> str:
    badges = format_restaurant_status_tags(restaurant)
    suffix = f" {badges}" if badges else ""
    base = f"ID {restaurant.id}: {restaurant.name}（{restaurant.category} {restaurant.area or ''}）".strip()
    if len(base) + len(suffix) <= max_len:
        return f"{base}{suffix}"
    if suffix and len(suffix) + 4 < max_len:
        return base[: max_len - len(suffix) - 3].rstrip() + "..." + suffix
    line = f"{base}{suffix}"
    return line[: max_len - 3].rstrip() + "..."


def paginate_restaurant_list(
    restaurants: list[Restaurant],
    *,
    page_size: int = DISCORD_SELECT_PAGE_SIZE,
    max_chars: int = DISCORD_MESSAGE_SAFE_LIMIT,
) -> list[str]:
    """Split saved restaurants into Discord-safe message pages under 2000 chars."""
    if not restaurants:
        return []
    safe_limit = min(max_chars, 2000)
    header_reserve = 64
    body_limit = max(40, safe_limit - header_reserve)
    max_line_len = min(200, body_limit)
    raw_pages: list[list[str]] = []
    current_lines: list[str] = []
    current_len = 0

    for restaurant in restaurants:
        line = format_restaurant_list_line(restaurant, max_len=max_line_len)
        added_len = len(line) + (1 if current_lines else 0)
        if current_lines and (len(current_lines) >= page_size or current_len + added_len > body_limit):
            raw_pages.append(current_lines)
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += added_len

    if current_lines:
        raw_pages.append(current_lines)

    total_pages = len(raw_pages)
    if total_pages == 1:
        return ["目前已儲存的餐廳：\n" + "\n".join(raw_pages[0])]

    return [
        f"目前已儲存的餐廳（第 {index + 1}/{total_pages} 頁，共 {len(restaurants)} 間）：\n"
        + "\n".join(page_lines)
        for index, page_lines in enumerate(raw_pages)
    ]


def trim_discord_message(content: str, limit: int = 1900) -> str:
    """Keep normal message replies under Discord's 2000-character limit."""
    if len(content) <= limit:
        return content
    return content[: limit - 20].rstrip() + "\n...（結果太長，先省略後面）"


def unique_areas(restaurants: list[Restaurant]) -> list[str]:
    """Return sorted distinct areas from a list of restaurants."""
    return sorted({(restaurant.area or "未分類地區").strip() for restaurant in restaurants})


def format_patrol_tabelog_summary(summary: dict[str, object]) -> str:
    """Format Tabelog patrol results for Discord."""
    checked = int(summary.get("checked", 0) or 0)
    if checked == 0:
        return "目前沒有含食べログ網址的餐廳可供巡檢。"

    changed = int(summary.get("changed", 0) or 0)
    closed = summary.get("closed") or []
    relocated = summary.get("relocated") or []
    paused = summary.get("paused") or []
    coords_updated = summary.get("coords_updated") or []

    lines = [
        f"食べログ巡檢完成：共檢查 {checked} 間（狀態變動 {changed} 間）。",
        f"【閉店】：{len(closed)} 間｜【移転】：{len(relocated)} 間｜【掲載保留】：{len(paused)} 間｜補齊座標：{len(coords_updated)} 間",
    ]
    if closed:
        lines.append("\n【閉店】")
        for item in closed[:10]:
            lines.append(f"- ID {item['id']}: {item['name']}")
    if relocated:
        lines.append("\n【移転】")
        for item in relocated[:10]:
            relocated_url = item.get("relocated_url")
            suffix = f" -> {relocated_url}" if relocated_url else ""
            lines.append(f"- ID {item['id']}: {item['name']}{suffix}")
    if paused:
        lines.append("\n【掲載保留】")
        for item in paused[:10]:
            lines.append(f"- ID {item['id']}: {item['name']}")
    if coords_updated:
        lines.append("\n補齊座標：")
        for item in coords_updated[:10]:
            lines.append(f"- ID {item['id']}: {item['name']} ({item['latitude']}, {item['longitude']})")
    return "\n".join(lines)


def format_comment_messages(messages: list[discord.Message]) -> str:
    """Format Discord messages into text suitable for the comments column."""
    lines: list[str] = []
    for msg in messages:
        parts = []
        if msg.content.strip():
            parts.append(msg.content.strip())
        if msg.attachments:
            parts.extend(attachment.url for attachment in msg.attachments)
        if parts:
            lines.append(f"{msg.author.display_name}: {' '.join(parts)}")
    return "\n".join(lines)


def discord_embed_image_url(image_url: str | None, *, public_web_url: str = "") -> str | None:
    """Return a fully qualified image URL acceptable for Discord embeds."""
    if not image_url:
        return None
    url = image_url.strip()
    if url.startswith(("http://", "https://")):
        return url
    if not url.startswith("/") or not public_web_url:
        return None
    return f"{public_web_url.rstrip('/')}{url}"


def restaurant_embed(
    restaurant: Restaurant,
    *,
    public_map_url: str = "",
    public_web_url: str = "",
) -> discord.Embed:
    """Render a Restaurant into a Discord embed card."""
    badges = format_restaurant_status_tags(restaurant)
    title = f"{restaurant.name} {badges}" if badges else restaurant.name
    tabelog_status = getattr(restaurant, "tabelog_status", "open") or "open"
    color = discord.Color.green()
    if tabelog_status == "closed":
        color = discord.Color.red()
    elif tabelog_status in {"relocated", "paused"}:
        color = discord.Color.orange()
    embed = discord.Embed(
        title=title,
        description=restaurant.comments,
        color=color,
    )
    embed.add_field(name="ID", value=str(restaurant.id), inline=True)
    embed.add_field(name="分類", value=restaurant.category, inline=True)
    if restaurant.area:
        embed.add_field(name="地區", value=restaurant.area, inline=True)
    visit_status = getattr(restaurant, "visit_status", "wishlist") or "wishlist"
    embed.add_field(
        name="造訪狀態",
        value=VISIT_STATUS_LABELS.get(visit_status, visit_status),
        inline=True,
    )
    if tabelog_status in TABELOG_STATUS_BADGES:
        embed.add_field(
            name="營業狀態",
            value=TABELOG_STATUS_BADGES[tabelog_status],
            inline=True,
        )
    if restaurant.recommended_by:
        embed.add_field(name="推薦者", value=restaurant.recommended_by, inline=True)
    if restaurant.tabelog_url:
        embed.add_field(name="食べログ", value=restaurant.tabelog_url, inline=False)
    if restaurant.google_maps_url:
        embed.add_field(name="Google Maps", value=restaurant.google_maps_url, inline=False)
    if url := build_shop_map_url(public_map_url, public_web_url, restaurant.id):
        embed.add_field(name="地圖查看", value=url, inline=False)
    thumbnail_url = discord_embed_image_url(restaurant.image_url, public_web_url=public_web_url)
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    price_lines = []
    if restaurant.lunch_budget_text:
        price_lines.append(f"午餐：{restaurant.lunch_budget_text}")
    if restaurant.dinner_budget_text:
        price_lines.append(f"晚餐：{restaurant.dinner_budget_text}")
    if price_lines:
        embed.add_field(name="價格", value="\n".join(price_lines), inline=False)
    if restaurant.business_hours_text:
        embed.add_field(name="營業時間", value=restaurant.business_hours_text[:1000], inline=False)
    if restaurant.keywords:
        embed.add_field(name="關鍵字", value=", ".join(restaurant.keywords), inline=False)
    if restaurant.tags:
        embed.add_field(name="Tags", value=", ".join(restaurant.tags), inline=False)
    return embed


class RestaurantSelect(discord.ui.Select):
    """Dropdown select for choosing a restaurant from query results (up to 25 options)."""

    def __init__(
        self,
        restaurants: list[Restaurant],
        *,
        get_db_fn: Callable[[], object],
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
    ) -> None:
        self._get_db_fn = get_db_fn
        self._render_embed_fn = render_embed_fn
        options = [
            discord.SelectOption(
                label=r.name[:100],
                description=" ".join(
                    part for part in (r.category, r.area or "", format_restaurant_status_tags(r)) if part
                )[:100],
                value=str(r.id),
            )
            for r in restaurants[:25]
        ]
        super().__init__(
            placeholder="選擇餐廳",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        restaurant = self._get_db_fn().get(int(self.values[0]))
        if not restaurant:
            await interaction.response.send_message("找不到這間餐廳，可能資料被刪除了。", ephemeral=True)
            return
        await interaction.response.send_message(embed=self._render_embed_fn(restaurant), ephemeral=True)


class RestaurantSelectView(discord.ui.View):
    """Discord View wrapping RestaurantSelect."""

    def __init__(
        self,
        restaurants: list[Restaurant],
        *,
        get_db_fn: Callable[[], object],
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
    ) -> None:
        super().__init__(timeout=180)
        self.add_item(
            RestaurantSelect(
                restaurants,
                get_db_fn=get_db_fn,
                render_embed_fn=render_embed_fn,
            )
        )


class SearchResultsView(discord.ui.View):
    """Paginated single-card view for restaurant search results."""

    def __init__(
        self,
        keyword: str,
        restaurants: list[Restaurant],
        *,
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
    ) -> None:
        super().__init__(timeout=180)
        self.keyword = keyword
        self.restaurants = restaurants
        self._render_embed_fn = render_embed_fn
        self.index = 0
        self.update_buttons()

    def current_embed(self) -> discord.Embed:
        embed = self._render_embed_fn(self.restaurants[self.index])
        embed.set_footer(text=f"{self.keyword} 搜尋結果 {self.index + 1} / {len(self.restaurants)}")
        return embed

    def update_buttons(self) -> None:
        self.previous_page.disabled = self.index <= 0
        self.next_page.disabled = self.index >= len(self.restaurants) - 1

    @discord.ui.button(label="上一頁", style=discord.ButtonStyle.secondary)
    async def previous_page(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.index = max(0, self.index - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    @discord.ui.button(label="下一頁", style=discord.ButtonStyle.primary)
    async def next_page(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.index = min(len(self.restaurants) - 1, self.index + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)


class AreaSelect(discord.ui.Select):
    """Area filter dropdown shown before SearchResultsView when multiple areas match."""

    def __init__(
        self,
        keyword: str,
        restaurants: list[Restaurant],
        *,
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
        search_results_view_cls: type[SearchResultsView] = SearchResultsView,
    ) -> None:
        self.keyword = keyword
        self.restaurants = restaurants
        self._render_embed_fn = render_embed_fn
        self._search_results_view_cls = search_results_view_cls
        areas = sorted({(restaurant.area or "未分類地區").strip() for restaurant in restaurants})
        options = [
            discord.SelectOption(
                label=area[:100],
                description=f"{sum(1 for restaurant in restaurants if (restaurant.area or '未分類地區').strip() == area)} 間",
                value=area,
            )
            for area in areas[:25]
        ]
        super().__init__(
            placeholder="選擇地區",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        area = self.values[0]
        restaurants = [
            restaurant
            for restaurant in self.restaurants
            if (restaurant.area or "未分類地區").strip() == area
        ]
        view = self._search_results_view_cls(
            f"{self.keyword} / {area}",
            restaurants,
            render_embed_fn=self._render_embed_fn,
        )
        await interaction.response.edit_message(
            content=f"找到 {len(restaurants)} 筆「{self.keyword}」在「{area}」的餐廳：",
            embed=view.current_embed(),
            view=view,
        )


class AreaSelectView(discord.ui.View):
    """Discord View container for AreaSelect."""

    def __init__(
        self,
        keyword: str,
        restaurants: list[Restaurant],
        *,
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
        search_results_view_cls: type[SearchResultsView] = SearchResultsView,
    ) -> None:
        super().__init__(timeout=180)
        self.add_item(
            AreaSelect(
                keyword,
                restaurants,
                render_embed_fn=render_embed_fn,
                search_results_view_cls=search_results_view_cls,
            )
        )


class RestaurantListView(discord.ui.View):
    """Paginated view for /list_restaurants keeping every page under 2000 chars."""

    def __init__(self, pages: list[str]) -> None:
        super().__init__(timeout=180)
        self.pages = pages
        self.index = 0
        self.update_buttons()

    def current_content(self) -> str:
        return self.pages[self.index]

    def update_buttons(self) -> None:
        self.previous_page.disabled = self.index <= 0
        self.next_page.disabled = self.index >= len(self.pages) - 1

    @discord.ui.button(label="上一頁", style=discord.ButtonStyle.secondary)
    async def previous_page(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.index = max(0, self.index - 1)
        self.update_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)

    @discord.ui.button(label="下一頁", style=discord.ButtonStyle.primary)
    async def next_page(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.index = min(len(self.pages) - 1, self.index + 1)
        self.update_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)


class CommentRestaurantSearchModal(discord.ui.Modal, title="篩選要追加評論的餐廳"):
    """Modal for narrowing CommentRestaurantSelectView by keyword or ID."""

    def __init__(self, view: CommentRestaurantSelectView) -> None:
        super().__init__(timeout=180)
        self.view = view
        self.keyword = discord.ui.TextInput(
            label="關鍵字（店名、地區、分類或 ID，留空顯示全部）",
            placeholder="例如：拉麵、新宿、26",
            default=view.query,
            required=False,
            max_length=100,
        )
        self.add_item(self.keyword)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.view.apply_filter(self.keyword.value)
        await interaction.response.edit_message(
            content=self.view.prompt_content(),
            view=self.view,
        )


class CommentRestaurantSelect(discord.ui.Select):
    """Select dropdown for appending a Discord message as a restaurant comment."""

    def __init__(
        self,
        restaurants: list[Restaurant],
        comment: str,
        created_by: str,
        source_message_id: int | None = None,
        *,
        placeholder: str = "選擇要追加評論的餐廳",
        row: int | None = None,
        get_db_fn: Callable[[], object],
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
    ) -> None:
        self.comment = comment
        self.created_by = created_by
        self.source_message_id = source_message_id
        self._get_db_fn = get_db_fn
        self._render_embed_fn = render_embed_fn
        options = [
            discord.SelectOption(
                label=(r.name or f"ID {r.id}")[:100],
                description=f"ID {r.id} / {r.category} {r.area or ''}".strip()[:100],
                value=str(r.id),
            )
            for r in restaurants[:DISCORD_SELECT_PAGE_SIZE]
        ]
        super().__init__(
            placeholder=placeholder[:150],
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        restaurant = self._get_db_fn().append_comment(
            restaurant_id=int(self.values[0]),
            comment=self.comment,
            created_by=self.created_by,
            source_message_id=self.source_message_id,
        )
        if not restaurant:
            await interaction.response.send_message("找不到這間餐廳，可能資料被刪除了。", ephemeral=True)
            return
        await interaction.response.edit_message(content="已追加評論。", view=None)
        await interaction.followup.send(
            "已把這則訊息追加成餐廳評論。",
            embed=self._render_embed_fn(restaurant),
            ephemeral=False,
        )


class CommentRestaurantSelectView(discord.ui.View):
    """Paginated & filterable view for attaching a comment to a restaurant."""

    def __init__(
        self,
        restaurants: list[Restaurant],
        comment: str,
        created_by: str,
        source_message_id: int | None = None,
        *,
        get_db_fn: Callable[[], object],
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
    ) -> None:
        super().__init__(timeout=180)
        self.all_restaurants = list(restaurants)
        self.filtered_restaurants = list(restaurants)
        self.comment = comment
        self.created_by = created_by
        self.source_message_id = source_message_id
        self._get_db_fn = get_db_fn
        self._render_embed_fn = render_embed_fn
        self.page = 0
        self.query = ""
        self.select: CommentRestaurantSelect | None = None
        self.previous_button: discord.ui.Button | None = None
        self.next_button: discord.ui.Button | None = None
        self.search_button: discord.ui.Button | None = None
        self.clear_button: discord.ui.Button | None = None
        self._rebuild_items()

    @property
    def total_pages(self) -> int:
        return max(
            1,
            (len(self.filtered_restaurants) + DISCORD_SELECT_PAGE_SIZE - 1) // DISCORD_SELECT_PAGE_SIZE,
        )

    def current_page_restaurants(self) -> list[Restaurant]:
        start = self.page * DISCORD_SELECT_PAGE_SIZE
        return self.filtered_restaurants[start : start + DISCORD_SELECT_PAGE_SIZE]

    def apply_filter(self, keyword: str) -> None:
        self.query = keyword.strip()
        self.filtered_restaurants = filter_restaurants_by_keyword(self.all_restaurants, self.query)
        self.page = 0
        self._rebuild_items()

    def prompt_content(self) -> str:
        if not self.filtered_restaurants:
            return (
                f"找不到符合「{self.query}」的餐廳（共 {len(self.all_restaurants)} 間）。"
                "請重新篩選或清除篩選。"
            )
        if len(self.all_restaurants) <= DISCORD_SELECT_PAGE_SIZE and not self.query:
            return "要把這則評論追加到哪間餐廳？"
        page_items = self.current_page_restaurants()
        start = self.page * DISCORD_SELECT_PAGE_SIZE + 1
        end = start + len(page_items) - 1
        filter_part = f"篩選「{self.query}」｜" if self.query else ""
        return (
            f"要把這則評論追加到哪間餐廳？"
            f"（{filter_part}第 {self.page + 1}/{self.total_pages} 頁，顯示第 {start}–{end} / 共 {len(self.filtered_restaurants)} 間）"
        )

    def _rebuild_items(self) -> None:
        self.clear_items()
        page_items = self.current_page_restaurants()
        if page_items:
            placeholder = (
                f"選擇要追加評論的餐廳（第 {self.page + 1}/{self.total_pages} 頁）"
                if self.total_pages > 1
                else "選擇要追加評論的餐廳"
            )
            self.select = CommentRestaurantSelect(
                page_items,
                self.comment,
                self.created_by,
                self.source_message_id,
                placeholder=placeholder,
                row=0,
                get_db_fn=self._get_db_fn,
                render_embed_fn=self._render_embed_fn,
            )
            self.add_item(self.select)
        else:
            self.select = None

        self.previous_button = None
        self.next_button = None
        self.search_button = None
        self.clear_button = None

        if len(self.all_restaurants) > DISCORD_SELECT_PAGE_SIZE or self.query:
            prev_btn = discord.ui.Button(
                label="上一頁",
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0 or not page_items,
                row=1,
            )
            prev_btn.callback = self._on_previous_page
            next_btn = discord.ui.Button(
                label="下一頁",
                style=discord.ButtonStyle.primary,
                disabled=self.page >= self.total_pages - 1 or not page_items,
                row=1,
            )
            next_btn.callback = self._on_next_page
            search_btn = discord.ui.Button(
                label="搜尋篩選",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            search_btn.callback = self._on_search
            self.previous_button = prev_btn
            self.next_button = next_btn
            self.search_button = search_btn
            self.add_item(prev_btn)
            self.add_item(next_btn)
            self.add_item(search_btn)

            if self.query:
                clear_btn = discord.ui.Button(
                    label="清除篩選",
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                clear_btn.callback = self._on_clear_filter
                self.clear_button = clear_btn
                self.add_item(clear_btn)

    async def _on_previous_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self._rebuild_items()
        await interaction.response.edit_message(content=self.prompt_content(), view=self)

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        self.page = min(self.total_pages - 1, self.page + 1)
        self._rebuild_items()
        await interaction.response.edit_message(content=self.prompt_content(), view=self)

    async def _on_search(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CommentRestaurantSearchModal(self))

    async def _on_clear_filter(self, interaction: discord.Interaction) -> None:
        self.apply_filter("")
        await interaction.response.edit_message(content=self.prompt_content(), view=self)


def _is_ephemeral_message(message: object | None) -> bool:
    return bool(getattr(getattr(message, "flags", None), "ephemeral", False))


async def _send_ephemeral(interaction: discord.Interaction, content: str) -> None:
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class SavedRestaurantEditModal(discord.ui.Modal):
    """Modal for quick-editing a saved restaurant's category and area."""

    def __init__(
        self,
        restaurant: Restaurant,
        *,
        on_submit_fn: Callable[[discord.Interaction, int, str, str | None], Awaitable[None]],
        is_allowed_channel_fn: Callable[[discord.Interaction], bool] | None = None,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(title="修改分類與地區", timeout=timeout)
        self.restaurant = restaurant
        self.on_submit_fn = on_submit_fn
        self._is_allowed_channel_fn = is_allowed_channel_fn
        self.category_input = discord.ui.TextInput(
            label="料理分類",
            default=(restaurant.category or "")[:60],
            required=True,
            max_length=60,
        )
        self.area_input = discord.ui.TextInput(
            label="地區",
            default=(restaurant.area or "")[:60],
            required=False,
            max_length=60,
        )
        self.add_item(self.category_input)
        self.add_item(self.area_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self._is_allowed_channel_fn is not None and not self._is_allowed_channel_fn(interaction):
            await _send_ephemeral(interaction, "目前無法在此頻道使用這個操作。")
            return
        category = self.category_input.value.strip()
        area = self.area_input.value.strip() or None
        if not category:
            await _send_ephemeral(interaction, "料理分類不可為空。")
            return
        await self.on_submit_fn(interaction, self.restaurant.id, category, area)


class _SavedVisitReviewModal(QuickVisitReviewModal):
    def __init__(self, restaurant: Restaurant, action_view: SavedRestaurantActionView) -> None:
        self._saved_restaurant: Restaurant | None = None

        async def _submit(
            restaurant_id: int,
            note: str,
            author: str,
            source_message_id: int | None,
        ) -> Restaurant | None:
            self._saved_restaurant = await action_view._save_visit(
                restaurant_id, note, author, source_message_id,
            )
            return self._saved_restaurant

        super().__init__(restaurant, on_submit_fn=_submit, japanese=False)
        self.action_view = action_view
        self.source_message_id = action_view.message_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.action_view.check_channel(interaction):
            return
        self.action_view.attach_message(getattr(interaction, "message", None))
        if self.source_message_id is None:
            self.source_message_id = self.action_view.message_id
        try:
            await super().on_submit(interaction)
        except Exception:
            await self.action_view.deny(interaction, "儲存失敗，請再試一次。")
            return
        if self._saved_restaurant is not None:
            await self.action_view.refresh_message(interaction)


class SavedRestaurantActionView(discord.ui.View):
    """Quick action bar attached to newly saved restaurant replies."""

    def __init__(
        self,
        restaurant: Restaurant,
        *,
        get_db_fn: Callable[[], object],
        is_allowed_channel_fn: Callable[[discord.Interaction], bool],
        mark_visit_status_fn: Callable[[int, str], Restaurant | None],
        update_category_area_fn: Callable[[int, str, str | None], Restaurant | None],
        render_embed_fn: Callable[[Restaurant], discord.Embed] = restaurant_embed,
        public_map_url: str | None = None,
        public_web_url: str | None = None,
        message_id: int | None = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.restaurant = restaurant
        self.message_id: int | None = message_id
        self._message: object | None = None
        self._action_lock = asyncio.Lock()
        self._get_db_fn = get_db_fn
        self._is_allowed_channel_fn = is_allowed_channel_fn
        self._mark_visit_status_fn = mark_visit_status_fn
        self._update_category_area_fn = update_category_area_fn
        self._render_embed_fn = render_embed_fn
        self._public_map_url = public_map_url
        self._public_web_url = public_web_url
        self.visit_button: discord.ui.Button | None = None
        self.add_note_button: discord.ui.Button | None = None
        self.edit_button: discord.ui.Button | None = None
        self.map_link_button: discord.ui.Button | None = None
        self._rebuild_items()

    def attach_message(self, message: object | None) -> None:
        if message is None:
            return
        msg_id = getattr(message, "id", None)
        if isinstance(msg_id, int) and not isinstance(msg_id, bool):
            self.message_id = msg_id
        if callable(getattr(message, "edit", None)) and not _is_ephemeral_message(message):
            self._message = message

    def _rebuild_items(self) -> None:
        self.clear_items()
        visited = (getattr(self.restaurant, "visit_status", "wishlist") or "wishlist") == "visited"
        if visited:
            visit_btn = discord.ui.Button(
                label="📌 改回想去",
                style=discord.ButtonStyle.secondary,
                row=0,
            )
            visit_btn.callback = self._on_mark_wishlist
            self.visit_button = visit_btn
            self.add_item(visit_btn)

            note_btn = discord.ui.Button(
                label="💬 追加心得",
                style=discord.ButtonStyle.secondary,
                row=0,
            )
            note_btn.callback = self._on_mark_visited
            self.add_note_button = note_btn
            self.add_item(note_btn)
        else:
            visit_btn = discord.ui.Button(
                label="✅ 改標已吃過／留評",
                style=discord.ButtonStyle.success,
                row=0,
            )
            visit_btn.callback = self._on_mark_visited
            self.visit_button = visit_btn
            self.add_note_button = None
            self.add_item(visit_btn)

        edit_btn = discord.ui.Button(
            label="✏️ 改分類／地區",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        edit_btn.callback = self._on_edit
        self.edit_button = edit_btn
        self.add_item(edit_btn)

        map_url = build_shop_map_url(self._public_map_url, self._public_web_url, self.restaurant.id)
        if map_url:
            self.map_link_button = discord.ui.Button(
                style=discord.ButtonStyle.link,
                label="🗺️ 查看地圖",
                url=map_url,
                row=0,
            )
            self.add_item(self.map_link_button)
        else:
            self.map_link_button = None

    async def deny(self, interaction: discord.Interaction, content: str) -> None:
        await _send_ephemeral(interaction, content)

    async def check_channel(self, interaction: discord.Interaction) -> bool:
        if self.is_finished() or not self._is_allowed_channel_fn(interaction):
            await self.deny(interaction, "目前無法在此頻道使用這個操作。")
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.check_channel(interaction)

    async def refresh_message(self, interaction: discord.Interaction | None = None) -> None:
        msg = getattr(interaction, "message", None) if interaction is not None else None
        if msg is not None and callable(getattr(msg, "edit", None)) and not _is_ephemeral_message(msg):
            target = msg
        elif self._message is not None and callable(getattr(self._message, "edit", None)) and not _is_ephemeral_message(self._message):
            target = self._message
        else:
            return
        try:
            await target.edit(embed=self._render_embed_fn(self.restaurant), view=self)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    async def _on_mark_visited(self, interaction: discord.Interaction) -> None:
        if not await self.check_channel(interaction):
            return
        self.attach_message(getattr(interaction, "message", None))
        await interaction.response.send_modal(_SavedVisitReviewModal(self.restaurant, self))

    async def _save_visit(
        self,
        restaurant_id: int,
        note: str,
        author: str,
        source_message_id: int | None,
    ) -> Restaurant | None:
        async with self._action_lock:
            updated = await asyncio.to_thread(
                self._save_visit_sync, restaurant_id, note, author, source_message_id,
            )
            if updated is not None:
                self.restaurant = updated
                self._rebuild_items()
            return updated

    def _save_visit_sync(
        self,
        restaurant_id: int,
        note: str,
        author: str,
        source_message_id: int | None,
    ) -> Restaurant | None:
        restaurant = self._mark_visit_status_fn(restaurant_id, "visited")
        if restaurant is not None and note:
            database = self._get_db_fn()
            already_saved = any(
                item.source_message_id == source_message_id
                and item.created_by == author
                and item.comment == note
                for item in database.comments_for(restaurant_id)
            )
            if not already_saved:
                restaurant = database.append_comment(
                    restaurant_id=restaurant_id,
                    comment=note,
                    created_by=author,
                    source_message_id=source_message_id,
                )
        return restaurant

    async def _on_mark_wishlist(self, interaction: discord.Interaction) -> None:
        if not await self.check_channel(interaction):
            return
        self.attach_message(getattr(interaction, "message", None))
        try:
            async with self._action_lock:
                updated = await asyncio.to_thread(
                    self._mark_visit_status_fn, self.restaurant.id, "wishlist",
                )
        except Exception:
            await self.deny(interaction, "更新失敗，請再試一次。")
            return
        if updated is None:
            await self.deny(interaction, "找不到這間餐廳，可能已被刪除了。")
            return
        self.restaurant = updated
        self._rebuild_items()
        edit_message = getattr(interaction.response, "edit_message", None)
        if (
            not interaction.response.is_done()
            and callable(edit_message)
            and not _is_ephemeral_message(getattr(interaction, "message", None))
        ):
            await edit_message(embed=self._render_embed_fn(updated), view=self)
            return
        await self.refresh_message(interaction)
        name = discord.utils.escape_markdown(updated.name)
        await self.deny(interaction, f"已將 **{name}** 改回想去（口袋名單）。")

    async def _on_edit(self, interaction: discord.Interaction) -> None:
        if not await self.check_channel(interaction):
            return
        self.attach_message(getattr(interaction, "message", None))
        await interaction.response.send_modal(
            SavedRestaurantEditModal(
                self.restaurant,
                on_submit_fn=self._submit_edit,
                is_allowed_channel_fn=self._is_allowed_channel_fn,
            )
        )

    async def _submit_edit(
        self,
        interaction: discord.Interaction,
        restaurant_id: int,
        category: str,
        area: str | None,
    ) -> None:
        if not await self.check_channel(interaction):
            return
        self.attach_message(getattr(interaction, "message", None))
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            async with self._action_lock:
                updated = await asyncio.to_thread(
                    self._update_category_area_fn, restaurant_id, category, area,
                )
        except Exception:
            await self.deny(interaction, "更新失敗，請再試一次。")
            return
        if updated is None:
            await self.deny(interaction, "找不到這間餐廳，可能已被刪除了。")
            return
        self.restaurant = updated
        self._rebuild_items()
        await self.refresh_message(interaction)
        name = discord.utils.escape_markdown(updated.name)
        await self.deny(interaction, f"已更新 **{name}** 的分類與地區。")

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()


@dataclass
class RecommendationReply:
    content: str
    candidates: list[Restaurant]
    shown: list[Restaurant]
    japanese: bool
    cards: dict[int, str]


class BotRecommendationActionView(RecommendationActionView):
    """Recommendation action bar with access control, DB refresh, and visit logging."""

    def __init__(
        self,
        state: RecommendationActionState,
        reply: RecommendationReply,
        *,
        get_db_fn: Callable[[], object],
        is_allowed_channel_fn: Callable[[discord.Interaction], bool],
        mark_visit_status_fn: Callable[[int, str], Restaurant | None],
        is_recommendable_fn: Callable[[Restaurant], bool] = _default_is_recommendable,
        trim_message_fn: Callable[[str], str] = trim_discord_message,
        public_map_url: str | None = None,
    ) -> None:
        self.message_id: int | None = None
        self._visit_lock = asyncio.Lock()
        self._restaurants = {r.id: r for r in reply.candidates}
        self._get_db_fn = get_db_fn
        self._is_allowed_channel_fn = is_allowed_channel_fn
        self._mark_visit_status_fn = mark_visit_status_fn
        self._is_recommendable_fn = is_recommendable_fn
        self._trim_message_fn = trim_message_fn
        shortlist_map_url_fn = (
            (lambda ids: build_shortlist_map_url(public_map_url, ids))
            if public_map_url
            else None
        )

        def render(restaurants, japanese, cycled):
            notice = ("候補を一周しました。" if japanese else "已看過全部店家，重新輪替。") if cycled else ""
            return self._trim_message_fn(
                "\n\n".join(filter(None, [notice, *(reply.cards[r.id] for r in restaurants)]))
            )

        super().__init__(
            state,
            resolve_restaurants_fn=lambda ids: [self._restaurants[i] for i in ids if i in self._restaurants],
            render_reroll_fn=render,
            format_lucky_draw_fn=lambda r, japanese: reply.cards[r.id],
            on_visit_review_fn=self.save_visit,
            shortlist_map_url_fn=shortlist_map_url_fn,
        )

    async def deny(self, interaction: discord.Interaction, content: str) -> None:
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def check_access(self, interaction: discord.Interaction, *, check_message: bool = True) -> bool:
        allowed = (
            not self.is_finished()
            and interaction.user.id == self.state.owner_user_id
            and interaction.channel_id == self.state.channel_id
            and self._is_allowed_channel_fn(interaction)
        )
        if check_message:
            allowed = (
                allowed
                and self.message_id is not None
                and getattr(interaction.message, "id", None) == self.message_id
            )
        if not allowed:
            await self.deny(
                interaction,
                "この操作は利用できません。" if self.state.japanese else "目前無法使用這個操作，請重新提出推薦請求。",
            )
        return allowed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.check_access(interaction)

    async def refresh_available(self) -> None:
        available = await asyncio.to_thread(self._get_db_fn().all)
        ids = {r.id for r in available if self._is_recommendable_fn(r)}
        self._restaurants = {rid: r for rid, r in self._restaurants.items() if rid in ids}

    async def _on_reroll(self, interaction: discord.Interaction) -> None:
        if await self.check_access(interaction):
            try:
                await interaction.response.defer()
                await self.refresh_available()
                view = self

                class RerollInteraction:
                    def __getattr__(self, name):
                        return getattr(interaction, name)

                    async def edit_original_response(self, **kwargs):
                        try:
                            return await interaction.edit_original_response(**kwargs)
                        except discord.NotFound:
                            sent = await interaction.followup.send(ephemeral=False, wait=True, **kwargs)
                            view.message_id = sent.id

                await super()._on_reroll(RerollInteraction())
            except Exception:
                await self.on_error(interaction, None, None)

    async def _on_lucky_draw(self, interaction: discord.Interaction) -> None:
        if await self.check_access(interaction):
            try:
                await interaction.response.defer()
                await self.refresh_available()
                await super()._on_lucky_draw(interaction)
            except Exception:
                await self.on_error(interaction, None, None)

    async def _on_quick_visit(self, interaction: discord.Interaction) -> None:
        if not await self.check_access(interaction):
            return
        await self.refresh_available()
        restaurants = self.resolve_restaurants_fn(self.state.current_ids)
        if len(restaurants) == 1:
            await interaction.response.send_modal(BotQuickVisitModal(restaurants[0], self))
        elif restaurants:
            view = QuickVisitShopSelectView(
                restaurants,
                on_visit_review_fn=self.save_visit,
                japanese=self.state.japanese,
                source_message_id=self.message_id,
            )

            async def select(click):
                if not await self.check_access(click, check_message=False):
                    return
                restaurant = next((r for r in restaurants if str(r.id) == view.select.values[0]), None)
                if restaurant is not None:
                    await click.response.send_modal(BotQuickVisitModal(restaurant, self))

            view.select.callback = select
            await interaction.response.send_message(
                "訪問したお店を選んでください。" if self.state.japanese else "請選擇你到訪的餐廳。",
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await self.deny(
                interaction,
                "このお店は見つかりませんでした。" if self.state.japanese else "找不到這間餐廳，可能已被刪除了。",
            )

    async def save_visit(
        self,
        restaurant_id: int,
        note: str,
        author: str,
        source_message_id: int | None,
    ) -> Restaurant | None:
        if restaurant_id not in self._restaurants or source_message_id != self.message_id:
            return None
        async with self._visit_lock:
            return await asyncio.to_thread(self._save_visit, restaurant_id, note, author, source_message_id)

    def _save_visit(
        self,
        restaurant_id: int,
        note: str,
        author: str,
        source_message_id: int | None,
    ) -> Restaurant | None:
        restaurant = self._mark_visit_status_fn(restaurant_id, "visited")
        if restaurant is not None and note:
            database = self._get_db_fn()
            already_saved = any(
                item.source_message_id == source_message_id
                and item.created_by == author
                and item.comment == note
                for item in database.comments_for(restaurant_id)
            )
            if not already_saved:
                restaurant = database.append_comment(
                    restaurant_id=restaurant_id,
                    comment=note,
                    created_by=author,
                    source_message_id=source_message_id,
                )
        return restaurant

    async def on_error(self, interaction, error, item):
        await self.deny(
            interaction,
            "保存または操作に失敗しました。もう一度お試しください。"
            if self.state.japanese
            else "儲存或操作失敗，請再試一次。",
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()


class BotQuickVisitModal(QuickVisitReviewModal):
    def __init__(self, restaurant: Restaurant, action_view: BotRecommendationActionView) -> None:
        super().__init__(restaurant, on_submit_fn=action_view.save_visit, japanese=action_view.state.japanese)
        self.action_view = action_view
        self.source_message_id = action_view.message_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if await self.action_view.check_access(interaction, check_message=False):
            try:
                await super().on_submit(interaction)
            except Exception:
                await self.action_view.on_error(interaction, None, None)


def recommendation_delivery(
    reply: str | RecommendationReply,
    request: str,
    owner_id: int | None,
    channel_id: int | None,
    *,
    action_view_factory: Callable[[RecommendationActionState, RecommendationReply], BotRecommendationActionView]
    | None = None,
    get_db_fn: Callable[[], object] | None = None,
    is_allowed_channel_fn: Callable[[discord.Interaction], bool] | None = None,
    mark_visit_status_fn: Callable[[int, str], Restaurant | None] | None = None,
    is_recommendable_fn: Callable[[Restaurant], bool] = _default_is_recommendable,
    trim_message_fn: Callable[[str], str] = trim_discord_message,
    public_map_url: str | None = None,
) -> tuple[str, BotRecommendationActionView | None]:
    if not isinstance(reply, RecommendationReply):
        return reply, None
    state = RecommendationActionState(
        request=request,
        candidate_ids=[r.id for r in reply.candidates],
        current_ids=[r.id for r in reply.shown],
        shown_ids=[r.id for r in reply.shown],
        japanese=reply.japanese,
        owner_user_id=owner_id,
        channel_id=channel_id,
    )
    if action_view_factory is not None:
        return reply.content, action_view_factory(state, reply)
    if get_db_fn is None or is_allowed_channel_fn is None or mark_visit_status_fn is None:
        raise ValueError(
            "recommendation_delivery requires action_view_factory or get_db_fn, "
            "is_allowed_channel_fn, and mark_visit_status_fn"
        )
    return reply.content, BotRecommendationActionView(
        state,
        reply,
        get_db_fn=get_db_fn,
        is_allowed_channel_fn=is_allowed_channel_fn,
        mark_visit_status_fn=mark_visit_status_fn,
        is_recommendable_fn=is_recommendable_fn,
        trim_message_fn=trim_message_fn,
        public_map_url=public_map_url,
    )
