from __future__ import annotations

"""Zero-OpenAI partner restaurant ingestion service.

Handles Bearer API key parsing/auth, sliding-window rate limiting, boundary
payload validation, deterministic comment composition, Google Places enrichment,
local image caching, idempotent DB convergence, and optional zero-mention
Discord channel notifications.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import json
import math
import re
import threading
import time
from typing import Any, Literal
from urllib import error as urllib_error
from urllib import request as urllib_request

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from db import (
    Restaurant,
    RestaurantDB,
    normalize_category,
    normalize_search_text,
    normalize_station_area,
)
import extractor
from hours_parser import serialize_business_hours
from url_utils import (
    build_google_maps_place_url,
    canonicalize_instagram_url,
    canonicalize_tabelog_url,
    extract_canonical_instagram_urls,
    extract_google_place_id,
    is_google_maps_url,
    is_valid_google_place_id,
    sanitize_url,
    validate_url,
)


DEFAULT_PUBLIC_BASE_URL = "https://discord-bottaberogudb.org"
DEFAULT_INGEST_RATE_LIMIT_PER_MINUTE = 30
INGEST_RATE_WINDOW_SECONDS = 60.0
DISCORD_API_BASE_URL = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://discord.com, 1.0)"
RAW_MENTION_RE = re.compile(r"<@[^>]+>")
MASS_MENTION_RE = re.compile(r"@+(everyone|here)", re.IGNORECASE)
VISITED_DATE_RE = re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$")
PRICE_JPY_CLEAN_RE = re.compile(r"[¥￥,\s円]|jpy", re.I)


def parse_ingest_api_keys(raw: str | None) -> list[tuple[str, str]]:
    """Parse INGEST_API_KEYS entries of the form 'PartnerName:secret_token'."""

    if not raw or not isinstance(raw, str):
        return []
    parsed: list[tuple[str, str]] = []
    for chunk in raw.split(","):
        entry = chunk.strip()
        if not entry:
            continue
        if ":" in entry:
            partner_raw, token_raw = entry.split(":", 1)
            partner = partner_raw.strip() or "API"
            token = token_raw.strip()
        else:
            partner = "API"
            token = entry
        if token:
            parsed.append((partner, token))
    return parsed


def authenticate_bearer_token(
    authorization_header: str | None,
    configured_keys: Sequence[tuple[str, str]],
) -> str | None:
    """Validate Authorization: Bearer <token> in constant time across all keys."""

    if not authorization_header or not isinstance(authorization_header, str):
        return None
    parts = authorization_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token:
        return None
    token_bytes = token.encode("utf-8")
    matched_partner: str | None = None
    for partner, expected_token in configured_keys:
        if hmac.compare_digest(token_bytes, expected_token.encode("utf-8")):
            if matched_partner is None:
                matched_partner = partner
    return matched_partner


def parse_rate_limit_per_minute(
    raw: str | int | None,
    default: int = DEFAULT_INGEST_RATE_LIMIT_PER_MINUTE,
) -> int:
    """Parse positive integer rate limit per minute with safe default fallback."""

    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, int):
        return raw if raw > 0 else default
    text = str(raw).strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        return default
    return value if value > 0 else default


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by partner and IP."""

    def __init__(self, window_seconds: float = INGEST_RATE_WINDOW_SECONDS) -> None:
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def check_and_record(
        self,
        keys: Sequence[str],
        *,
        limit: int,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds); records hits only when allowed."""

        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window_seconds
        unique_keys = [key for key in dict.fromkeys(keys) if key]
        with self._lock:
            for existing_key in list(self._hits):
                kept = [stamp for stamp in self._hits[existing_key] if stamp > cutoff]
                if kept:
                    self._hits[existing_key] = kept
                else:
                    del self._hits[existing_key]

            retry_after = 0
            for key in unique_keys:
                bucket = self._hits.get(key, [])
                if len(bucket) >= limit:
                    oldest = bucket[0]
                    wait_seconds = max(1, math.ceil((oldest + self.window_seconds) - ts))
                    retry_after = max(retry_after, wait_seconds)
            if retry_after > 0:
                return False, retry_after

            for key in unique_keys:
                self._hits.setdefault(key, []).append(ts)
            return True, 0


def _clean_optional_str(value: object, *, max_length: int | None = None, field_name: str = "") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name or '欄位'} 必須為字串")
    cleaned = value.strip()
    if not cleaned:
        return None
    if max_length is not None and len(cleaned) > max_length:
        raise ValueError(f"{field_name or '欄位'} 長度不可超過 {max_length} 字元")
    return cleaned


def _parse_visited_at(value: object) -> str | None:
    cleaned = _clean_optional_str(value, max_length=32, field_name="visited_at")
    if cleaned is None:
        return None
    match = VISITED_DATE_RE.fullmatch(cleaned)
    if not match:
        raise ValueError("visited_at 格式無效，請使用 YYYY-MM-DD 或 YYYY.MM.DD")
    year, month, day = (int(part) for part in match.groups())
    try:
        parsed = datetime(year, month, day)
    except ValueError as exc:
        raise ValueError("visited_at 不是有效的日期") from exc
    return parsed.strftime("%Y-%m-%d")


def _parse_price_jpy(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("price_jpy 不可為布林值")
    if isinstance(value, int):
        if value < 0 or value > 1_000_000:
            raise ValueError("price_jpy 必須介於 0 到 1,000,000 之間")
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        digits = PRICE_JPY_CLEAN_RE.sub("", cleaned)
        if not digits.isdigit():
            raise ValueError("price_jpy 必須為有效的日圓金額（例如 1630 或 ¥1630）")
        parsed = int(digits)
        if parsed < 0 or parsed > 1_000_000:
            raise ValueError("price_jpy 必須介於 0 到 1,000,000 之間")
        return parsed
    raise ValueError("price_jpy 必須為整數或金額字串")


def _parse_discord_channel_id(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("discord_channel_id 必須為正整數頻道 ID")
    if isinstance(value, int):
        if value <= 0:
            raise ValueError("discord_channel_id 必須為正整數頻道 ID")
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if not cleaned.isdigit() or int(cleaned) <= 0:
            raise ValueError("discord_channel_id 必須為正整數頻道 ID")
        return cleaned
    raise ValueError("discord_channel_id 必須為正整數頻道 ID")


class PartnerIngestPayload(BaseModel):
    """Validated HTTP boundary payload for POST /api/v1/ingest/restaurants."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "name": "平太周 味庵",
                    "area": "五反田駅徒歩4分",
                    "category": "拉麵",
                    "visited_at": "2026-10-01",
                    "dish": "こってり 特別套餐",
                    "price_jpy": 1630,
                    "comment": "背脂爆量但意外順口，蒜味超香。",
                    "instagram_url": "https://www.instagram.com/p/DhAcncwjz4M/",
                    "google_place_id": "ChIJU_vi2Wv1GGARCLKhgOQhHkM",
                    "image_url": "https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg",
                    "tags": ["背脂", "濃厚"],
                    "notify_discord": False,
                }
            ]
        }
    )

    name: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="餐廳名稱（必填，去除前後空白後不可為空，最長 200 字元）。",
        examples=["平太周 味庵"],
    )
    area: str | None = Field(
        default=None,
        max_length=200,
        description="地區或車站描述；支援車站與步行時間正規化（如「五反田駅徒歩4分」→「五反田」）。",
        examples=["五反田駅徒歩4分"],
    )
    nearest_station: str | None = Field(
        default=None,
        max_length=200,
        description="最近車站（當 area 省略時作為備援地區並套用相同正規化）。",
        examples=["池尻大橋駅徒歩5分"],
    )
    station: str | None = Field(
        default=None,
        max_length=200,
        description="車站別名（當 area 與 nearest_station 皆省略時使用）。",
        examples=["五反田"],
    )
    category: str | None = Field(
        default=None,
        max_length=200,
        description="料理分類（省略時預設為「未分類」，會正規化為站內標準分類，例如「拉麵」→「ラーメン」）。",
        examples=["拉麵"],
    )
    visit_status: Literal["wishlist", "visited"] | None = Field(
        default=None,
        description="探店狀態：wishlist（想去）或 visited（已吃過）。省略時若有 visited_at 則為 visited，否則為 wishlist。",
        examples=["visited"],
    )
    visited_at: str | None = Field(
        default=None,
        description="造訪日期，支援 YYYY-MM-DD、YYYY.MM.DD、YYYY/MM/DD，正規化為 YYYY-MM-DD。",
        examples=["2026-10-01"],
    )
    dish: str | None = Field(
        default=None,
        max_length=200,
        description="點餐品項；若 comment 未包含相同文字，會自動整理進結構化評論。",
        examples=["こってり 特別套餐"],
    )
    price_jpy: int | str | None = Field(
        default=None,
        description="消費日圓金額（0 到 1,000,000），可傳整數或金額字串（如 1630 或 \"¥1630\"）。",
        examples=[1630, "¥1630"],
    )
    comment: str | None = Field(
        default=None,
        max_length=4000,
        description="實吃心得或備註（最長 4000 字元）。",
        examples=["背脂爆量但意外順口，蒜味超香。"],
    )
    instagram_url: str | None = Field(
        default=None,
        max_length=1000,
        description="HTTPS Instagram 貼文、Reels 或 TV 網址，正規化後作為多鍵去重依據之一。",
        examples=["https://www.instagram.com/p/DhAcncwjz4M/"],
    )
    tabelog_url: str | None = Field(
        default=None,
        max_length=1000,
        description="HTTPS 食べログ餐廳頁網址（最高優先級去重鍵，自動移除 query 與行動版網域）。",
        examples=["https://tabelog.com/tokyo/A1316/A131603/13000001/"],
    )
    google_place_id: str | None = Field(
        default=None,
        max_length=200,
        description="Google Place ID（如 ChIJ...），用於精準去重與 Google Places 資訊補齊。",
        examples=["ChIJU_vi2Wv1GGARCLKhgOQhHkM"],
    )
    google_maps_url: str | None = Field(
        default=None,
        max_length=2000,
        description="HTTPS Google Maps 連結；若內含座標或 place_id 會自動解析。",
        examples=[
            "https://www.google.com/maps/search/?api=1&query=%E5%B9%B3%E5%A4%AA%E5%91%A8&query_place_id=ChIJU_vi2Wv1GGARCLKhgOQhHkM"
        ],
    )
    latitude: float | None = Field(
        default=None,
        ge=-90.0,
        le=90.0,
        description="WGS84 緯度（-90 到 90），必須與 longitude 同時提供；明填值優先於 Places 補齊。",
        examples=[35.626412],
    )
    longitude: float | None = Field(
        default=None,
        ge=-180.0,
        le=180.0,
        description="WGS84 經度（-180 到 180），必須與 latitude 同時提供；明填值優先於 Places 補齊。",
        examples=[139.723411],
    )
    lunch_budget_text: str | None = Field(
        default=None,
        max_length=120,
        description="午餐預算文字（自動解析最小與最大金額區間）。",
        examples=["￥1,000～￥1,999"],
    )
    dinner_budget_text: str | None = Field(
        default=None,
        max_length=120,
        description="晚餐預算文字（自動解析最小與最大金額區間）。",
        examples=["￥1,000～￥1,999"],
    )
    business_hours_text: str | None = Field(
        default=None,
        max_length=800,
        description="營業時間文字，會解析為結構化時段供「現在營業中／週日有開」篩選。",
        examples=["11:00 - 21:00"],
    )
    image_url: str | None = Field(
        default=None,
        max_length=2000,
        description="HTTPS 圖片網址；系統僅從受信任白名單網域下載快取（5 MB 上限），失敗時記於 warnings 而不中斷寫入。",
        examples=["https://storage.googleapis.com/ramening-media-prod/heitaishu.jpg"],
    )
    tags: list[str] = Field(
        default_factory=list,
        description="標籤陣列（更新時會與既有標籤合併去重）。",
        examples=[["背脂", "濃厚"]],
    )
    keywords: list[str] = Field(
        default_factory=list,
        description="額外搜尋關鍵字（與 tags 合併儲存）。",
        examples=[["五反田拉麵", "豚骨"]],
    )
    recommended_by: str | None = Field(
        default=None,
        max_length=200,
        description="推薦者顯示名稱；省略時自動填入 Bearer Token 對應的合作夥伴名稱。",
        examples=["奶辰吃拉麵"],
    )
    notify_discord: bool = Field(
        default=False,
        description="是否在新增或更新時發送無提及 Discord Embed 通知；預設 false（靜默寫入）。",
        examples=[False],
    )
    discord_channel_id: int | str | None = Field(
        default=None,
        description="目標 Discord 頻道 ID（僅 notify_discord=true 時有效，須位於伺服器允許名單內，否則回傳 403）。",
        examples=["123456789012345678"],
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name 不可為空白")
        if len(cleaned) > 200:
            raise ValueError("name 長度不可超過 200 字元")
        return cleaned

    @field_validator("area", "nearest_station", "station", "category", "dish", "recommended_by")
    @classmethod
    def validate_short_text(cls, value: str | None) -> str | None:
        return _clean_optional_str(value, max_length=200)

    @field_validator("lunch_budget_text", "dinner_budget_text")
    @classmethod
    def validate_budget_text(cls, value: str | None) -> str | None:
        return _clean_optional_str(value, max_length=120)

    @field_validator("business_hours_text")
    @classmethod
    def validate_hours_text(cls, value: str | None) -> str | None:
        return _clean_optional_str(value, max_length=800)

    @field_validator("comment")
    @classmethod
    def validate_comment(cls, value: str | None) -> str | None:
        return _clean_optional_str(value, max_length=4000, field_name="comment")

    @field_validator("visit_status", mode="before")
    @classmethod
    def validate_visit_status(cls, value: object) -> str | None:
        cleaned = _clean_optional_str(value, max_length=32, field_name="visit_status")
        if cleaned is None:
            return None
        lowered = cleaned.lower()
        if lowered not in {"wishlist", "visited"}:
            raise ValueError("visit_status 只支援 wishlist 或 visited")
        return lowered

    @field_validator("visited_at")
    @classmethod
    def validate_visited_at(cls, value: str | None) -> str | None:
        return _parse_visited_at(value)

    @field_validator("price_jpy", mode="before")
    @classmethod
    def validate_price_jpy(cls, value: object) -> int | None:
        return _parse_price_jpy(value)

    @field_validator("latitude", "longitude", mode="before")
    @classmethod
    def reject_bool_coordinates(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("latitude 與 longitude 不可為布林值")
        return value

    @field_validator("instagram_url")
    @classmethod
    def validate_instagram_url(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value, max_length=1000, field_name="instagram_url")
        if cleaned is None:
            return None
        canonical = canonicalize_instagram_url(cleaned, require_https=True)
        if not canonical:
            raise ValueError("instagram_url 必須為有效的 HTTPS Instagram 貼文或 Reels 網址")
        return canonical

    @field_validator("tabelog_url")
    @classmethod
    def validate_tabelog_url(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value, max_length=1000, field_name="tabelog_url")
        if cleaned is None:
            return None
        canonical = canonicalize_tabelog_url(cleaned, require_https=True)
        if not canonical:
            raise ValueError("tabelog_url 必須為有效的 HTTPS 食べログ餐廳網址")
        return canonical

    @field_validator("google_place_id")
    @classmethod
    def validate_google_place_id(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value, max_length=200, field_name="google_place_id")
        if cleaned is None:
            return None
        if not is_valid_google_place_id(cleaned):
            raise ValueError("google_place_id 格式無效")
        return cleaned

    @field_validator("google_maps_url")
    @classmethod
    def validate_google_maps_url(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value, max_length=2000, field_name="google_maps_url")
        if cleaned is None:
            return None
        validated = validate_url(cleaned)
        if not validated or not is_google_maps_url(validated, require_https=True):
            raise ValueError("google_maps_url 必須為有效的 HTTPS Google Maps 網址")
        return validated

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value, max_length=2000, field_name="image_url")
        if cleaned is None:
            return None
        validated = validate_url(cleaned)
        if not validated or not validated.lower().startswith("https://"):
            raise ValueError("image_url 必須為有效的 HTTPS 圖片網址")
        return validated

    @field_validator("tags", "keywords")
    @classmethod
    def validate_string_list(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                cleaned.append(text[:80])
        return cleaned

    @field_validator("discord_channel_id", mode="before")
    @classmethod
    def validate_discord_channel_id(cls, value: object) -> str | None:
        return _parse_discord_channel_id(value)

    @model_validator(mode="after")
    def validate_coordinates_and_defaults(self) -> PartnerIngestPayload:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude 與 longitude 必須同時提供或同時留空")
        if self.latitude is not None and self.longitude is not None:
            if isinstance(self.latitude, bool) or isinstance(self.longitude, bool):
                raise ValueError("latitude 與 longitude 必須為有效數值")
            if not (math.isfinite(self.latitude) and math.isfinite(self.longitude)):
                raise ValueError("latitude 與 longitude 必須為有效數值")
            if not (-90.0 <= self.latitude <= 90.0) or not (-180.0 <= self.longitude <= 180.0):
                raise ValueError("latitude 須介於 -90 到 90，longitude 須介於 -180 到 180")
        return self

    def resolved_area(self) -> str | None:
        raw = self.area or self.nearest_station or self.station
        return normalize_station_area(raw)

    def resolved_category(self) -> str:
        return normalize_category(self.category or "未分類")

    def resolved_visit_status(self) -> str:
        if self.visit_status:
            return self.visit_status
        return "visited" if self.visited_at else "wishlist"

    def resolved_tags(self) -> list[str]:
        return [*self.tags, *self.keywords]


class PublicRestaurantComment(BaseModel):
    """Public comment item returned inside PublicRestaurantSummary."""

    id: int = Field(..., description="評論列主鍵 ID。", examples=[101])
    restaurant_id: int = Field(..., description="所屬餐廳 ID。", examples=[65])
    comment: str = Field(..., description="評論內容。", examples=["造訪日期：2026-10-01\n品項：こってり 特別套餐（¥1,630）\n背脂爆量但意外順口，蒜味超香。"])
    created_at: str = Field(..., description="評論建立時間（UTC ISO 字串或資料庫時間戳）。", examples=["2026-10-01 12:00:00"])


class PublicRestaurantSummary(BaseModel):
    """Public restaurant projection returned by PartnerIngestResponse (internal Discord fields omitted)."""

    id: int = Field(..., description="餐廳 ID。", examples=[65])
    name: str = Field(..., description="餐廳名稱。", examples=["平太周 味庵"])
    category: str = Field(..., description="正規化後的料理分類。", examples=["ラーメン"])
    area: str | None = Field(default=None, description="正規化後的地區或車站名稱。", examples=["五反田"])
    tabelog_url: str | None = Field(default=None, description="正規化後的食べログ網址。", examples=["https://tabelog.com/tokyo/A1316/A131603/13000001/"])
    google_maps_url: str | None = Field(default=None, description="Google Maps 連結。", examples=["https://www.google.com/maps/search/?api=1&query=%E5%B9%B3%E5%A4%AA%E5%91%A8&query_place_id=ChIJU_vi2Wv1GGARCLKhgOQhHkM"])
    image_url: str | None = Field(default=None, description="本機快取圖片路徑或外部安全圖片網址。", examples=["/uploads/restaurants/restaurant-65.jpg"])
    comments: str = Field(default="", description="公開顯示用的彙整評論文字。", examples=["造訪日期：2026-10-01\n品項：こってり 特別套餐（¥1,630）\n背脂爆量但意外順口，蒜味超香。\nInstagram: https://www.instagram.com/p/DhAcncwjz4M/"])
    keywords: list[str] = Field(default_factory=list, description="搜尋關鍵字列表。", examples=[["背脂", "濃厚"]])
    tags: list[str] = Field(default_factory=list, description="標籤列表。", examples=[["背脂", "濃厚"]])
    comment_items: list[PublicRestaurantComment] = Field(default_factory=list, description="公開評論明細列。")
    recommended_by: str | None = Field(default=None, description="推薦者或合作夥伴名稱。", examples=["奶辰吃拉麵"])
    created_at: str = Field(..., description="建立時間戳。", examples=["2026-10-01 12:00:00"])
    lunch_budget_text: str | None = Field(default=None, description="午餐預算文字。", examples=["￥1,000～￥1,999"])
    lunch_budget_min: int | None = Field(default=None, description="午餐預算下限（日圓）。", examples=[1000])
    lunch_budget_max: int | None = Field(default=None, description="午餐預算上限（日圓）。", examples=[1999])
    dinner_budget_text: str | None = Field(default=None, description="晚餐預算文字。", examples=["￥1,000～￥1,999"])
    dinner_budget_min: int | None = Field(default=None, description="晚餐預算下限（日圓）。", examples=[1000])
    dinner_budget_max: int | None = Field(default=None, description="晚餐預算上限（日圓）。", examples=[1999])
    price_updated_at: str | None = Field(default=None, description="價格最後更新時間。", examples=["2026-10-01T12:00:00+00:00"])
    business_hours_text: str | None = Field(default=None, description="營業時間原文。", examples=["11:00 - 21:00"])
    business_hours_updated_at: str | None = Field(default=None, description="營業時間最後更新時間。", examples=["2026-10-01T12:00:00+00:00"])
    visit_status: Literal["wishlist", "visited"] = Field(..., description="探店狀態。", examples=["visited"])
    latitude: float | None = Field(default=None, description="WGS84 緯度。", examples=[35.626412])
    longitude: float | None = Field(default=None, description="WGS84 經度。", examples=[139.723411])
    business_hours_json: str | None = Field(default=None, description="結構化營業時間 JSON 字串。", examples=[None])
    tabelog_status: Literal["open", "closed", "relocated", "paused", "unknown"] = Field(default="open", description="營業狀態。", examples=["open"])
    tabelog_status_checked_at: str | None = Field(default=None, description="狀態最後巡檢時間。", examples=[None])
    is_open_now: bool | None = Field(default=None, description="依 Asia/Tokyo 目前時間判斷是否營業中（無法解析時為 null）。", examples=[True])
    is_open_sunday: bool | None = Field(default=None, description="週日是否營業（無法解析時為 null）。", examples=[True])


class PartnerIngestResponse(BaseModel):
    """Response body returned by POST /api/v1/ingest/restaurants on HTTP 201 and HTTP 200."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "ok": True,
                    "action": "created",
                    "restaurant_id": 65,
                    "detail_url": "https://discord-bottaberogudb.org/?shop=65",
                    "map_url": "https://discord-bottaberogudb.org/map?shop=65",
                    "discord_notified": False,
                    "warnings": [],
                    "restaurant": {
                        "id": 65,
                        "name": "平太周 味庵",
                        "category": "ラーメン",
                        "area": "五反田",
                        "tabelog_url": None,
                        "google_maps_url": "https://www.google.com/maps/search/?api=1&query=%E5%B9%B3%E5%A4%AA%E5%91%A8&query_place_id=ChIJU_vi2Wv1GGARCLKhgOQhHkM",
                        "image_url": "/uploads/restaurants/restaurant-65.jpg",
                        "comments": "造訪日期：2026-10-01\n品項：こってり 特別套餐（¥1,630）\n背脂爆量但意外順口，蒜味超香。\nInstagram: https://www.instagram.com/p/DhAcncwjz4M/",
                        "keywords": ["背脂", "濃厚"],
                        "tags": ["背脂", "濃厚"],
                        "comment_items": [
                            {
                                "id": 101,
                                "restaurant_id": 65,
                                "comment": "造訪日期：2026-10-01\n品項：こってり 特別套餐（¥1,630）\n背脂爆量但意外順口，蒜味超香。\nInstagram: https://www.instagram.com/p/DhAcncwjz4M/",
                                "created_at": "2026-10-01 12:00:00",
                            }
                        ],
                        "recommended_by": "奶辰吃拉麵",
                        "created_at": "2026-10-01 12:00:00",
                        "lunch_budget_text": None,
                        "lunch_budget_min": None,
                        "lunch_budget_max": None,
                        "dinner_budget_text": "￥1,000～￥1,999",
                        "dinner_budget_min": 1000,
                        "dinner_budget_max": 1999,
                        "price_updated_at": "2026-10-01T12:00:00+00:00",
                        "business_hours_text": "11:00 - 21:00",
                        "business_hours_updated_at": "2026-10-01T12:00:00+00:00",
                        "visit_status": "visited",
                        "latitude": 35.626412,
                        "longitude": 139.723411,
                        "business_hours_json": None,
                        "tabelog_status": "open",
                        "tabelog_status_checked_at": None,
                        "is_open_now": True,
                        "is_open_sunday": True,
                    },
                }
            ]
        }
    )

    ok: bool = Field(..., description="寫入或冪等收斂是否成功。", examples=[True])
    action: Literal["created", "updated", "unchanged"] = Field(
        ...,
        description="收斂動作：created（新建立，HTTP 201）、updated（補齊欄位或追加新評論，HTTP 200）、unchanged（重複送出且無異動，HTTP 200）。",
        examples=["created"],
    )
    restaurant_id: int = Field(..., description="資料庫中的餐廳主鍵 ID。", examples=[65])
    detail_url: str = Field(..., description="公開餐廳詳情頁深連結。", examples=["https://discord-bottaberogudb.org/?shop=65"])
    map_url: str = Field(..., description="公開互動地圖定位深連結。", examples=["https://discord-bottaberogudb.org/map?shop=65"])
    discord_notified: bool = Field(..., description="本次是否已成功發送無提及 Discord Embed 通知。", examples=[False])
    warnings: list[str] = Field(
        default_factory=list,
        description="非致命警告列表（例如圖片無法下載、未設定 DISCORD_TOKEN 或 Discord 通知失敗）。",
        examples=[[]],
    )
    restaurant: PublicRestaurantSummary = Field(..., description="寫入後的公開餐廳資料。")


class IngestErrorResponse(BaseModel):
    """Error response body returned on HTTP 400, 401, 403, 429, and 503."""

    detail: str = Field(..., description="錯誤原因說明。", examples=["缺少或無效的 Bearer Token。"])


def compose_partner_comment(
    *,
    comment: str | None = None,
    dish: str | None = None,
    price_jpy: int | None = None,
    visited_at: str | None = None,
    instagram_url: str | None = None,
) -> str:
    """Compose structured partner review text without duplicating details already in comment."""

    base = (comment or "").strip()
    norm_base = normalize_search_text(base)
    compact_base = re.sub(r"[,\s]", "", base)

    lines: list[str] = []

    if visited_at:
        date_variants = {
            visited_at,
            visited_at.replace("-", "."),
            visited_at.replace("-", "/"),
        }
        if not any(variant in base for variant in date_variants):
            lines.append(f"造訪日期：{visited_at}")

    clean_dish = (dish or "").strip()
    include_dish = bool(clean_dish and normalize_search_text(clean_dish) not in norm_base)
    include_price = bool(price_jpy is not None and str(price_jpy) not in compact_base)

    if include_dish and include_price:
        lines.append(f"品項：{clean_dish}（¥{price_jpy:,}）")
    elif include_dish:
        lines.append(f"品項：{clean_dish}")
    elif include_price:
        lines.append(f"消費：¥{price_jpy:,}")

    if base:
        lines.append(base)

    canonical_ig = canonicalize_instagram_url(instagram_url) if instagram_url else None
    if canonical_ig and canonical_ig not in extract_canonical_instagram_urls(base):
        lines.append(f"Instagram: {canonical_ig}")

    return "\n".join(lines).strip()


def _resolve_allowed_channel_ids(env: Mapping[str, str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for key in ("ALLOWED_TEXT_CHANNEL_IDS", "ALLOWED_CHANNEL_IDS"):
        raw = str(env.get(key, "") or "")
        for token in raw.split(","):
            cleaned = token.strip()
            if cleaned.isdigit() and int(cleaned) > 0 and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
    return ordered


def resolve_ingest_notify_channel(
    requested_channel_id: str | None,
    env: Mapping[str, str],
) -> tuple[str | None, int | None, str | None]:
    """Resolve and authorize Discord target channel.

    Returns (channel_id, error_http_status, message).
    """

    allowed_list = _resolve_allowed_channel_ids(env)
    allowed_set = set(allowed_list)

    raw_patrol = str(env.get("PATROL_NOTIFY_CHANNEL_ID", "") or "").strip()
    patrol_id = raw_patrol if raw_patrol.isdigit() and int(raw_patrol) > 0 else None

    raw_ingest_env = str(env.get("INGEST_NOTIFY_CHANNEL_ID", "") or "").strip()
    ingest_env_id = raw_ingest_env if raw_ingest_env.isdigit() and int(raw_ingest_env) > 0 else None

    target_id = requested_channel_id or ingest_env_id or (allowed_list[0] if allowed_list else None) or patrol_id
    if not target_id:
        return None, None, "未設定 Discord 通知頻道，已略過 Discord 通知。"

    if allowed_set and target_id not in allowed_set and target_id != patrol_id:
        return None, 403, "指定的 discord_channel_id 不在允許的頻道名單內。"

    return target_id, None, None


def _sanitize_discord_text(value: object, *, max_len: int | None = None) -> str:
    text = str(value or "")
    text = RAW_MENTION_RE.sub("", text)
    text = MASS_MENTION_RE.sub(r"\1", text)
    text = text.strip()
    if max_len is not None and len(text) > max_len:
        text = f"{text[: max_len - 1].rstrip()}…"
    return text


def build_ingest_discord_embed(
    restaurant: Restaurant,
    *,
    detail_url: str,
    map_url: str,
    public_base_url: str,
    action: str,
) -> dict[str, Any]:
    """Build a zero-mention Discord Embed dict for an ingested restaurant."""

    visit_label = "已吃過（踩點）" if restaurant.visit_status == "visited" else "想去（口袋名單）"
    action_badge = "新增收藏" if action == "created" else "更新紀錄"
    title = _sanitize_discord_text(f"{restaurant.name}（{action_badge}）", max_len=256)
    summary = _sanitize_discord_text(restaurant.comments, max_len=400)

    links = [f"[筆記詳情]({detail_url})", f"[互動地圖]({map_url})"]
    if restaurant.tabelog_url:
        safe_tabelog = sanitize_url(restaurant.tabelog_url)
        if safe_tabelog:
            links.append(f"[食べログ]({safe_tabelog})")
    if restaurant.google_maps_url:
        safe_gmaps = sanitize_url(restaurant.google_maps_url)
        if safe_gmaps:
            links.append(f"[Google Maps]({safe_gmaps})")

    fields: list[dict[str, Any]] = [
        {"name": "地區", "value": _sanitize_discord_text(restaurant.area or "未填寫", max_len=128), "inline": True},
        {"name": "分類", "value": _sanitize_discord_text(restaurant.category or "未分類", max_len=128), "inline": True},
        {"name": "探店狀態", "value": visit_label, "inline": True},
    ]
    if restaurant.recommended_by:
        fields.append(
            {
                "name": "推薦者",
                "value": _sanitize_discord_text(restaurant.recommended_by, max_len=128),
                "inline": True,
            }
        )
    fields.append({"name": "連結", "value": "｜".join(links), "inline": False})

    embed: dict[str, Any] = {
        "title": title,
        "url": detail_url,
        "color": 0xCE8E4A,
        "fields": fields,
    }
    if summary:
        embed["description"] = summary

    image_url = restaurant.image_url or ""
    if image_url.startswith("/uploads/restaurants/") and public_base_url.lower().startswith("https://"):
        embed["thumbnail"] = {"url": f"{public_base_url.rstrip('/')}{image_url}"}
    elif image_url.lower().startswith("https://"):
        safe_img = sanitize_url(image_url, image=True)
        if safe_img:
            embed["thumbnail"] = {"url": safe_img}
    return embed


def send_ingest_discord_embed(
    bot_token: str,
    channel_id: str,
    embed: Mapping[str, Any],
    *,
    timeout: float = 10.0,
) -> None:
    """POST a zero-mention embed to Discord Bot REST API."""

    clean_token = bot_token.strip()
    clean_channel = str(channel_id).strip()
    if not clean_token:
        raise ValueError("DISCORD_TOKEN 未設定")
    if not clean_channel.isdigit() or int(clean_channel) <= 0:
        raise ValueError("無效的 Discord 頻道 ID")

    url = f"{DISCORD_API_BASE_URL}/channels/{clean_channel}/messages"
    payload = {
        "embeds": [dict(embed)],
        "allowed_mentions": {"parse": []},
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bot {clean_token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": DISCORD_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib_request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None and hasattr(response, "getcode"):
                status = response.getcode()
            if isinstance(status, int) and status >= 400:
                raise RuntimeError(f"Discord 通知失敗（HTTP {status}）。")
    except urllib_error.HTTPError as exc:
        raise RuntimeError(f"Discord 通知失敗（HTTP {exc.code}）。") from None
    except urllib_error.URLError as exc:
        reason_type = type(exc.reason).__name__ if exc.reason is not None else "URLError"
        raise RuntimeError(f"Discord 通知網路錯誤（{reason_type}）。") from None
    except OSError as exc:
        raise RuntimeError(f"Discord 通知傳輸錯誤（{type(exc).__name__}）。") from None


@dataclass(frozen=True)
class IngestOutcome:
    status_code: int
    body: dict[str, Any]


def ingest_partner_restaurant(
    *,
    db: RestaurantDB,
    payload: PartnerIngestPayload,
    partner_name: str,
    public_base_url: str,
    env: Mapping[str, str],
    serialize_public_restaurant: Callable[[Restaurant], dict[str, Any]],
    cleanup_unused_image: Callable[[str | None], None] | None = None,
    google_maps_server_api_key: str = "",
) -> IngestOutcome:
    """Execute zero-OpenAI enrichment, idempotent upsert, and optional Discord notification."""

    warnings: list[str] = []
    notify_channel_id: str | None = None
    if payload.notify_discord:
        notify_channel_id, err_status, err_msg = resolve_ingest_notify_channel(
            payload.discord_channel_id,
            env,
        )
        if err_status is not None:
            return IngestOutcome(status_code=err_status, body={"detail": err_msg})
        if err_msg:
            warnings.append(err_msg)

    resolved_area = payload.resolved_area()
    resolved_category = payload.resolved_category()
    resolved_visit_status = payload.resolved_visit_status()
    recommended_by = payload.recommended_by or partner_name
    composed_comment = compose_partner_comment(
        comment=payload.comment,
        dish=payload.dish,
        price_jpy=payload.price_jpy if isinstance(payload.price_jpy, int) else None,
        visited_at=payload.visited_at,
        instagram_url=payload.instagram_url,
    )
    incoming_ig_urls = extract_canonical_instagram_urls(composed_comment)
    if payload.instagram_url:
        incoming_ig_urls.add(payload.instagram_url)

    place_id = payload.google_place_id or extract_google_place_id(payload.google_maps_url)

    existing = db.find_matching_restaurant(
        name=payload.name,
        area=resolved_area,
        tabelog_url=payload.tabelog_url,
        google_place_id=place_id,
        google_maps_url=payload.google_maps_url,
        instagram_urls=incoming_ig_urls,
    )

    if not place_id and existing is not None:
        place_id = existing.google_place_id or extract_google_place_id(existing.google_maps_url)

    latitude = payload.latitude
    longitude = payload.longitude
    google_maps_url = payload.google_maps_url
    business_hours_text = payload.business_hours_text
    business_hours_updated_at: str | None = None
    lunch_budget_text = payload.lunch_budget_text
    lunch_budget_min, lunch_budget_max = extractor.parse_budget_range(lunch_budget_text)
    dinner_budget_text = payload.dinner_budget_text
    dinner_budget_min, dinner_budget_max = extractor.parse_budget_range(dinner_budget_text)
    price_updated_at: str | None = None
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if business_hours_text:
        business_hours_updated_at = now_iso
    if lunch_budget_text or dinner_budget_text:
        price_updated_at = now_iso

    if (latitude is None or longitude is None) and google_maps_url:
        coords = extractor.extract_coordinates_from_google_maps_url(google_maps_url)
        if coords is not None:
            latitude, longitude = coords

    has_coords = (latitude is not None and longitude is not None) or (
        existing is not None and existing.latitude is not None and existing.longitude is not None
    )
    has_maps_url = bool(google_maps_url) or bool(existing and existing.google_maps_url)
    has_hours = bool(business_hours_text) or bool(existing and existing.business_hours_text)
    has_budget = bool(lunch_budget_text or dinner_budget_text) or bool(
        existing and (existing.lunch_budget_text or existing.dinner_budget_text)
    )

    api_key = (google_maps_server_api_key or env.get("GOOGLE_MAPS_SERVER_API_KEY", "")).strip()
    place_details: extractor.GooglePlaceDetails | None = None
    tabelog_status = "open"
    if api_key and not (has_coords and has_maps_url and has_hours and has_budget):
        if place_id:
            try:
                place_details = extractor.fetch_google_place_details_by_id(place_id, api_key=api_key)
            except Exception:
                place_details = None
        if place_details is None:
            query = extractor.extract_google_maps_query(google_maps_url) or (
                f"{payload.name} {resolved_area or ''}".strip()
            )
            if query:
                try:
                    place_details = extractor.fetch_google_place_details(query, api_key=api_key)
                except Exception:
                    place_details = None

    if place_details is not None:
        if latitude is None and longitude is None and place_details.latitude is not None and place_details.longitude is not None:
            latitude = place_details.latitude
            longitude = place_details.longitude
        if not google_maps_url and place_details.google_maps_url:
            google_maps_url = place_details.google_maps_url
        if not business_hours_text and place_details.business_hours_text:
            business_hours_text = place_details.business_hours_text
            business_hours_updated_at = now_iso
        if not lunch_budget_text and not dinner_budget_text and place_details.price_text:
            dinner_budget_text = place_details.price_text
            dinner_budget_min = place_details.price_min
            dinner_budget_max = place_details.price_max
            price_updated_at = now_iso
        if place_details.business_status in {"closed", "paused"}:
            tabelog_status = place_details.business_status

    if not google_maps_url and place_id:
        google_maps_url = build_google_maps_place_url(payload.name, place_id, resolved_area)

    cached_image_url: str | None = None
    existing_has_local_image = bool(
        existing and existing.image_url and existing.image_url.startswith("/uploads/restaurants/")
    )
    if payload.image_url and not existing_has_local_image:
        try:
            cached_image_url = extractor.download_external_restaurant_image(payload.image_url)
        except Exception:
            cached_image_url = None
        if not cached_image_url:
            warnings.append("圖片下載或驗證失敗，已略過圖片並照常保存餐廳資料。")

    business_hours_json = serialize_business_hours(business_hours_text) if business_hours_text else None
    restaurant_id, action, saved = db.upsert_restaurant_idempotent(
        name=payload.name,
        category=resolved_category,
        area=resolved_area,
        tabelog_url=payload.tabelog_url,
        google_maps_url=google_maps_url,
        comments=composed_comment,
        keywords=payload.resolved_tags(),
        source_channel_id=0,
        source_message_id=None,
        created_by=f"api:{partner_name}",
        recommended_by=recommended_by,
        image_url=cached_image_url,
        lunch_budget_text=lunch_budget_text,
        lunch_budget_min=lunch_budget_min,
        lunch_budget_max=lunch_budget_max,
        dinner_budget_text=dinner_budget_text,
        dinner_budget_min=dinner_budget_min,
        dinner_budget_max=dinner_budget_max,
        price_updated_at=price_updated_at,
        business_hours_text=business_hours_text,
        business_hours_updated_at=business_hours_updated_at,
        visit_status=resolved_visit_status,
        latitude=latitude,
        longitude=longitude,
        business_hours_json=business_hours_json,
        tabelog_status=tabelog_status,
        google_place_id=place_id,
        instagram_urls=incoming_ig_urls,
    )

    if cached_image_url and saved.image_url != cached_image_url and cleanup_unused_image is not None:
        cleanup_unused_image(cached_image_url)

    clean_base = public_base_url.rstrip("/")
    detail_url = f"{clean_base}/?shop={restaurant_id}"
    map_url = f"{clean_base}/map?shop={restaurant_id}"

    discord_notified = False
    if payload.notify_discord and notify_channel_id and action in {"created", "updated"}:
        discord_token = str(env.get("DISCORD_TOKEN", "") or "").strip()
        if not discord_token:
            warnings.append("未設定 DISCORD_TOKEN，已略過 Discord 通知。")
        else:
            embed = build_ingest_discord_embed(
                saved,
                detail_url=detail_url,
                map_url=map_url,
                public_base_url=clean_base,
                action=action,
            )
            try:
                send_ingest_discord_embed(discord_token, notify_channel_id, embed)
                discord_notified = True
            except (ValueError, RuntimeError) as exc:
                warnings.append(str(exc))

    status_code = 201 if action == "created" else 200
    body = {
        "ok": True,
        "action": action,
        "restaurant_id": restaurant_id,
        "detail_url": detail_url,
        "map_url": map_url,
        "discord_notified": discord_notified,
        "warnings": warnings,
        "restaurant": serialize_public_restaurant(saved),
    }
    return IngestOutcome(status_code=status_code, body=body)
