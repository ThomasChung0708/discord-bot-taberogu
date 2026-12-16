from __future__ import annotations

"""Short-lived recommendation context and chat-memory summarization helpers."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import json
import re
import time

from db import ChatMemoryMessage, normalize_search_text
from openai_util import create_chat_completion

# Short, private conversation state, separate from persistent channel chat memory.
FOLLOWUP_TTL_SECONDS = 600
FOLLOWUP_CONTEXT_CAP = 200

PREVIOUS_EXCHANGE_INSTRUCTION = (
    "previous_exchange 是同一使用者在此頻道上一輪的請求、bot 回覆/追問與解析條件，"
    "與長期 chat_memory 分開；chat_memory 不能替代 previous_exchange。"
    "如果新訊息是新話題或與上一輪無關，必須忽略 previous_exchange，只使用新訊息。"
    "新訊息明確指定的條件永遠優先，不得強加舊地區或其他舊條件。"
)


@dataclass
class RecommendationContext:
    request: str
    intent: dict[str, object]
    bot_message_id: int | None
    created_at: float
    last_bot_reply: str = ""
    awaiting_followup: bool = False


def _intent_terms(intent: dict[str, object], key: str) -> list[str]:
    value = intent.get(key)
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def remember_recommendation_context(
    store: OrderedDict[tuple[int, int], RecommendationContext],
    user_id: int,
    channel_id: int,
    request: str,
    intent: dict[str, object],
    bot_message_id: int | None = None,
    *,
    last_bot_reply: str = "",
    now: float | None = None,
    ttl_seconds: float = FOLLOWUP_TTL_SECONDS,
    context_cap: int = FOLLOWUP_CONTEXT_CAP,
) -> None:
    current = time.monotonic() if now is None else now
    for key, context in list(store.items()):
        if current - context.created_at >= ttl_seconds:
            del store[key]
    key = (user_id, channel_id)
    store.pop(key, None)
    # Query-string punctuation in Maps links is not a follow-up question.
    reply_text = re.sub(r"https?://\S+", "", last_bot_reply)
    store[key] = RecommendationContext(
        request[:2000],
        deepcopy(intent),
        bot_message_id,
        current,
        last_bot_reply[:2000],
        bool(re.search(r"[?？]", reply_text)),
    )
    while len(store) > context_cap:
        store.popitem(last=False)


def load_recommendation_context(
    store: OrderedDict[tuple[int, int], RecommendationContext],
    user_id: int,
    channel_id: int,
    *,
    now: float | None = None,
    ttl_seconds: float = FOLLOWUP_TTL_SECONDS,
) -> RecommendationContext | None:
    current = time.monotonic() if now is None else now
    key = (user_id, channel_id)
    context = store.get(key)
    if context and current - context.created_at >= ttl_seconds:
        del store[key]
        return None
    return deepcopy(context)


def clear_recommendation_context(
    store: OrderedDict[tuple[int, int], RecommendationContext],
    user_id: int,
    channel_id: int,
) -> None:
    """Reset only this user's short-lived recommendation exchange in this channel."""
    store.pop((user_id, channel_id), None)


def previous_recommendation_exchange(context: RecommendationContext | None) -> dict[str, object] | None:
    if context is None:
        return None
    return {
        "user_request": context.request,
        "bot_reply": context.last_bot_reply,
        "parsed_constraints": deepcopy(context.intent),
    }


def is_short_followup_answer(
    text: str,
    *,
    parse_intent_fn: Callable[[str], dict[str, object]],
    strip_phrases_fn: Callable[[str], str] | None = None,
) -> bool:
    """Conservatively accept a constraint fragment, never a complete new question."""
    if len(text) > 60 or re.search(
        r"[?？\n]|推薦|推荐|請問|有沒有|有什麼|哪|何|おすすめ|ありますか|ですか|"
        r"\b(?:recommend|where|what|which|could|can|how)\b",
        text,
        re.I,
    ):
        return False
    local = parse_intent_fn(text)
    groups = [_intent_terms(local, key) for key in ("area_terms", "food_terms", "scene_terms", "exclude_terms")]
    filter_count = (
        sum(bool(group) for group in groups)
        + (local.get("budget") is not None)
        + bool(local.get("visit_status"))
        + bool(local.get("open_now"))
        + bool(local.get("open_sunday"))
    )
    # An area plus a cuisine/budget/scene is already a self-contained request.
    if filter_count != 1:
        return False
    cleaned = strip_phrases_fn(text) if strip_phrases_fn is not None else text
    remainder = normalize_search_text(cleaned)
    terms = [term for group in groups for term in group]
    if local.get("budget") is not None:
        terms.append(str(local["budget"]))
    for term in sorted(terms, key=len, reverse=True):
        remainder = remainder.replace(normalize_search_text(term), " ")
    remainder = re.sub(
        r"我|想吃|想喝|想要|要吃|吃點|不要|不吃|排除|避開|預算|预算|元|円|日圓|以內|以下|"
        r"就好|好了|吧|呢|的|了|食べたい|飲みたい|が|を|で|に|まで|なし|以外|抜き|"
        r"\b(?:i|want|craving|please|budget|under|yen|without)\b|[\s，,。!！]",
        "",
        remainder,
        flags=re.I,
    )
    return not remainder


def has_recommendation_constraints(
    text: str,
    *,
    parse_intent_fn: Callable[[str], dict[str, object]],
) -> bool:
    local = parse_intent_fn(text)
    return (
        any(_intent_terms(local, key) for key in ("area_terms", "food_terms", "scene_terms", "exclude_terms"))
        or local.get("budget") is not None
        or bool(local.get("visit_status"))
        or bool(local.get("open_now"))
        or bool(local.get("open_sunday"))
    )


def message_followup_context(
    message: object,
    *,
    bot_user: object,
    load_context_fn: Callable[[int, int], RecommendationContext | None],
    has_constraints_fn: Callable[[str], bool],
    is_short_followup_fn: Callable[[str], bool],
) -> RecommendationContext | None:
    """Merge only an explicit reply, or a short mention answering the last question."""
    context = load_context_fn(message.author.id, message.channel.id)
    if not context or not bot_user:
        return None
    text = re.sub(rf"<@!?{bot_user.id}>", "", message.content).strip()
    reference = getattr(message, "reference", None)
    if reference is not None:
        # An explicit reply to another message starts a fresh query, even with a mention.
        return (
            context
            if (
                context.bot_message_id is not None
                and reference.message_id == context.bot_message_id
                and has_constraints_fn(text)
            )
            else None
        )
    budget_update = bool(re.match(r"^(?:預算|预算|予算|budget)\s*[¥￥]?\s*\d", text, re.I))
    return (
        context
        if (bot_user in message.mentions and (context.awaiting_followup or budget_update) and is_short_followup_fn(text))
        else None
    )


def is_recommendation_reset(text: str) -> bool:
    """Recognize a reset request, rather than an incidental quoted phrase."""
    return bool(
        re.match(
            r"^(?:(?:請|请|麻煩|麻烦|幫我|帮我|please)\s*)*"
            r"(?:換個話題|换个话题|換話題|换话题|新話題|新话题|重新開始|重新开始|"
            r"重置對話|重置对话|重設對話|重置推薦條件|重置推荐条件|"
            r"清除對話|清除对话|清除上下文|清除記憶|清除记忆|"
            r"忘記前面|忘记前面|忘記之前|忘记之前|"
            r"新しい話題|話題を変えて|話題を変える|最初から|やり直し|リセット|"
            r"new\s+topic\b|start\s+over\b)"
            r"(?:$|[\s，,。.!！?？:：]|吧|啦|ね|して|してください)",
            text.strip(),
            re.I,
        )
        or re.fullmatch(r"重來[。!！]?|重来[。!！]?", text.strip())
    )


def recommendation_reset_confirmation(text: str) -> str:
    if re.search(r"[ぁ-ゖァ-ヺ]|最初から", text):
        return "このチャンネルでの前の条件をリセットしたよ。新しい話題をどうぞ！"
    if re.search(r"\b(?:new\s+topic|start\s+over)\b", text, re.I):
        return "Cleared your previous context in this channel. Let's start fresh!"
    return "已清除你在這個頻道的推薦上下文，可以開始新話題了！"


def summarize_chat_memory(
    existing_summary: str,
    messages: list[ChatMemoryMessage],
    *,
    openai_client: object,
    model: str,
    create_completion_fn: Callable[..., object] = create_chat_completion,
) -> str:
    """Use AI to merge older chat messages into a compact food-preference summary."""
    transcript = "\n".join(
        f"{message.author_name}: {message.content}"
        for message in messages
        if message.content.strip()
    )
    response = create_completion_fn(
        openai_client,
        model=model,
        messages=[
            {
                "role": "system",
                "content": (
                    "你在整理 Discord 美食聊天記憶。請只保留和餐廳推薦有關的偏好："
                    "地區、料理類型、預算、口味、喜歡/不喜歡、用餐場景、常提到的店。"
                    "只記錄明確說過的事實，不推測偏好，不把單次需求當成長期喜好。"
                    "保留否定條件與預算適用情境，刪除已被更正的資訊。"
                    "不要保存無關閒聊、敏感個資、密碼、金鑰或完整對話。請用繁體中文，200 字以內。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "existing_summary": existing_summary,
                        "new_messages": transcript,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        temperature=0.1,
        max_completion_tokens=1024,
        timeout=20,
    )
    return (response.choices[0].message.content or "").strip()[:200]


async def compact_chat_memory(
    guild_id: int,
    channel_id: int,
    *,
    db_provider: object,
    raw_limit: int,
    summary_batch: int,
    summarize_fn: Callable[[str, list[ChatMemoryMessage]], str],
) -> None:
    """Summarize old raw chat memory so the DB keeps recent detail and compact history."""
    old_messages = db_provider.old_chat_memory_messages(
        guild_id=guild_id,
        channel_id=channel_id,
        keep_latest=raw_limit,
        limit=summary_batch,
    )
    if not old_messages:
        return
    existing_summary = db_provider.chat_memory_summary(guild_id=guild_id, channel_id=channel_id)
    try:
        summary = await asyncio.to_thread(summarize_fn, existing_summary, old_messages)
    except Exception as exc:
        print(f"chat memory summarization failed: {exc}")
        return
    if not summary:
        return
    db_provider.upsert_chat_memory_summary(guild_id=guild_id, channel_id=channel_id, summary=summary)
    db_provider.delete_chat_memory_messages(message.message_id for message in old_messages)


async def remember_chat_message(
    message: object,
    *,
    db_provider: object,
    enabled: bool,
    max_message_chars: int,
    raw_limit: int,
    summary_batch: int,
    compact_coro_fn: Callable[[int, int], object],
) -> None:
    """Store non-bot channel messages as lightweight recommendation memory."""
    if not enabled or not message.guild:
        return
    content = message.clean_content.strip() if hasattr(message, "clean_content") else message.content.strip()
    if not content:
        return
    content = re.sub(r"\s+", " ", content)
    if len(content) > max_message_chars:
        content = content[:max_message_chars].rstrip() + "..."

    inserted = db_provider.record_chat_memory(
        guild_id=message.guild.id,
        channel_id=message.channel.id,
        author_id=message.author.id,
        author_name=message.author.display_name,
        message_id=message.id,
        content=content,
        created_at=message.created_at.isoformat(),
    )
    if not inserted:
        return

    count = db_provider.chat_memory_count(guild_id=message.guild.id, channel_id=message.channel.id)
    if count > raw_limit + summary_batch:
        asyncio.create_task(compact_coro_fn(message.guild.id, message.channel.id))
