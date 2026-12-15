"""Conservative, deterministic eligibility checks for skipping AI intent inference."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import re
import unicodedata

from db import normalize_search_text


@dataclass(frozen=True)
class FastPathDecision:
    skip_ai_intent: bool
    reason: str
    residual_text: str
    enriched_intent: dict[str, object]


_SCENES = {
    "午餐": ("午餐", "中午", "ランチ", "昼食"),
    "晚餐": ("晚餐", "晚上", "傍晚", "ディナー", "夜ご飯", "夕食"),
    "宵夜": ("宵夜", "深夜", "夜食"),
    "早餐": ("早餐", "早上", "モーニング", "朝食"),
    "下午茶": ("下午茶", "アフタヌーンティー", "カフェタイム"),
    "約會": ("約會", "デート"),
    "聚餐": ("聚餐", "飲み会", "宴会"),
    "一人": ("一個人", "一人", "ひとり"),
}
_TERM_KEYS = ("area_terms", "food_terms", "scene_terms", "exclude_terms")
_FILTER_PHRASES = (
    "便宜", "平價", "高cp", "cp值", "安い", "格安",
    "現在營業中", "營業中", "週日有開", "星期日有開", "禮拜天有開",
    "還沒去過", "口袋名單", "想去", "已吃過", "吃過", "去過", "踩點",
    "営業中", "日曜営業", "行きたい", "訪問済み",
)
_SCAFFOLDING = (
    "附近", "周邊", "走路能到", "走路", "步行", "徒歩", "能到", "可以到",
    "距離", "離", "最近", "以內", "以内", "內",
    "不要", "不吃", "排除", "避開", "以外", "なし", "抜き",
    "おすすめ", "教えて", "美味しい", "おいしい", "食べたい", "飲みたい",
    "ありますか", "ある", "ですか", "レストラン", "お店", "近く", "近い",
    "幫我", "請問", "推薦", "推荐", "找", "想吃", "想喝", "想要", "要吃",
    "有什麼", "有哪些", "有沒有", "哪裡有", "哪有", "好吃的", "好喝的",
    "好吃", "好喝", "餐廳", "店家", "美食", "料理", "店", "適合", "能吃",
    "吃的", "喝的", "可以", "比較", "好", "嗎", "呢", "吧", "啊", "的",
    "在", "去", "有", "了",
)
_BUDGET = re.compile(
    r"(?:預算\s*|budget\s*)\d+(?:[.,]\d+)?\s*(?:円|元)?\s*(?:以內|以内|以下|內)?"
    r"|\d+(?:[.,]\d+)?\s*(?:円|元)\s*(?:以內|以内|以下|內)?"
    r"|\d+(?:[.,]\d+)?\s*(?:以內|以内|以下|內)"
)
_QUANTITY = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:分鐘|公尺|公里|km\b|m\b|分|間|家|軒)"
    r"|(?<!\w)\d+(?!\w)"
)
_PARTICLES = re.compile(r"(?<!\S)(?:から|まで|より|で|の|は|が|を|に|と|へ|も)+(?!\S)")


def extract_local_scene_terms(text: str) -> list[str]:
    """Return canonical scenes in vocabulary order, once per matching scene."""
    normalized = normalize_search_text(text)
    return [
        scene for scene, aliases in _SCENES.items()
        if any(normalize_search_text(alias) in normalized for alias in aliases)
    ]


def _terms(intent: Mapping[str, object], key: str) -> list[str]:
    value = intent.get(key)
    if not isinstance(value, (list, tuple)):
        return []
    return [term.strip() for term in value if isinstance(term, str) and term.strip()]


def _strip_tokens(text: str, tokens: list[str]) -> str:
    normalized = {normalize_search_text(token) for token in tokens if token.strip()}
    if not normalized:
        return text
    alternatives = []
    for token in sorted(normalized, key=lambda value: (-len(value), value)):
        escaped = re.escape(token)
        if token.isascii() and token.replace(" ", "").isalnum():
            escaped = rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"
        alternatives.append(escaped)
    return re.sub("|".join(alternatives), " ", text)


def _residual(text: str, tokens: list[str]) -> str:
    text = _BUDGET.sub(" ", text)
    text = _QUANTITY.sub(" ", text)
    text = _strip_tokens(text, tokens)
    text = "".join(
        " " if unicodedata.category(char).startswith(("P", "Z")) else char
        for char in text
    )
    text = _PARTICLES.sub(" ", text)
    return " ".join(text.split())


def evaluate_intent_fastpath(
    request: str,
    local_intent: Mapping[str, object],
    *,
    memory_context: str = "",
    previous_exchange: Mapping[str, object] | None = None,
    proximity_landmark: str | None = None,
) -> FastPathDecision:
    """Skip inference only for fully covered, independent requests.

    Raw expanded_terms can contain whole unparsed sentences. Consume an expansion
    only when the structured constraints and recognized grammar also cover it.
    The returned intent owns its nested mutable values independently of the input.
    """
    enriched = deepcopy(dict(local_intent))
    scenes = _terms(enriched, "scene_terms")
    seen = {normalize_search_text(scene) for scene in scenes}
    for scene in extract_local_scene_terms(request):
        if normalize_search_text(scene) not in seen:
            scenes.append(scene)
            seen.add(normalize_search_text(scene))
    enriched["scene_terms"] = scenes
    normalized = normalize_search_text(request)

    if previous_exchange is not None:
        return FastPathDecision(False, "has_previous_exchange", normalized, enriched)

    non_scene_constraints = bool(
        any(_terms(enriched, key) for key in _TERM_KEYS if key != "scene_terms")
        or enriched.get("budget") is not None
        or enriched.get("visit_status")
        or enriched.get("open_now")
        or enriched.get("open_sunday")
        or (proximity_landmark and proximity_landmark.strip())
    )
    if not request.strip() or not (non_scene_constraints or scenes):
        return FastPathDecision(False, "no_local_constraints", normalized, enriched)
    if scenes and not non_scene_constraints and memory_context:
        return FastPathDecision(False, "scene_only_with_memory", normalized, enriched)

    tokens = [term for key in _TERM_KEYS for term in _terms(enriched, key)]
    tokens.extend(alias for aliases in _SCENES.values() for alias in aliases)
    tokens.extend(_FILTER_PHRASES)
    tokens.extend(_SCAFFOLDING)
    for landmark in [*_terms(enriched, "area_terms"), proximity_landmark or ""]:
        if landmark.strip():
            base = re.sub(r"(?:車站|站|駅)$", "", landmark.strip())
            if base:
                tokens.extend(base + suffix for suffix in ("", "車站", "站", "駅"))
    expansions = [
        term for term in _terms(enriched, "expanded_terms")
        if not _residual(normalize_search_text(term), tokens)
    ]
    residual = _residual(normalized, [*tokens, *expansions])
    if residual:
        return FastPathDecision(False, "unparsed_residual_tokens", residual, enriched)
    return FastPathDecision(True, "fully_parsed_locally", "", enriched)
