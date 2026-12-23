from __future__ import annotations

"""Discord bot 主程式：事件入口、權限檢查、指令註冊與模組接線。"""

import asyncio
from collections import OrderedDict
import csv
from dataclasses import replace
import datetime as dt
import inspect
import io
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

import discord
from discord import app_commands
from dotenv import load_dotenv
from googleapiclient.errors import HttpError
from openai import OpenAI
import qa_engine

import bot_memory as _bot_memory
from bot_memory import (
    FOLLOWUP_CONTEXT_CAP, FOLLOWUP_TTL_SECONDS, PREVIOUS_EXCHANGE_INSTRUCTION,
    RecommendationContext, is_recommendation_reset, previous_recommendation_exchange,
    recommendation_reset_confirmation,
)
import bot_recommend as _bot_recommend
from bot_recommend import (
    FOOD_SEEDS, ITALIAN_TERMS, OPEN_NOW_INTENT_PHRASES, OPEN_SUNDAY_INTENT_PHRASES,
    PIZZA_TERMS, VISITED_INTENT_PHRASES, WISHLIST_INTENT_PHRASES,
    _ALL_STATUS_AND_TIME_PHRASES, _NORMALIZED_STATUS_AND_TIME_PHRASES, _is_status_or_time_phrase,
    cleanup_inline_recommendation_text, cleanup_search_keyword, diversify_recommendations,
    extract_status_and_time_filters, filter_restaurants_by_area, intent_search_terms,
    is_recommendable_restaurant, list_from_intent, merge_recommendation_intents,
    normalized_area_terms, parse_first_int, parse_recommendation_request, recommendation_budget,
    recommendation_detail_text, recommendation_hours_summary, recommendation_inline_triggers,
    recommendation_is_japanese, recommendation_is_placeholder, recommendation_price_text,
    recommendation_request_lines, recommendation_synonyms, recommendation_synonyms_for_text,
    recommendation_trigger_prefixes, remove_area_tokens, requests_pizza,
    restaurant_business_schedule, restaurant_matches_area_terms, restaurant_matches_budget,
    restaurant_open_sunday_state, score_restaurant_for_request, strip_recommendation_leading_words,
    strip_recommendation_mentions, strip_status_and_time_phrases, unique_texts,
)
import bot_views as _bot_views
from bot_views import (
    BotQuickVisitModal, CommentRestaurantSearchModal, DISCORD_MESSAGE_SAFE_LIMIT,
    DISCORD_SELECT_PAGE_SIZE, RecommendationReply, RestaurantListView,
    SavedRestaurantEditModal, TABELOG_STATUS_BADGES, VISIT_STATUS_LABELS,
    build_shortlist_map_url, filter_restaurants_by_keyword, format_comment_messages,
    format_patrol_tabelog_summary, format_restaurant_list_line, format_restaurant_status_tags,
    paginate_restaurant_list, trim_discord_message, unique_areas,
)
from db import (
    _UNSET as DB_UNSET, ChatMemoryMessage, Restaurant, RestaurantDB,
    normalize_search_text, normalize_visit_status,
)
from extractor import (
    MessageSnippet, check_tabelog_status, extract_coordinates_from_google_maps_url,
    extract_restaurant, fetch_tabelog_coordinates, fetch_tabelog_price_info,
    find_google_maps_url, find_instagram_url, find_tabelog_url,
    is_instagram_login_boilerplate, is_instagram_login_title,
)
from geo_search import extract_proximity_query
from hours_parser import TOKYO_TZ, serialize_business_hours
from openai_util import create_chat_completion, get_openai_model
from recommend_views import RecommendationActionState
from sheets_sync import sync_restaurants_to_sheet
from url_utils import sanitize_url, validate_url


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
OPENAI_MODEL = get_openai_model()
DB_PATH_VALUE = os.getenv("DB_PATH", "restaurants.sqlite3")
DB_PATH = Path(DB_PATH_VALUE)
if not DB_PATH.is_absolute():
    DB_PATH = BASE_DIR / DB_PATH
GOOGLE_SHEETS_ID = os.getenv("GOOGLE_SHEETS_ID", "").strip()
GOOGLE_SERVICE_ACCOUNT_FILE_VALUE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
GOOGLE_SERVICE_ACCOUNT_FILE = Path(GOOGLE_SERVICE_ACCOUNT_FILE_VALUE) if GOOGLE_SERVICE_ACCOUNT_FILE_VALUE else None
if GOOGLE_SERVICE_ACCOUNT_FILE and not GOOGLE_SERVICE_ACCOUNT_FILE.is_absolute():
    GOOGLE_SERVICE_ACCOUNT_FILE = BASE_DIR / GOOGLE_SERVICE_ACCOUNT_FILE
GOOGLE_SHEETS_WORKSHEET = os.getenv("GOOGLE_SHEETS_WORKSHEET", "restaurants").strip() or "restaurants"
GOOGLE_MY_MAPS_URL = os.getenv("GOOGLE_MY_MAPS_URL", "").strip()
PUBLIC_WEB_URL = os.getenv("PUBLIC_WEB_URL", "").strip()
PUBLIC_MAP_URL = os.getenv("PUBLIC_MAP_URL", "https://discord-bottaberogudb.org/map").strip()
AUTO_SAVE_RESTAURANT_LINKS = os.getenv("AUTO_SAVE_RESTAURANT_LINKS", "true").strip().lower() not in {"0", "false", "no", "off"}
ALLOWED_TEXT_CHANNEL_NAMES = {name.strip() for name in os.getenv("ALLOWED_TEXT_CHANNEL_NAMES", "食べログ").split(",") if name.strip()}
ALLOWED_TEXT_CHANNEL_IDS = {int(cid.strip()) for cid in os.getenv("ALLOWED_TEXT_CHANNEL_IDS", "").split(",") if cid.strip().isdigit()}
INGEST_API_SKIP_BOT_IDS = {int(uid.strip()) for uid in os.getenv("INGEST_API_SKIP_BOT_IDS", "").split(",") if uid.strip().isdigit()}
CHAT_MEMORY_ENABLED = os.getenv("CHAT_MEMORY_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
CHAT_MEMORY_RAW_LIMIT = int(os.getenv("CHAT_MEMORY_RAW_LIMIT", "100"))
CHAT_MEMORY_SUMMARY_BATCH = int(os.getenv("CHAT_MEMORY_SUMMARY_BATCH", "50"))
CHAT_MEMORY_MAX_MESSAGE_CHARS = int(os.getenv("CHAT_MEMORY_MAX_MESSAGE_CHARS", "800"))

recommendation_contexts: OrderedDict[tuple[int, int], RecommendationContext] = OrderedDict()

db = RestaurantDB(str(DB_PATH))
db.cleanup_comment_placeholders()
openai_client = OpenAI()
MESSAGE_ID_RE = re.compile(r"(\d{17,25})")

intents = discord.Intents.default()
intents.message_content = True

VISIT_STATUS_CHOICES = [
    app_commands.Choice(name="想去（口袋名單）", value="wishlist"),
    app_commands.Choice(name="已吃過（踩點）", value="visited"),
]
MARK_VISITED_CHOICES = [
    app_commands.Choice(name="已吃過（踩點）", value="visited"),
    app_commands.Choice(name="想去（口袋名單）", value="wishlist"),
]


def current_tokyo_now() -> dt.datetime:
    """Return current Asia/Tokyo timestamp (patchable for deterministic tests)."""
    return dt.datetime.now(TOKYO_TZ)


# --- Thin call-time wrappers preserving dynamic bot.* monkeypatch hooks ---

def remember_recommendation_context(
    user_id: int, channel_id: int, request: str, intent: dict[str, object],
    bot_message_id: int | None = None, *, last_bot_reply: str = "", now: float | None = None,
) -> None:
    _bot_memory.remember_recommendation_context(
        recommendation_contexts, user_id, channel_id, request, intent, bot_message_id,
        last_bot_reply=last_bot_reply, now=time.monotonic() if now is None else now,
        ttl_seconds=FOLLOWUP_TTL_SECONDS, context_cap=FOLLOWUP_CONTEXT_CAP,
    )


def load_recommendation_context(
    user_id: int, channel_id: int, *, now: float | None = None,
) -> RecommendationContext | None:
    return _bot_memory.load_recommendation_context(
        recommendation_contexts, user_id, channel_id,
        now=time.monotonic() if now is None else now, ttl_seconds=FOLLOWUP_TTL_SECONDS,
    )


def clear_recommendation_context(user_id: int, channel_id: int) -> None:
    _bot_memory.clear_recommendation_context(recommendation_contexts, user_id, channel_id)


def is_short_followup_answer(text: str) -> bool:
    return _bot_memory.is_short_followup_answer(
        text,
        parse_intent_fn=lambda t: sanitize_recommendation_intent(rule_based_recommendation_intent(t)),
        strip_phrases_fn=strip_status_and_time_phrases,
    )


def has_recommendation_constraints(text: str) -> bool:
    return _bot_memory.has_recommendation_constraints(
        text, parse_intent_fn=lambda t: sanitize_recommendation_intent(rule_based_recommendation_intent(t)),
    )


def message_followup_context(message: discord.Message) -> RecommendationContext | None:
    return _bot_memory.message_followup_context(
        message, bot_user=client.user, load_context_fn=load_recommendation_context,
        has_constraints_fn=has_recommendation_constraints, is_short_followup_fn=is_short_followup_answer,
    )


def summarize_chat_memory(existing_summary: str, messages: list[ChatMemoryMessage]) -> str:
    return _bot_memory.summarize_chat_memory(
        existing_summary, messages, openai_client=openai_client, model=OPENAI_MODEL,
        create_completion_fn=lambda client_obj, *, model, messages, temperature, max_completion_tokens, timeout: (
            create_chat_completion(
                client_obj, model=model, messages=messages, temperature=temperature,
                max_completion_tokens=max_completion_tokens, timeout=timeout,
            )
        ),
    )


async def remember_chat_message(message: discord.Message) -> None:
    await _bot_memory.remember_chat_message(
        message, db_provider=db, enabled=CHAT_MEMORY_ENABLED,
        max_message_chars=CHAT_MEMORY_MAX_MESSAGE_CHARS, raw_limit=CHAT_MEMORY_RAW_LIMIT,
        summary_batch=CHAT_MEMORY_SUMMARY_BATCH, compact_coro_fn=compact_chat_memory,
    )


async def compact_chat_memory(guild_id: int, channel_id: int) -> None:
    await _bot_memory.compact_chat_memory(
        guild_id, channel_id, db_provider=db, raw_limit=CHAT_MEMORY_RAW_LIMIT,
        summary_batch=CHAT_MEMORY_SUMMARY_BATCH, summarize_fn=summarize_chat_memory,
    )


def discord_embed_image_url(image_url: str | None) -> str | None:
    return _bot_views.discord_embed_image_url(image_url, public_web_url=PUBLIC_WEB_URL)


def restaurant_embed(restaurant: Restaurant) -> discord.Embed:
    return _bot_views.restaurant_embed(
        restaurant, public_map_url=PUBLIC_MAP_URL, public_web_url=PUBLIC_WEB_URL,
    )


class RestaurantSelect(_bot_views.RestaurantSelect):
    def __init__(self, restaurants: list[Restaurant], **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        super().__init__(restaurants, **kwargs)


class RestaurantSelectView(_bot_views.RestaurantSelectView):
    def __init__(self, restaurants: list[Restaurant], **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        super().__init__(restaurants, **kwargs)


class SearchResultsView(_bot_views.SearchResultsView):
    def __init__(self, keyword: str, restaurants: list[Restaurant], **kwargs) -> None:
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        super().__init__(keyword, restaurants, **kwargs)


class AreaSelect(_bot_views.AreaSelect):
    def __init__(self, keyword: str, restaurants: list[Restaurant], **kwargs) -> None:
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        kwargs.setdefault("search_results_view_cls", SearchResultsView)
        super().__init__(keyword, restaurants, **kwargs)


class AreaSelectView(_bot_views.AreaSelectView):
    def __init__(self, keyword: str, restaurants: list[Restaurant], **kwargs) -> None:
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        kwargs.setdefault("search_results_view_cls", SearchResultsView)
        super().__init__(keyword, restaurants, **kwargs)


class CommentRestaurantSelect(_bot_views.CommentRestaurantSelect):
    def __init__(self, restaurants: list[Restaurant], comment: str, created_by: str, source_message_id: int | None = None, **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        super().__init__(restaurants, comment, created_by, source_message_id, **kwargs)


class CommentRestaurantSelectView(_bot_views.CommentRestaurantSelectView):
    def __init__(self, restaurants: list[Restaurant], comment: str, created_by: str, source_message_id: int | None = None, **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        super().__init__(restaurants, comment, created_by, source_message_id, **kwargs)


class SavedRestaurantActionView(_bot_views.SavedRestaurantActionView):
    def __init__(self, restaurant: Restaurant, **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("is_allowed_channel_fn", is_allowed_interaction_channel)
        kwargs.setdefault("mark_visit_status_fn", mark_restaurant_visit_status)
        kwargs.setdefault("update_category_area_fn", update_restaurant_category_area)
        kwargs.setdefault("render_embed_fn", restaurant_embed)
        kwargs.setdefault("public_map_url", PUBLIC_MAP_URL)
        kwargs.setdefault("public_web_url", PUBLIC_WEB_URL)
        super().__init__(restaurant, **kwargs)


class BotRecommendationActionView(_bot_views.BotRecommendationActionView):
    def __init__(self, state: RecommendationActionState, reply: RecommendationReply, **kwargs) -> None:
        kwargs.setdefault("get_db_fn", lambda: db)
        kwargs.setdefault("is_allowed_channel_fn", is_allowed_interaction_channel)
        kwargs.setdefault("mark_visit_status_fn", mark_restaurant_visit_status)
        kwargs.setdefault("is_recommendable_fn", is_recommendable_restaurant)
        kwargs.setdefault("trim_message_fn", trim_discord_message)
        kwargs.setdefault("public_map_url", PUBLIC_MAP_URL)
        super().__init__(state, reply, **kwargs)


def recommendation_delivery(
    reply: str | RecommendationReply, request: str, owner_id: int | None, channel_id: int | None,
    *, public_map_url: str | None = None,
) -> tuple[str, BotRecommendationActionView | None]:
    resolved_map_url = PUBLIC_MAP_URL if public_map_url is None else public_map_url
    return _bot_views.recommendation_delivery(
        reply, request, owner_id, channel_id,
        action_view_factory=lambda state, rec_reply: BotRecommendationActionView(
            state, rec_reply, public_map_url=resolved_map_url,
        ),
        public_map_url=resolved_map_url,
    )


def restaurant_open_now_state(restaurant: Restaurant, *, now: dt.datetime | None = None) -> bool | None:
    return _bot_recommend.restaurant_open_now_state(restaurant, now=now, now_fn=lambda: current_tokyo_now())


def restaurant_hours_match_rank(
    restaurant: Restaurant, intent: dict[str, object], *, now: dt.datetime | None = None,
) -> int | None:
    return _bot_recommend.restaurant_hours_match_rank(restaurant, intent, now=now, now_fn=lambda: current_tokyo_now())


def select_ordered_recommendations(
    restaurants: list[Restaurant], *, intent: dict[str, object], limit: int, diversify: bool, now: dt.datetime | None = None,
) -> list[Restaurant]:
    return _bot_recommend.select_ordered_recommendations(
        restaurants, intent=intent, limit=limit, diversify=diversify, now=now, now_fn=lambda: current_tokyo_now(),
    )


def recommendation_known_values(limit: int = 120) -> dict[str, list[str]]:
    return _bot_recommend.recommendation_known_values(db_provider=db, limit=limit)


def known_recommendation_terms() -> list[str]:
    return _bot_recommend.known_recommendation_terms(db_provider=db)


def food_words_in_text(text: str) -> list[str]:
    return _bot_recommend.food_words_in_text(text, db_provider=db, known_values_fn=lambda: recommendation_known_values())


def looks_like_food_preference(text: str) -> bool:
    return _bot_recommend.looks_like_food_preference(text, db_provider=db, known_values_fn=lambda: recommendation_known_values())


def requested_food_terms(intent: dict[str, object]) -> list[str]:
    return _bot_recommend.requested_food_terms(intent, db_provider=db, known_values_fn=lambda: recommendation_known_values())


def recommendation_comments(restaurant: Restaurant) -> list[str]:
    return _bot_recommend.recommendation_comments(restaurant, db_provider=db)


def restaurant_has_recorded_pizza(restaurant: Restaurant) -> bool:
    return _bot_recommend.restaurant_has_recorded_pizza(restaurant, db_provider=db)


def restaurant_matches_requested_food(restaurant: Restaurant, request: str) -> bool:
    return _bot_recommend.restaurant_matches_requested_food(
        restaurant, request, db_provider=db, known_values_fn=lambda: recommendation_known_values(),
    )


def recommendation_tokens(request: str) -> list[str]:
    return _bot_recommend.recommendation_tokens(request, db_provider=db)


def sanitize_recommendation_intent(intent: dict[str, object]) -> dict[str, object]:
    return _bot_recommend.sanitize_recommendation_intent(
        intent, db_provider=db, known_values_fn=lambda: recommendation_known_values(),
    )


def rule_based_recommendation_intent(request: str) -> dict[str, object]:
    return _bot_recommend.rule_based_recommendation_intent(
        request, db_provider=db, known_values_fn=lambda: recommendation_known_values(),
    )


def merge_followup_request(
    context: RecommendationContext, request: str, intent: dict[str, object],
) -> tuple[str, dict[str, object]]:
    return _bot_recommend.merge_followup_request(
        context, request, intent, db_provider=db,
        known_values_fn=lambda: recommendation_known_values(),
        rule_based_intent_fn=lambda req: rule_based_recommendation_intent(req),
    )


def infer_recommendation_intent(
    request: str, memory_context: str = "", *, previous_exchange: dict[str, object] | None = None,
) -> dict[str, object]:
    return _bot_recommend.infer_recommendation_intent(
        request, memory_context=memory_context, previous_exchange=previous_exchange,
        openai_client=openai_client, model=OPENAI_MODEL,
        create_completion_fn=lambda client_obj, *, model, messages, temperature, max_completion_tokens, response_format, timeout: (
            create_chat_completion(
                client_obj, model=model, messages=messages, temperature=temperature,
                max_completion_tokens=max_completion_tokens, response_format=response_format, timeout=timeout,
            )
        ),
        db_provider=db, known_values_fn=lambda: recommendation_known_values(),
        rule_based_intent_fn=lambda req: rule_based_recommendation_intent(req),
    )


def recommendation_has_unsupported_atmosphere(text: str, restaurant: Restaurant) -> bool:
    return _bot_recommend.recommendation_has_unsupported_atmosphere(text, restaurant, db_provider=db)


def validated_recommendation_reason(reason: object, restaurant: Restaurant) -> str:
    return _bot_recommend.validated_recommendation_reason(reason, restaurant, db_provider=db)


def fallback_recommendation_reason(restaurant: Restaurant, *, japanese: bool = False) -> str:
    return _bot_recommend.fallback_recommendation_reason(restaurant, japanese=japanese, db_provider=db)


def clean_recommendation_reason(reason: object, restaurant: Restaurant, *, japanese: bool = False) -> str:
    return _bot_recommend.clean_recommendation_reason(reason, restaurant, japanese=japanese, db_provider=db)


def rank_recommendations_with_ai(
    request: str, candidates: list[Restaurant], memory_context: str = "",
    intent: dict[str, object] | None = None, *, previous_exchange: dict[str, object] | None = None,
) -> list[tuple[Restaurant, str]]:
    return _bot_recommend.rank_recommendations_with_ai(
        request, candidates, memory_context=memory_context, intent=intent, previous_exchange=previous_exchange,
        openai_client=openai_client, model=OPENAI_MODEL,
        create_completion_fn=lambda client_obj, *, model, messages, temperature, max_completion_tokens, response_format, timeout: (
            create_chat_completion(
                client_obj, model=model, messages=messages, temperature=temperature,
                max_completion_tokens=max_completion_tokens, response_format=response_format, timeout=timeout,
            )
        ),
        db_provider=db,
    )


def recommendation_is_broad(request: str, intent: dict[str, object]) -> bool:
    return _bot_recommend.recommendation_is_broad(
        request, intent, db_provider=db, known_values_fn=lambda: recommendation_known_values(),
    )


def area_fallback_candidates(
    restaurants: list[Restaurant], intent: dict[str, object], limit: int = 10, *, now: dt.datetime | None = None,
) -> list[Restaurant]:
    return _bot_recommend.area_fallback_candidates(
        restaurants, intent, limit=limit, now=now, now_fn=lambda: current_tokyo_now(),
    )


def no_match_alternatives(request: str, intent: dict[str, object]) -> list[Restaurant]:
    return _bot_recommend.no_match_alternatives(
        request, intent, db_provider=db, known_values_fn=lambda: recommendation_known_values(),
        now_fn=lambda: current_tokyo_now(),
    )


def recommendation_no_match_notice(
    request: str, intent: dict[str, object], *, japanese: bool, only_closed_matched: bool = False,
) -> str:
    return _bot_recommend.recommendation_no_match_notice(
        request, intent, japanese=japanese, only_closed_matched=only_closed_matched,
        db_provider=db, known_values_fn=lambda: recommendation_known_values(),
    )


def recommendation_candidates(
    request: str, memory_context: str = "", intent: dict[str, object] | None = None, limit: int = 10,
) -> list[Restaurant]:
    return _bot_recommend.recommendation_candidates(
        request, memory_context=memory_context, intent=intent, limit=limit,
        db_provider=db, now_fn=lambda: current_tokyo_now(), openai_client=openai_client, model=OPENAI_MODEL,
        known_values_fn=lambda: recommendation_known_values(),
        rule_based_intent_fn=lambda req: rule_based_recommendation_intent(req),
        infer_intent_fn=lambda req, memory_context="": infer_recommendation_intent(req, memory_context=memory_context),
    )


def render_recommendation_choices(
    choices: list[tuple[Restaurant, str]], *, japanese: bool = False,
    distance_badges: dict[int, str] | None = None, budget_request: bool = False, pizza_fallback: bool = False,
) -> str:
    return _bot_recommend.render_recommendation_choices(
        choices, japanese=japanese, distance_badges=distance_badges, budget_request=budget_request,
        pizza_fallback=pizza_fallback, public_map_url=PUBLIC_MAP_URL, public_web_url=PUBLIC_WEB_URL, db_provider=db,
    )


def build_recommendation_response(
    request: str, memory_context: str = "", *, intent: dict[str, object] | None = None,
    previous_exchange: dict[str, object] | None = None, with_actions: bool = False,
) -> str | RecommendationReply:
    return _bot_recommend.build_recommendation_response(
        request, memory_context=memory_context, intent=intent, previous_exchange=previous_exchange,
        with_actions=with_actions, db_provider=db, now_fn=lambda: current_tokyo_now(),
        openai_client=openai_client, model=OPENAI_MODEL,
        public_map_url=PUBLIC_MAP_URL, public_web_url=PUBLIC_WEB_URL,
        known_values_fn=lambda: recommendation_known_values(),
        rule_based_intent_fn=lambda req: rule_based_recommendation_intent(req),
        infer_intent_fn=lambda req, memory_context="", previous_exchange=None: infer_recommendation_intent(
            req, memory_context=memory_context, previous_exchange=previous_exchange
        ),
        candidates_fn=lambda req, memory_context="", intent=None, limit=10: recommendation_candidates(
            req, memory_context=memory_context, intent=intent, limit=limit
        ),
        rank_ai_fn=lambda req, cands, memory_context="", intent=None, previous_exchange=None: rank_recommendations_with_ai(
            req, cands, memory_context=memory_context, intent=intent, previous_exchange=previous_exchange
        ),
    )


def build_mention_qa_response(
    text: str, restaurants: list[Restaurant], classification: qa_engine.MentionClassification,
) -> str:
    return _bot_recommend.build_mention_qa_response(
        text, restaurants, classification, db_provider=db, now_fn=lambda: current_tokyo_now(),
        public_map_url=PUBLIC_MAP_URL, public_web_url=PUBLIC_WEB_URL,
        openai_client=openai_client, model=OPENAI_MODEL, qa_module=qa_engine,
    )


# --- Discord client, event handlers, and commands ---

def _unwrap_choice(value: app_commands.Choice[str] | str | None) -> str | None:
    return value.value if isinstance(value, app_commands.Choice) else value


def _extracted_wave2_fields(extracted: object) -> dict[str, object]:
    latitude = getattr(extracted, "latitude", None)
    longitude = getattr(extracted, "longitude", None)
    if latitude is None or longitude is None:
        coords = extract_coordinates_from_google_maps_url(
            sanitize_url(getattr(extracted, "google_maps_url", None))
        )
        latitude, longitude = coords if coords is not None else (None, None)
    hours_text = getattr(extracted, "business_hours_text", None)
    hours_json = serialize_business_hours(hours_text) if hours_text else None
    tabelog_status = getattr(extracted, "tabelog_status", "open") or "open"
    return {
        "latitude": latitude,
        "longitude": longitude,
        "business_hours_json": hours_json,
        "tabelog_status": tabelog_status,
    }


def _store_extracted_restaurant(
    result: object,
    *,
    source_channel_id: int,
    source_message_id: int | None,
    created_by: str,
    recommended_by: str | None,
) -> tuple[int, Restaurant | None]:
    wave2 = _extracted_wave2_fields(result)
    restaurant_id, _action, restaurant = db.upsert_restaurant_idempotent(
        name=result.name,
        category=result.category,
        area=result.area,
        tabelog_url=sanitize_url(result.tabelog_url),
        google_maps_url=sanitize_url(result.google_maps_url),
        comments=result.comments,
        keywords=result.keywords + [result.category],
        source_channel_id=source_channel_id,
        source_message_id=source_message_id,
        created_by=created_by,
        recommended_by=recommended_by,
        image_url=sanitize_url(result.image_url, image=True),
        lunch_budget_text=getattr(result, "lunch_budget_text", None),
        lunch_budget_min=getattr(result, "lunch_budget_min", None),
        lunch_budget_max=getattr(result, "lunch_budget_max", None),
        dinner_budget_text=getattr(result, "dinner_budget_text", None),
        dinner_budget_min=getattr(result, "dinner_budget_min", None),
        dinner_budget_max=getattr(result, "dinner_budget_max", None),
        price_updated_at=getattr(result, "price_updated_at", None),
        business_hours_text=getattr(result, "business_hours_text", None),
        business_hours_updated_at=getattr(result, "business_hours_updated_at", None),
        visit_status=normalize_visit_status(getattr(result, "visit_status", None) or "wishlist"),
        latitude=wave2["latitude"],
        longitude=wave2["longitude"],
        business_hours_json=wave2["business_hours_json"],
        tabelog_status=wave2["tabelog_status"],
    )
    return restaurant_id, restaurant


class RestaurantBot(discord.Client):
    """自訂 Discord Client，負責 Gateway 連線與 CommandTree 同步。"""

    def __init__(self) -> None:
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        commands = await self.tree.sync()
        print(f"Synced {len(commands)} slash commands: {', '.join(command.name for command in commands)}")


client = RestaurantBot()


@client.event
async def on_ready() -> None:
    print(f"Logged in as {client.user}")


@client.event
async def on_message(message: discord.Message) -> None:
    if not client.user or is_own_bot_message(message):
        return
    if not is_allowed_text_channel(message):
        return
    if getattr(message.author, "bot", False):
        if getattr(message.author, "id", None) in INGEST_API_SKIP_BOT_IDS:
            return
        if AUTO_SAVE_RESTAURANT_LINKS and message_has_restaurant_candidate(message):
            await auto_save_restaurant_from_message(message)
        return
    keyword = re.sub(rf"<@!?{client.user.id}>", "", message.content).strip()
    if AUTO_SAVE_RESTAURANT_LINKS and message_has_restaurant_candidate(message):
        await remember_chat_message(message)
        await auto_save_restaurant_from_message(message)
        return
    context = await asyncio.to_thread(message_followup_context, message)
    referenced = getattr(getattr(message, "reference", None), "resolved", None)
    replies_to_bot = getattr(getattr(referenced, "author", None), "id", None) == client.user.id
    saved = load_recommendation_context(message.author.id, message.channel.id)
    replies_to_bot = replies_to_bot or bool(
        saved
        and saved.bot_message_id is not None
        and getattr(getattr(message, "reference", None), "message_id", None) == saved.bot_message_id
    )
    if is_recommendation_reset(keyword) and (
        client.user in message.mentions or context is not None or replies_to_bot
    ):
        clear_recommendation_context(message.author.id, message.channel.id)
        await message.reply(
            recommendation_reset_confirmation(keyword),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    if replies_to_bot and not await asyncio.to_thread(has_recommendation_constraints, keyword):
        await remember_chat_message(message)
        return
    if client.user not in message.mentions and context is None:
        await remember_chat_message(message)
        return
    if context is None:
        previous = recommendation_contexts.get((message.author.id, message.channel.id))
        if previous is not None:
            previous.awaiting_followup = False

    if not keyword:
        await message.reply(
            "請在提到我後面加上關鍵字，例如：@食べログBOT 拉麵",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    if is_map_request(keyword):
        await send_map_url(message)
        return
    if is_web_request(keyword):
        await send_public_web_url(message)
        return
    if is_enrich_prices_message(keyword):
        await enrich_prices_from_message(message, keyword)
        return

    await route_mention_text(message, keyword, context=context)


def is_own_bot_message(message: object) -> bool:
    bot_id = getattr(client.user, "id", None) if client.user is not None else None
    author_id = getattr(getattr(message, "author", None), "id", None)
    return bot_id is not None and author_id == bot_id


def _serialize_message_embeds(message: object, *, base_content: str = "") -> tuple[list[str], list[str]]:
    text_lines: list[str] = []
    image_urls: list[str] = []
    seen_images: set[str] = set()
    for embed in getattr(message, "embeds", None) or ():
        title = getattr(embed, "title", None)
        cleaned_title = title.strip() if isinstance(title, str) else ""
        is_ig_login_embed = is_instagram_login_title(cleaned_title)
        if cleaned_title and not is_ig_login_embed:
            text_lines.append(cleaned_title)
        embed_url = getattr(embed, "url", None)
        cleaned_url = embed_url.strip() if isinstance(embed_url, str) else ""
        if cleaned_url and cleaned_url not in base_content and cleaned_url not in text_lines:
            text_lines.append(cleaned_url)
        description = getattr(embed, "description", None)
        cleaned_desc = description.strip() if isinstance(description, str) else ""
        if cleaned_desc and not (
            (is_ig_login_embed or bool(find_instagram_url(cleaned_url)))
            and is_instagram_login_boilerplate(cleaned_desc)
        ):
            text_lines.append(cleaned_desc)
        for field in getattr(embed, "fields", None) or ():
            fname = getattr(field, "name", None)
            fval = getattr(field, "value", None)
            name_text = fname.strip() if isinstance(fname, str) else ""
            val_text = fval.strip() if isinstance(fval, str) else ""
            if name_text and val_text:
                text_lines.append(f"{name_text}: {val_text}")
            elif val_text:
                text_lines.append(val_text)
            elif name_text:
                text_lines.append(name_text)
        image = getattr(embed, "image", None)
        thumb = getattr(embed, "thumbnail", None)
        for candidate in (
            getattr(image, "proxy_url", None),
            getattr(image, "url", None),
            getattr(thumb, "proxy_url", None),
            getattr(thumb, "url", None),
        ):
            if isinstance(candidate, str) and candidate.strip():
                cleaned_img = candidate.strip()
                if cleaned_img not in seen_images:
                    seen_images.add(cleaned_img)
                    image_urls.append(cleaned_img)
    return text_lines, image_urls


def has_restaurant_link(text: str) -> bool:
    return bool(find_tabelog_url(text) or find_google_maps_url(text) or find_instagram_url(text))


def message_has_restaurant_candidate(message: discord.Message) -> bool:
    content = getattr(message, "content", None) or ""
    if has_restaurant_link(content):
        return True
    embed_lines, _ = _serialize_message_embeds(message, base_content=content)
    return bool(embed_lines and has_restaurant_link("\n".join(embed_lines)))


def is_allowed_channel_object(channel: object) -> bool:
    channel_id = getattr(channel, "id", None)
    if ALLOWED_TEXT_CHANNEL_IDS:
        return bool(channel_id and int(channel_id) in ALLOWED_TEXT_CHANNEL_IDS)
    if not ALLOWED_TEXT_CHANNEL_NAMES:
        return True
    return getattr(channel, "name", "") in ALLOWED_TEXT_CHANNEL_NAMES


def is_allowed_text_channel(message: discord.Message) -> bool:
    return is_allowed_channel_object(message.channel)


def is_allowed_interaction_channel(interaction: discord.Interaction) -> bool:
    return is_allowed_channel_object(interaction.channel)


async def reject_disallowed_interaction_channel(interaction: discord.Interaction) -> bool:
    if is_allowed_interaction_channel(interaction):
        return False
    allowed = "、".join(f"#{name}" for name in sorted(ALLOWED_TEXT_CHANNEL_NAMES)) or "指定頻道"
    message = f"這個功能只在 {allowed} 可以使用。"
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return True


UNFURL_POLL_DELAYS = (1.5, 2.0, 2.5)
_pending_unfurl_events: dict[int, asyncio.Event] = {}


@client.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
    msg_id = getattr(payload, "message_id", None)
    event = _pending_unfurl_events.get(msg_id) if msg_id is not None else None
    if event is None:
        return
    data = getattr(payload, "data", None)
    if not isinstance(data, dict) or data.get("embeds"):
        event.set()


async def _wait_for_unfurl_or_delay(delay: float, event: asyncio.Event) -> None:
    if event.is_set():
        return
    sleep_task = asyncio.create_task(asyncio.sleep(delay))
    event_task = asyncio.create_task(event.wait())
    try:
        done, pending = await asyncio.wait(
            {sleep_task, event_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for task in done:
            task.result()
    except BaseException:
        for task in (sleep_task, event_task):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        raise


async def _refetch_message_with_embeds(
    message: discord.Message,
    *,
    delays: tuple[float, ...] | list[float] | None = None,
) -> discord.Message:
    if getattr(message, "embeds", None):
        return message
    message_id = getattr(message, "id", None)
    channel = getattr(message, "channel", None)
    fetch_message = getattr(channel, "fetch_message", None)
    if message_id is None or not callable(fetch_message):
        return message

    poll_delays = UNFURL_POLL_DELAYS if delays is None else delays
    latest = message
    event = asyncio.Event()
    _pending_unfurl_events[message_id] = event
    try:
        for delay in poll_delays:
            await _wait_for_unfurl_or_delay(delay, event)
            event.clear()
            try:
                fetched = fetch_message(message_id)
                if inspect.isawaitable(fetched):
                    fetched = await fetched
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, OSError):
                return latest
            if fetched is not None:
                latest = fetched
                if getattr(fetched, "embeds", None):
                    return fetched
        return latest
    finally:
        if _pending_unfurl_events.get(message_id) is event:
            _pending_unfurl_events.pop(message_id, None)


async def auto_save_restaurant_from_message(message: discord.Message) -> None:
    snippets = await snippets_for_target_message(message)
    if not snippets:
        return

    content = getattr(message, "content", None) or ""
    has_direct_restaurant_url = (
        not getattr(getattr(message, "author", None), "bot", False)
        and bool(find_tabelog_url(content) or find_google_maps_url(content))
    )

    try:
        result = await asyncio.to_thread(
            extract_restaurant,
            client=openai_client,
            model=OPENAI_MODEL,
            messages=snippets,
        )
    except Exception as exc:
        print(f"auto_save_restaurant failed: {exc}")
        if has_direct_restaurant_url:
            await message.reply(
                "我看到餐廳連結了，但剛剛自動保存失敗。可以稍後再試，或用右鍵「保存餐廳資訊」。",
                mention_author=False,
            )
        return

    post_kind = getattr(result, "post_kind", "single_restaurant")
    if (
        (not result.name or post_kind != "single_restaurant")
        and not getattr(message, "embeds", None)
        and has_restaurant_link(content)
    ):
        refetched = await _refetch_message_with_embeds(message)
        if getattr(refetched, "embeds", None):
            retry_snippets = await snippets_for_target_message(refetched)
            if retry_snippets:
                try:
                    result = await asyncio.to_thread(
                        extract_restaurant,
                        client=openai_client,
                        model=OPENAI_MODEL,
                        messages=retry_snippets,
                    )
                    post_kind = getattr(result, "post_kind", "single_restaurant")
                except Exception as exc:
                    print(f"auto_save_restaurant failed: {exc}")
                    if has_direct_restaurant_url:
                        await message.reply(
                            "我看到餐廳連結了，但剛剛自動保存失敗。可以稍後再試，或用右鍵「保存餐廳資訊」。",
                            mention_author=False,
                        )
                    return

    if not result.name or post_kind != "single_restaurant":
        if has_direct_restaurant_url:
            await message.reply(
                "我看到餐廳連結了，但抓不到店名，所以先不自動保存。",
                mention_author=False,
            )
        return

    restaurant_id, restaurant = _store_extracted_restaurant(
        result,
        source_channel_id=message.channel.id,
        source_message_id=message.id,
        created_by="auto-save",
        recommended_by=getattr(message.author, "display_name", str(message.author)),
    )
    view = SavedRestaurantActionView(restaurant) if restaurant else None
    sent = await message.reply(
        f"已自動儲存這間餐廳。餐廳 ID：{restaurant_id}\n推薦者：{message.author.display_name}",
        embed=restaurant_embed(restaurant) if restaurant else None,
        view=view,
        mention_author=False,
    )
    if view is not None:
        view.attach_message(sent)


@client.tree.context_menu(name="保存餐廳資訊")
async def save_restaurant_from_message(interaction: discord.Interaction, message: discord.Message) -> None:
    if await reject_disallowed_interaction_channel(interaction):
        return
    await interaction.response.defer(thinking=True, ephemeral=True)
    snippets = await snippets_for_target_message(message)
    await save_extracted_restaurant(
        interaction=interaction,
        snippets=snippets,
        source_message_id=message.id,
        recommended_by=getattr(message.author, "display_name", str(message.author)),
    )


@client.tree.context_menu(name="保存為餐廳評論")
async def save_comment_from_message(interaction: discord.Interaction, message: discord.Message) -> None:
    if await reject_disallowed_interaction_channel(interaction):
        return
    comment = format_comment_messages([message])
    if not comment:
        await interaction.response.send_message("這則訊息沒有可保存的文字或附件。", ephemeral=True)
        return
    restaurants = db.all()
    if not restaurants:
        await interaction.response.send_message("目前還沒有餐廳資料，請先保存餐廳資訊。", ephemeral=True)
        return
    view = CommentRestaurantSelectView(restaurants, comment, interaction.user.display_name, message.id)
    await interaction.response.send_message(view.prompt_content(), view=view, ephemeral=True)


@client.tree.command(name="save_restaurant", description="請改用訊息右鍵選單保存指定餐廳資訊")
async def save_restaurant(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        "現在請對要保存的那則訊息按右鍵或長按，選「應用程式」→「保存餐廳資訊」。"
        "這樣我只會讀取你指定的那則訊息，不會再往上抓最近幾則。",
        ephemeral=True,
    )


async def save_extracted_restaurant(
    *,
    interaction: discord.Interaction,
    snippets: list[MessageSnippet],
    source_message_id: int | None,
    recommended_by: str | None = None,
) -> None:
    if not snippets:
        await interaction.followup.send("這則訊息沒有可讀取的文字或附件，我先不存。", ephemeral=True)
        return

    try:
        result = await asyncio.to_thread(
            extract_restaurant,
            client=openai_client,
            model=OPENAI_MODEL,
            messages=snippets,
        )
    except TimeoutError:
        await interaction.followup.send("處理逾時了。食べログ或 AI 回應太慢，請稍後再試一次。", ephemeral=True)
        return
    except Exception as exc:
        print(f"save_restaurant failed: {exc}")
        await interaction.followup.send(
            "剛剛處理失敗了。請確認 OpenAI API key、網路連線，或稍後再試一次。",
            ephemeral=True,
        )
        return

    if not result.name or getattr(result, "post_kind", "single_restaurant") != "single_restaurant":
        await interaction.followup.send(
            f"這段我先不存：{result.reason or '找不到單一餐廳資訊。'}",
            ephemeral=True,
        )
        return

    restaurant_id, restaurant = _store_extracted_restaurant(
        result,
        source_channel_id=interaction.channel_id or 0,
        source_message_id=source_message_id,
        created_by=interaction.user.display_name,
        recommended_by=recommended_by,
    )
    recommender_line = f"\n推薦者：{recommended_by}" if recommended_by else ""
    view = SavedRestaurantActionView(restaurant) if restaurant else None
    sent = await interaction.followup.send(
        f"已儲存這間餐廳。餐廳 ID：{restaurant_id}{recommender_line}",
        embed=restaurant_embed(restaurant) if restaurant else None,
        view=view,
        ephemeral=False,
        wait=True,
    )
    if view is not None:
        view.attach_message(sent)


async def snippets_for_target_message(message: discord.Message) -> list[MessageSnippet]:
    messages: list[discord.Message] = []
    referenced = await fetch_referenced_message(message)
    if (
        referenced
        and not is_own_bot_message(referenced)
        and (
            not getattr(getattr(referenced, "author", None), "bot", False)
            or message_has_restaurant_candidate(referenced)
        )
    ):
        messages.append(referenced)
    if not is_own_bot_message(message):
        messages.append(message)
    return [message_to_snippet(msg) for msg in messages]


async def fetch_referenced_message(message: discord.Message) -> discord.Message | None:
    reference = getattr(message, "reference", None)
    if not reference or not reference.message_id:
        return None
    if isinstance(reference.resolved, discord.Message):
        return reference.resolved
    channel = message.channel
    if hasattr(channel, "fetch_message"):
        try:
            return await channel.fetch_message(reference.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    return None


def message_to_snippet(message: discord.Message) -> MessageSnippet:
    base_content = getattr(message, "content", None) or ""
    embed_lines, embed_images = _serialize_message_embeds(message, base_content=base_content)
    if embed_lines:
        embed_text = "\n".join(embed_lines)
        content = f"{base_content}\n{embed_text}" if base_content.strip() else embed_text
    else:
        content = base_content
    attachment_urls: list[str] = []
    seen_urls: set[str] = set()
    for attachment in getattr(message, "attachments", None) or ():
        url = getattr(attachment, "url", None)
        if isinstance(url, str) and url.strip() and url.strip() not in seen_urls:
            seen_urls.add(url.strip())
            attachment_urls.append(url.strip())
    for url in embed_images:
        if url not in seen_urls:
            seen_urls.add(url)
            attachment_urls.append(url)
    author_obj = getattr(message, "author", None)
    author_name = getattr(author_obj, "display_name", None) or str(author_obj or "")
    return MessageSnippet(
        author=author_name,
        content=content,
        attachment_urls=attachment_urls,
    )


@client.tree.command(name="find_restaurant", description="用關鍵字查詢已儲存餐廳")
@app_commands.describe(keyword="例如：拉麵、咖啡、澀谷、家系")
async def find_restaurant(interaction: discord.Interaction, keyword: str) -> None:
    restaurants = db.search(keyword)
    if not restaurants:
        await interaction.response.send_message(f"目前沒有找到「{keyword}」。", ephemeral=True)
        return

    areas = unique_areas(restaurants)
    if len(areas) > 1:
        await interaction.response.send_message(
            f"找到 {len(restaurants)} 筆「{keyword}」相關餐廳，請先選擇地區：",
            view=AreaSelectView(keyword, restaurants),
            ephemeral=True,
        )
        return

    view = SearchResultsView(keyword, restaurants)
    await interaction.response.send_message(
        f"找到 {len(restaurants)} 筆「{keyword}」相關餐廳：",
        embed=view.current_embed(),
        view=view,
        ephemeral=True,
    )


@client.tree.command(name="reset", description="清除你在目前頻道的推薦上下文並開始新話題")
async def reset(interaction: discord.Interaction) -> None:
    clear_recommendation_context(interaction.user.id, interaction.channel_id)
    await interaction.response.send_message(
        recommendation_reset_confirmation("重新開始"),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@client.tree.command(name="recommend", description="從資料庫餐廳中推薦符合條件的店")
@app_commands.describe(request="例如：新宿 家系 濃厚 1500，或：池袋 豬排")
async def recommend(interaction: discord.Interaction, request: str) -> None:
    await send_recommendation_interaction(interaction, request)


@client.tree.command(name="recommend_restaurant", description="從資料庫餐廳中推薦符合條件的店")
@app_commands.describe(request="例如：新宿 家系 濃厚 1500，或：池袋 豬排")
async def recommend_restaurant(interaction: discord.Interaction, request: str) -> None:
    await send_recommendation_interaction(interaction, request)


@client.tree.command(name="recommed", description="推薦餐廳指令的拼字容錯")
@app_commands.describe(request="例如：新宿 家系 濃厚 1500，或：池袋 豬排")
async def recommed(interaction: discord.Interaction, request: str) -> None:
    await send_recommendation_interaction(interaction, request)


async def send_recommendation_interaction(interaction: discord.Interaction, request: str) -> None:
    await interaction.response.defer(thinking=True, ephemeral=False)
    memory_context = ""
    if interaction.guild_id and interaction.channel_id:
        memory_context = db.chat_memory_context(
            guild_id=interaction.guild_id, channel_id=interaction.channel_id,
        )
    context = None
    if getattr(interaction, "user", None) is not None and interaction.channel_id is not None:
        context = load_recommendation_context(interaction.user.id, interaction.channel_id)
    previous_exchange = previous_recommendation_exchange(context)
    intent = await asyncio.to_thread(
        infer_recommendation_intent,
        request,
        memory_context=memory_context,
        previous_exchange=previous_exchange,
    )
    content = await asyncio.to_thread(
        build_recommendation_response,
        request,
        memory_context=memory_context,
        intent=intent,
        previous_exchange=previous_exchange,
        with_actions=True,
    )
    content, view = recommendation_delivery(
        content, request, getattr(getattr(interaction, "user", None), "id", None), interaction.channel_id,
        public_map_url=PUBLIC_MAP_URL,
    )
    sent = await interaction.followup.send(
        content, ephemeral=False, allowed_mentions=discord.AllowedMentions.none(), wait=True, view=view,
    )
    if view is not None:
        view.message_id = getattr(sent, "id", None)
    if getattr(interaction, "user", None) is not None and interaction.channel_id is not None:
        remember_recommendation_context(
            interaction.user.id, interaction.channel_id, request, intent,
            bot_message_id=getattr(sent, "id", None), last_bot_reply=content,
        )


async def route_mention_text(
    target: discord.Message, text: str, *, context: RecommendationContext | None = None,
) -> None:
    """Keep active recommendation turns ahead of factual mention classification."""
    request = parse_recommendation_request(text)
    if context is not None:
        await send_recommendations(target, text if request is None else request, context=context)
        return
    restaurants = await asyncio.to_thread(db.all)
    areas = {normalize_search_text(r.area) for r in restaurants if r.area}
    classification_restaurants = [
        replace(
            r,
            tags=[term for term in r.tags if normalize_search_text(term) not in areas],
            keywords=[term for term in r.keywords if normalize_search_text(term) not in areas],
        )
        for r in restaurants
    ]
    food_preference = await asyncio.to_thread(looks_like_food_preference, text) and bool(
        re.search(r"想吃|想喝|想要|要吃|吃點|食べたい|食べる|飲みたい|\b(?:want|craving)\b", text, re.I)
    )
    visit_filter, open_now_filter, open_sunday_filter = extract_status_and_time_filters(text)
    classification = qa_engine.classify_mention_query(
        text, classification_restaurants, known_areas=areas, known_food_terms=FOOD_SEEDS,
        has_proximity=extract_proximity_query(text) is not None,
        has_explicit_recommend_trigger=request is not None or food_preference,
        has_status_or_time_filter=bool(visit_filter or open_now_filter or open_sunday_filter),
    )
    if classification.mode == "recommend":
        await send_recommendations(target, text if request is None else request)
        return
    if classification.mode in {"shop_qa", "compare", "collection_qa"}:
        response = await asyncio.to_thread(build_mention_qa_response, text, restaurants, classification)
        await target.reply(response, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        return
    keyword = cleanup_search_keyword(text)
    if not keyword:
        await target.reply(
            "請在提到我後面加上關鍵字，例如：@食べログBOT 拉麵",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    elif is_map_request(keyword):
        await send_map_url(target)
    elif is_web_request(keyword):
        await send_public_web_url(target)
    elif is_enrich_prices_message(keyword):
        await enrich_prices_from_message(target, keyword)
    else:
        await send_search_results(target, keyword)


async def send_recommendations(
    target: discord.Message, request: str, *, context: RecommendationContext | None = None,
) -> None:
    """Reply to a mention-based recommendation request."""
    user_request = request
    if client.user and isinstance(getattr(target, "content", None), str):
        user_request = re.sub(rf"<@!?{client.user.id}>", "", target.content).strip()
    previous = context
    if getattr(target, "author", None) is not None and getattr(target, "channel", None) is not None:
        previous = load_recommendation_context(target.author.id, target.channel.id)
    previous_exchange = previous_recommendation_exchange(previous)
    if not request:
        question = "想找什麼類型呢？例如：`@食べログBOT 找 新宿 家系 濃厚`"
        sent = await target.reply(
            question, mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )
        if getattr(target, "author", None) is not None and getattr(target, "channel", None) is not None:
            remember_recommendation_context(
                target.author.id, target.channel.id, user_request, {},
                bot_message_id=getattr(sent, "id", None), last_bot_reply=question,
            )
        return
    status = await target.reply(
        "正在從已儲存的餐廳裡挑候選...", mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
    )
    memory_context = ""
    if target.guild:
        memory_context = await asyncio.to_thread(
            db.chat_memory_context, guild_id=target.guild.id, channel_id=target.channel.id,
        )
    if context is not None:
        followup = request
        local = await asyncio.to_thread(
            lambda: sanitize_recommendation_intent(rule_based_recommendation_intent(followup))
        )
        request, carried = await asyncio.to_thread(merge_followup_request, context, followup, local)
        inferred = await asyncio.to_thread(
            infer_recommendation_intent,
            request,
            memory_context=memory_context,
            previous_exchange=previous_exchange,
        )
        intent = merge_recommendation_intents(inferred, carried)
        for key in (
            "area_terms", "food_terms", "exclude_terms", "budget",
            "response_japanese", "visit_status", "open_now", "open_sunday",
        ):
            intent[key] = carried[key]
        if carried.get("proximity_text"):
            intent["proximity_text"] = carried["proximity_text"]
    else:
        intent = await asyncio.to_thread(
            infer_recommendation_intent,
            request,
            memory_context=memory_context,
            previous_exchange=previous_exchange,
        )
    response = await asyncio.to_thread(
        build_recommendation_response,
        request,
        memory_context=memory_context,
        intent=intent,
        previous_exchange=previous_exchange,
        with_actions=True,
    )
    response, view = recommendation_delivery(
        response, request,
        getattr(getattr(target, "author", None), "id", None),
        getattr(getattr(target, "channel", None), "id", None),
        public_map_url=PUBLIC_MAP_URL,
    )
    if view is not None:
        view.message_id = getattr(status, "id", None)
    await status.edit(content=response, view=view, allowed_mentions=discord.AllowedMentions.none())
    if getattr(target, "author", None) is not None and getattr(target, "channel", None) is not None:
        remember_recommendation_context(
            target.author.id, target.channel.id, user_request, intent,
            bot_message_id=getattr(status, "id", None), last_bot_reply=response,
        )


async def send_search_results(target: discord.Message, keyword: str) -> None:
    recommendation_request = parse_recommendation_request(keyword)
    if recommendation_request is not None:
        await send_recommendations(target, recommendation_request)
        return

    restaurants = await asyncio.to_thread(db.search, keyword)
    if not restaurants:
        if await asyncio.to_thread(looks_like_food_preference, keyword):
            await send_recommendations(target, keyword)
            return
        await target.reply(
            f"目前沒有找到「{keyword}」。", mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    areas = unique_areas(restaurants)
    if len(areas) > 1:
        await target.reply(
            f"找到 {len(restaurants)} 筆「{keyword}」相關餐廳，請先選擇地區：",
            view=AreaSelectView(keyword, restaurants),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    view = SearchResultsView(keyword, restaurants)
    await target.reply(
        f"找到 {len(restaurants)} 筆「{keyword}」相關餐廳：",
        embed=view.current_embed(),
        view=view,
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def reject_non_admin_interaction(interaction: discord.Interaction) -> bool:
    permissions = getattr(interaction.user, "guild_permissions", None)
    if interaction.guild is None or not permissions or not (permissions.manage_guild or permissions.administrator):
        await interaction.response.send_message(
            "此指令僅限伺服器中具備「管理伺服器」或「管理員」權限的成員使用。",
            ephemeral=True,
        )
        return True
    return False


@client.tree.command(name="list_restaurants", description="列出已儲存的餐廳與 ID")
async def list_restaurants(interaction: discord.Interaction) -> None:
    if await reject_disallowed_interaction_channel(interaction):
        return
    restaurants = db.all()
    if not restaurants:
        await interaction.response.send_message(
            "目前資料庫裡沒有餐廳。請先對餐廳訊息使用「保存餐廳資訊」。", ephemeral=True,
        )
        return
    pages = paginate_restaurant_list(restaurants)
    if len(pages) == 1:
        await interaction.response.send_message(pages[0], ephemeral=True)
        return
    view = RestaurantListView(pages)
    await interaction.response.send_message(view.current_content(), view=view, ephemeral=True)


def update_restaurant_from_edit(
    *, restaurant_id: int, name: str | None = None, category: str | None = None,
    area: str | None = None, tabelog_url: str | None = None, google_maps_url: str | None = None,
    comments: str | None = None, keywords: str | None = None, visit_status: str | object = DB_UNSET,
) -> Restaurant | None:
    restaurant = db.get(restaurant_id)
    if not restaurant:
        return None
    return db.update_restaurant(
        restaurant_id=restaurant_id,
        name=name if name is not None else restaurant.name,
        category=category if category is not None else restaurant.category,
        area=area if area is not None else restaurant.area,
        tabelog_url=tabelog_url if tabelog_url is not None else restaurant.tabelog_url,
        google_maps_url=google_maps_url if google_maps_url is not None else restaurant.google_maps_url,
        comments=comments,
        keywords=parse_keywords(keywords) if keywords is not None else restaurant.keywords,
        recommended_by=restaurant.recommended_by,
        image_url=restaurant.image_url,
        business_hours_text=restaurant.business_hours_text,
        business_hours_updated_at=restaurant.business_hours_updated_at,
        visit_status=visit_status,
        latitude=DB_UNSET, longitude=DB_UNSET, business_hours_json=DB_UNSET,
        tabelog_status=DB_UNSET, tabelog_status_checked_at=DB_UNSET,
    )


def mark_restaurant_visit_status(restaurant_id: int, status: str) -> Restaurant | None:
    restaurant = db.get(restaurant_id)
    if not restaurant:
        return None
    return db.update_restaurant(
        restaurant_id=restaurant_id, name=restaurant.name, category=restaurant.category,
        area=restaurant.area, tabelog_url=restaurant.tabelog_url, google_maps_url=restaurant.google_maps_url,
        comments=None, keywords=restaurant.keywords, recommended_by=restaurant.recommended_by,
        image_url=restaurant.image_url, business_hours_text=restaurant.business_hours_text,
        business_hours_updated_at=restaurant.business_hours_updated_at,
        visit_status=normalize_visit_status(status),
        latitude=DB_UNSET, longitude=DB_UNSET, business_hours_json=DB_UNSET,
        tabelog_status=DB_UNSET, tabelog_status_checked_at=DB_UNSET,
    )


def update_restaurant_category_area(
    restaurant_id: int, category: str, area: str | None,
) -> Restaurant | None:
    restaurant = db.get(restaurant_id)
    if not restaurant:
        return None
    return db.update_restaurant(
        restaurant_id=restaurant_id,
        name=restaurant.name,
        category=category,
        area=area,
        tabelog_url=restaurant.tabelog_url,
        google_maps_url=restaurant.google_maps_url,
        comments=None,
        keywords=list(dict.fromkeys([*restaurant.keywords, *restaurant.tags])),
        recommended_by=restaurant.recommended_by,
        image_url=restaurant.image_url,
        lunch_budget_text=restaurant.lunch_budget_text,
        lunch_budget_min=restaurant.lunch_budget_min,
        lunch_budget_max=restaurant.lunch_budget_max,
        dinner_budget_text=restaurant.dinner_budget_text,
        dinner_budget_min=restaurant.dinner_budget_min,
        dinner_budget_max=restaurant.dinner_budget_max,
        price_updated_at=restaurant.price_updated_at,
        business_hours_text=restaurant.business_hours_text,
        business_hours_updated_at=restaurant.business_hours_updated_at,
        visit_status=DB_UNSET,
        latitude=DB_UNSET,
        longitude=DB_UNSET,
        business_hours_json=(
            restaurant.business_hours_json if restaurant.business_hours_json is not None else DB_UNSET
        ),
        tabelog_status=DB_UNSET,
        tabelog_status_checked_at=DB_UNSET,
    )


@client.tree.command(name="edit_restaurant", description="編輯餐廳資料")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    restaurant_id="要編輯的餐廳 ID", name="新的店名，留空代表不修改", category="新的分類，留空代表不修改",
    area="新的地區，留空代表不修改", tabelog_url="新的食べログ URL，留空代表不修改",
    google_maps_url="新的 Google Maps URL，留空代表不修改", comments="新的評論內容，留空代表不修改",
    keywords="新的關鍵字，用逗號分隔，留空代表不修改", visit_status="造訪狀態，留空代表不修改",
)
@app_commands.choices(visit_status=VISIT_STATUS_CHOICES)
async def edit_restaurant(
    interaction: discord.Interaction, restaurant_id: int, name: str | None = None,
    category: str | None = None, area: str | None = None, tabelog_url: str | None = None,
    google_maps_url: str | None = None, comments: str | None = None,
    keywords: str | None = None, visit_status: str | None = None,
) -> None:
    if await reject_non_admin_interaction(interaction):
        return
    if await reject_disallowed_interaction_channel(interaction):
        return
    try:
        tabelog_url = validate_url(tabelog_url)
        google_maps_url = validate_url(google_maps_url)
    except ValueError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return

    raw_visit = _unwrap_choice(visit_status)
    next_visit = normalize_visit_status(raw_visit) if raw_visit is not None else DB_UNSET
    updated = await asyncio.to_thread(
        update_restaurant_from_edit, restaurant_id=restaurant_id, name=name, category=category,
        area=area, tabelog_url=tabelog_url, google_maps_url=google_maps_url,
        comments=comments, keywords=keywords, visit_status=next_visit,
    )
    if not updated:
        await interaction.response.send_message(f"找不到 ID {restaurant_id} 的餐廳。", ephemeral=True)
        return
    await interaction.response.send_message("已更新餐廳資料。", embed=restaurant_embed(updated), ephemeral=False)


@client.tree.command(name="mark_visited", description="標記餐廳為已吃過（踩點）或想去（口袋名單）")
@app_commands.describe(restaurant_id="要更新狀態的餐廳 ID", status="造訪狀態（預設：已吃過）")
@app_commands.choices(status=MARK_VISITED_CHOICES)
async def mark_visited(interaction: discord.Interaction, restaurant_id: int, status: str = "visited") -> None:
    if hasattr(interaction, "channel") and await reject_disallowed_interaction_channel(interaction):
        return
    resolved_status = normalize_visit_status(_unwrap_choice(status))
    updated = await asyncio.to_thread(mark_restaurant_visit_status, restaurant_id, resolved_status)
    if not updated:
        await interaction.response.send_message(f"找不到 ID {restaurant_id} 的餐廳。", ephemeral=True)
        return
    status_label = VISIT_STATUS_LABELS.get(updated.visit_status, updated.visit_status)
    await interaction.response.send_message(
        f"已將 ID {updated.id}: **{updated.name}** 更新為「{status_label}」。",
        embed=restaurant_embed(updated),
        ephemeral=False,
    )


@client.tree.command(name="delete_restaurant", description="刪除指定餐廳")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(restaurant_id="要刪除的餐廳 ID", confirm="安全確認：請選 True 才會真的刪除")
async def delete_restaurant(interaction: discord.Interaction, restaurant_id: int, confirm: bool = False) -> None:
    if await reject_non_admin_interaction(interaction):
        return
    if await reject_disallowed_interaction_channel(interaction):
        return
    restaurant = db.get(restaurant_id)
    if not restaurant:
        await interaction.response.send_message(f"找不到 ID {restaurant_id} 的餐廳。", ephemeral=True)
        return
    if not confirm:
        await interaction.response.send_message(
            f"你準備刪除 ID {restaurant.id}: {restaurant.name}。"
            "如果確定要刪除，請把 confirm 設成 True 再執行一次。",
            ephemeral=True,
        )
        return
    db.delete_restaurant(restaurant_id)
    await interaction.response.send_message(f"已刪除 ID {restaurant.id}: {restaurant.name}。", ephemeral=False)


@client.tree.command(name="add_comment", description="將指定訊息區間追加為餐廳評論")
@app_commands.describe(
    restaurant="餐廳 ID 或關鍵字。若關鍵字找到多筆，請改用餐廳 ID",
    start_message="開始訊息的 ID 或訊息連結", end_message="結束訊息的 ID 或訊息連結",
)
async def add_comment(
    interaction: discord.Interaction, restaurant: str, start_message: str, end_message: str,
) -> None:
    if await reject_disallowed_interaction_channel(interaction):
        return
    await interaction.response.defer(thinking=True, ephemeral=True)

    target = resolve_restaurant(restaurant)
    if isinstance(target, str):
        await interaction.followup.send(target, ephemeral=True)
        return
    if not interaction.channel or not hasattr(interaction.channel, "fetch_message"):
        await interaction.followup.send("這個頻道不能讀取指定訊息。", ephemeral=True)
        return
    start_id = parse_message_id(start_message)
    end_id = parse_message_id(end_message)
    if not start_id or not end_id:
        await interaction.followup.send("請貼開始和結束訊息的 ID 或訊息連結。", ephemeral=True)
        return
    try:
        start = await interaction.channel.fetch_message(start_id)
        end = await interaction.channel.fetch_message(end_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        await interaction.followup.send(
            "讀不到其中一則訊息。請確認訊息在同一個頻道，且 bot 有讀取訊息歷史權限。",
            ephemeral=True,
        )
        return

    messages = await messages_between(interaction.channel, start, end)
    comment = format_comment_messages(messages)
    if not comment:
        await interaction.followup.send("這個區間沒有可保存的文字或附件。", ephemeral=True)
        return

    updated = db.append_comment(
        restaurant_id=target.id, comment=comment,
        created_by=interaction.user.display_name, source_message_id=start_id,
    )
    await interaction.followup.send(
        "已追加評論到這間餐廳。", embed=restaurant_embed(updated) if updated else None, ephemeral=False,
    )


@client.tree.command(name="export_map_csv", description="匯出餐廳 CSV 供地圖使用")
async def export_map_csv(interaction: discord.Interaction) -> None:
    if await reject_disallowed_interaction_channel(interaction):
        return
    restaurants = db.all()
    if not restaurants:
        await interaction.response.send_message("目前還沒有餐廳可以匯出。", ephemeral=True)
        return

    text_file = io.StringIO()
    writer = csv.writer(text_file)
    writer.writerow(["name", "category", "area", "image_url", "google_maps_url", "tabelog_url", "comments", "keywords"])
    for restaurant in restaurants:
        writer.writerow([
            restaurant.name, restaurant.category, restaurant.area or "",
            restaurant.image_url or "", restaurant.google_maps_url or "",
            restaurant.tabelog_url or "", restaurant.comments, ", ".join(restaurant.keywords),
        ])
    csv_bytes = text_file.getvalue().encode("utf-8-sig")
    file = discord.File(io.BytesIO(csv_bytes), filename="restaurants_for_google_maps.csv")
    await interaction.response.send_message(
        "已匯出 CSV。可以匯入 Google My Maps，或放到 Google Sheets 當共享清單。",
        file=file,
        ephemeral=True,
    )


@client.tree.command(name="sync_google_sheet", description="同步餐廳資料到 Google Sheet")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def sync_google_sheet(interaction: discord.Interaction) -> None:
    if await reject_non_admin_interaction(interaction):
        return
    if await reject_disallowed_interaction_channel(interaction):
        return
    await interaction.response.defer(thinking=True, ephemeral=True)
    await sync_google_sheet_to_discord(interaction)


@client.tree.command(name="backup_db", description="下載餐廳資料庫備份")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def backup_db(interaction: discord.Interaction) -> None:
    if await reject_non_admin_interaction(interaction):
        return
    if await reject_disallowed_interaction_channel(interaction):
        return
    await interaction.response.defer(thinking=True, ephemeral=True)
    if not DB_PATH.exists():
        await interaction.followup.send("找不到資料庫檔案，還沒有可備份的資料。", ephemeral=True)
        return

    backup_path = await asyncio.to_thread(create_database_backup)
    filename = f"restaurants_backup_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S')}.sqlite3"
    backup_file = discord.File(str(backup_path), filename=filename)
    try:
        await interaction.followup.send("這是目前餐廳資料庫備份檔。", file=backup_file, ephemeral=True)
    finally:
        backup_file.close()
        backup_path.unlink(missing_ok=True)


@client.tree.command(name="patrol_tabelog", description="低頻巡檢食べログ營業狀態並補齊座標與營業時間")
@app_commands.describe(limit="這次最多巡檢幾間，預設 5，範圍 1–15")
async def patrol_tabelog(interaction: discord.Interaction, limit: int = 5) -> None:
    if hasattr(interaction, "channel") and await reject_disallowed_interaction_channel(interaction):
        return
    await interaction.response.defer(thinking=True, ephemeral=True)
    summary = await asyncio.to_thread(patrol_tabelog_data, limit)
    await interaction.followup.send(trim_discord_message(format_patrol_tabelog_summary(summary)), ephemeral=True)


def patrol_tabelog_data(limit: int = 5) -> dict[str, object]:
    """Check Tabelog shop status and backfill missing coordinates and structured hours."""
    safe_limit = min(max(int(limit), 1), 15)
    shops = db.restaurants_for_tabelog_patrol(limit=safe_limit)
    summary: dict[str, object] = {
        "checked": len(shops), "changed": 0, "closed": [], "relocated": [], "paused": [], "coords_updated": [],
    }
    closed_list: list[dict[str, object]] = summary["closed"]  # type: ignore[assignment]
    relocated_list: list[dict[str, object]] = summary["relocated"]  # type: ignore[assignment]
    paused_list: list[dict[str, object]] = summary["paused"]  # type: ignore[assignment]
    coords_updated_list: list[dict[str, object]] = summary["coords_updated"]  # type: ignore[assignment]

    for shop in shops:
        result = check_tabelog_status(shop.tabelog_url)
        previous_status = getattr(shop, "tabelog_status", "open") or "open"
        next_status = previous_status if result.status == "unknown" else result.status
        status_changed = next_status != previous_status
        if status_changed:
            summary["changed"] = int(summary["changed"]) + 1  # type: ignore[arg-type]

        lat_arg: float | None | object = DB_UNSET
        lng_arg: float | None | object = DB_UNSET
        if shop.latitude is None or shop.longitude is None:
            coords = extract_coordinates_from_google_maps_url(shop.google_maps_url)
            if coords is None and shop.tabelog_url:
                coords = fetch_tabelog_coordinates(shop.tabelog_url)
            if coords is not None:
                lat_arg, lng_arg = coords
                coords_updated_list.append({
                    "id": shop.id, "name": shop.name, "latitude": coords[0], "longitude": coords[1],
                })

        hours_json_arg: str | None | object = DB_UNSET
        if not shop.business_hours_json and shop.business_hours_text:
            serialized = serialize_business_hours(shop.business_hours_text)
            if serialized:
                hours_json_arg = serialized

        checked_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        db.update_restaurant(
            restaurant_id=shop.id, name=shop.name, category=shop.category, area=shop.area,
            tabelog_url=shop.tabelog_url, google_maps_url=shop.google_maps_url, comments=None,
            keywords=shop.keywords, recommended_by=shop.recommended_by, image_url=shop.image_url,
            business_hours_text=shop.business_hours_text, business_hours_updated_at=shop.business_hours_updated_at,
            visit_status=DB_UNSET, latitude=lat_arg, longitude=lng_arg,
            business_hours_json=hours_json_arg, tabelog_status=next_status, tabelog_status_checked_at=checked_at,
        )

        item = {
            "id": shop.id, "name": shop.name, "area": shop.area, "tabelog_url": shop.tabelog_url,
            "previous_status": previous_status, "status": next_status,
            "changed": status_changed, "badge_text": result.badge_text,
        }
        if result.relocated_url:
            item["relocated_url"] = result.relocated_url
        if result.status == "closed":
            closed_list.append(item)
        elif result.status == "relocated":
            relocated_list.append(item)
        elif result.status == "paused":
            paused_list.append(item)

    return summary


@client.tree.command(name="enrich_prices", description="從食べログ補抓既有餐廳的價格")
@app_commands.describe(limit="這次最多補幾間，建議 5。最大 20")
async def enrich_prices(interaction: discord.Interaction, limit: int = 5) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    result = await asyncio.to_thread(enrich_prices_data, limit)
    await interaction.followup.send(result, ephemeral=True)


async def enrich_prices_from_message(message: discord.Message, keyword: str) -> None:
    limit = parse_first_int(keyword) or 5
    status_message = await message.reply("正在補抓食べログ價格...", mention_author=False)
    result = await asyncio.to_thread(enrich_prices_data, limit)
    await status_message.edit(content=result[:1900])


def enrich_prices_data(limit: int = 5) -> str:
    safe_limit = min(max(limit, 1), 20)
    restaurants = db.restaurants_missing_prices(limit=safe_limit)
    if not restaurants:
        return "目前沒有需要補價格的餐廳，或餐廳沒有食べログ網址。"

    updated = []
    not_found = []
    for restaurant in restaurants:
        price = fetch_tabelog_price_info(restaurant.tabelog_url)
        if not price.price_updated_at:
            not_found.append(restaurant.name)
            continue
        db.update_price_info(
            restaurant_id=restaurant.id,
            lunch_budget_text=price.lunch_budget_text, lunch_budget_min=price.lunch_budget_min,
            lunch_budget_max=price.lunch_budget_max, dinner_budget_text=price.dinner_budget_text,
            dinner_budget_min=price.dinner_budget_min, dinner_budget_max=price.dinner_budget_max,
            price_updated_at=price.price_updated_at,
        )
        updated.append(
            f"ID {restaurant.id}: {restaurant.name} "
            f"午餐 {price.lunch_budget_text or '-'} / 晚餐 {price.dinner_budget_text or '-'}"
        )

    lines = [f"這次檢查 {len(restaurants)} 間。", f"成功更新：{len(updated)}", f"找不到價格：{len(not_found)}"]
    if updated:
        lines.append("\n更新成功：")
        lines.extend(updated[:10])
    if not_found:
        lines.append("\n找不到價格：")
        lines.extend(not_found[:10])
    return "\n".join(lines)


async def sync_google_sheet_from_message(message: discord.Message) -> None:
    status_message = await message.reply("正在同步 Google Sheet...", mention_author=False)
    result = await asyncio.to_thread(sync_google_sheet_data)
    await status_message.edit(content=result)


async def send_map_url(message: discord.Message) -> None:
    if not PUBLIC_MAP_URL:
        await message.reply("還沒有設定地圖網頁網址。請先在 .env 加上 PUBLIC_MAP_URL。", mention_author=False)
        return
    await message.reply(f"餐廳地圖在這裡：\n{PUBLIC_MAP_URL}", mention_author=False)


@client.tree.command(name="map", description="顯示餐廳地圖網頁網址")
async def map_command(interaction: discord.Interaction) -> None:
    if not PUBLIC_MAP_URL:
        await interaction.response.send_message("還沒有設定地圖網頁網址。請先在 .env 加上 PUBLIC_MAP_URL。", ephemeral=True)
        return
    await interaction.response.send_message(f"餐廳地圖在這裡：\n{PUBLIC_MAP_URL}", ephemeral=False)


@client.tree.command(name="web", description="顯示餐廳公開網頁網址")
async def web(interaction: discord.Interaction) -> None:
    if not PUBLIC_WEB_URL:
        await interaction.response.send_message("還沒有設定公開網頁網址。請先在 .env 加上 PUBLIC_WEB_URL。", ephemeral=True)
        return
    await interaction.response.send_message(f"餐廳公開網頁在這裡：\n{PUBLIC_WEB_URL}", ephemeral=False)


async def send_public_web_url(message: discord.Message) -> None:
    if not PUBLIC_WEB_URL:
        await message.reply("還沒有設定公開網頁網址。請先在 .env 加上 PUBLIC_WEB_URL。", mention_author=False)
        return
    await message.reply(f"餐廳公開網頁在這裡：\n{PUBLIC_WEB_URL}", mention_author=False)


async def sync_google_sheet_to_discord(interaction: discord.Interaction) -> None:
    result = await asyncio.to_thread(sync_google_sheet_data)
    await interaction.followup.send(result, ephemeral=False)


def sync_google_sheet_data() -> str:
    if not GOOGLE_SHEETS_ID:
        return "尚未設定 GOOGLE_SHEETS_ID。請先在 .env 填入 Google Sheet ID。"
    if not GOOGLE_SERVICE_ACCOUNT_FILE or not GOOGLE_SERVICE_ACCOUNT_FILE.exists():
        return "找不到 Google service account JSON。請確認 .env 的 GOOGLE_SERVICE_ACCOUNT_FILE。"

    restaurants = db.all()
    if not restaurants:
        return "目前沒有餐廳可以同步。"

    try:
        result = sync_restaurants_to_sheet(
            restaurants=restaurants, spreadsheet_id=GOOGLE_SHEETS_ID,
            credentials_path=GOOGLE_SERVICE_ACCOUNT_FILE, worksheet_name=GOOGLE_SHEETS_WORKSHEET,
        )
    except HttpError as exc:
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
        print(f"sync_google_sheet failed: {exc}")
        if status == 404:
            return (
                "同步 Google Sheet 失敗：找不到這張 Sheet，或 service account 沒有存取權。"
                "請確認 Sheet ID 正確，並把 service account 加到 Sheet 共用名單且設為編輯者。"
            )
        if status == 403:
            return (
                "同步 Google Sheet 失敗：權限不足或 API 未啟用。"
                "請確認 Google Sheets API 已啟用，且 service account 是 Sheet 編輯者。"
            )
        return f"同步 Google Sheet 失敗：Google API 回傳 HTTP {status or '錯誤'}。"
    except Exception as exc:
        print(f"sync_google_sheet failed: {exc}")
        return "同步 Google Sheet 失敗。請確認 Sheet ID、service account 權限與 JSON 檔。"

    return (
        f"已同步 {result.count} 筆餐廳到 Google Sheet。\n"
        f"Sheet 分頁：{result.worksheet_name}\n"
        f"讀回確認：{result.verified_count} 筆 / 最大 ID：{result.max_id or '-'}\n"
        f"{result.worksheet_url}\n"
        "My Maps 讀取這張表後會看到最新資料。"
    )


def create_database_backup() -> Path:
    fd, temp_name = tempfile.mkstemp(prefix="restaurants_backup_", suffix=".sqlite3")
    os.close(fd)
    backup_path = Path(temp_name)
    source = sqlite3.connect(DB_PATH, timeout=15.0)
    source.execute("PRAGMA busy_timeout = 15000")
    destination = sqlite3.connect(backup_path)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return backup_path


def resolve_restaurant(value: str) -> Restaurant | str:
    text = value.strip()
    if text.isdigit():
        restaurant = db.get(int(text))
        return restaurant or f"找不到 ID {text} 的餐廳。"
    matches = db.search(text)
    if not matches:
        return f"找不到「{text}」相關餐廳。"
    if len(matches) == 1:
        return matches[0]
    choices = "\n".join(format_restaurant_list_line(r) for r in matches[:10])
    return f"「{text}」找到多筆，請用餐廳 ID 再試一次：\n{choices}"


def parse_message_id(value: str) -> int | None:
    matches = MESSAGE_ID_RE.findall(value)
    return int(matches[-1]) if matches else None


def parse_keywords(value: str | None) -> list[str]:
    if not value:
        return []
    text = value.replace("、", ",").replace("\n", ",")
    return [part.strip() for part in text.split(",") if part.strip()]


def is_enrich_prices_message(keyword: str) -> bool:
    normalized = re.sub(r"[：:，,。.!！?？]+", " ", keyword.strip().lower().replace("　", " ")).strip()
    return normalized.startswith(("補價格", "補抓價格", "更新價格", "enrich_prices", "enrich prices"))


def is_map_request(keyword: str) -> bool:
    normalized = re.sub(r"[：:，,。.!！?？]+", " ", keyword.strip().lower().replace("　", " ")).strip()
    return normalized in {"地圖", "地图", "地図", "map", "maps", "google map", "google maps"}


def is_web_request(keyword: str) -> bool:
    normalized = re.sub(r"[：:，,。.!！?？]+", " ", keyword.strip().lower().replace("　", " ")).strip()
    return normalized in {"網頁", "网页", "web", "網站", "网站", "site"}


async def messages_between(
    channel: discord.abc.Messageable, first: discord.Message, second: discord.Message,
) -> list[discord.Message]:
    older, newer = sorted([first, second], key=lambda msg: msg.created_at)
    messages = [older]
    async for msg in channel.history(limit=50, after=older.created_at, before=newer.created_at, oldest_first=True):
        messages.append(msg)
    if newer.id != older.id:
        messages.append(newer)
    return [msg for msg in messages if not msg.author.bot]


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
