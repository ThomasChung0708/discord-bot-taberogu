from __future__ import annotations

"""SQLite 資料存取層。

這個檔案只負責「資料怎麼存、怎麼查」：
- 建立 restaurants 資料表
- 新增或更新餐廳
- 搜尋餐廳
- 追加評論
- 做日文搜尋正規化，例如 カツ / かつ / ｶﾂ 視為同一種搜尋字

把資料庫邏輯集中在這裡，可以讓 bot.py 不需要知道 SQL 細節。
"""

import json
import math
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterator
from typing import Iterable

from hours_parser import serialize_business_hours
from url_utils import (
    canonicalize_tabelog_url,
    extract_canonical_instagram_urls,
    extract_google_place_id,
    is_tabelog_restaurant_id_url,
    is_valid_google_place_id,
    validate_url,
)


VALID_VISIT_STATUSES = ("wishlist", "visited")
VALID_TABELOG_STATUSES = ("open", "closed", "relocated", "paused", "unknown")
_VISIT_STATUS_ALIASES = {
    "wishlist": "wishlist",
    "想去": "wishlist",
    "口袋名單": "wishlist",
    "行きたい": "wishlist",
    "visited": "visited",
    "已吃過": "visited",
    "踩點": "visited",
    "訪問済": "visited",
}
_TABELOG_STATUS_SET = frozenset(VALID_TABELOG_STATUSES)
_UNSET = object()


def normalize_visit_status(value: str | None) -> str:
    """Normalize visit status aliases to 'wishlist' or 'visited'."""

    key = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    return _VISIT_STATUS_ALIASES.get(key, "wishlist")


def normalize_tabelog_status(value: str | None) -> str:
    """Normalize Tabelog availability status with 'open' as default."""

    key = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    return key if key in _TABELOG_STATUS_SET else "open"


def _normalize_coordinates(
    latitude: float | None,
    longitude: float | None,
) -> tuple[float | None, float | None]:
    """Validate paired WGS84 coordinates (both finite numbers or both None)."""

    if (latitude is None) != (longitude is None):
        raise ValueError("latitude and longitude must both be provided or both be None")
    if latitude is None and longitude is None:
        return None, None
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        raise ValueError("latitude and longitude must be finite numbers")
    lat = float(latitude)
    lng = float(longitude)
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError("latitude and longitude must be finite numbers")
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        raise ValueError("latitude must be in [-90, 90] and longitude in [-180, 180]")
    return lat, lng


@dataclass(frozen=True)
class Restaurant:
    """餐廳資料在 Python 裡的表示方式。

    dataclass 讓資料結構清楚、型別明確，也比直接傳 dict 更好理解。
    frozen=True 代表建立後不應該直接修改欄位；要修改資料就透過 RestaurantDB。
    """

    id: int
    name: str
    category: str
    area: str | None
    tabelog_url: str | None
    google_maps_url: str | None
    image_url: str | None
    comments: str
    keywords: list[str]
    tags: list[str]
    source_channel_id: int
    source_message_id: int | None
    created_by: str
    recommended_by: str | None
    created_at: str
    lunch_budget_text: str | None = None
    lunch_budget_min: int | None = None
    lunch_budget_max: int | None = None
    dinner_budget_text: str | None = None
    dinner_budget_min: int | None = None
    dinner_budget_max: int | None = None
    price_updated_at: str | None = None
    business_hours_text: str | None = None
    business_hours_updated_at: str | None = None
    visit_status: str = "wishlist"
    latitude: float | None = None
    longitude: float | None = None
    business_hours_json: str | None = None
    tabelog_status: str = "open"
    tabelog_status_checked_at: str | None = None
    google_place_id: str | None = None


@dataclass(frozen=True)
class RestaurantComment:
    """Single comment attached to one restaurant."""

    id: int
    restaurant_id: int
    comment: str
    created_by: str
    created_at: str
    source_message_id: int | None = None


@dataclass(frozen=True)
class ChatMemoryMessage:
    """One non-bot Discord message saved as short-term recommendation memory."""

    message_id: int
    guild_id: int
    channel_id: int
    author_id: int
    author_name: str
    content: str
    created_at: str


_SQLITE_IN_CHUNK_SIZE = 900


class RestaurantDB:
    """包裝 SQLite 操作的類別。"""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._init()

    def connect(self) -> sqlite3.Connection:
        """建立 SQLite 連線，並讓查詢結果可以用 row["欄位名"] 讀取。"""
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """資料庫交易的 helper。

        with self.session() as conn:
            ...

        離開 with 區塊時會 commit 並關閉連線，避免忘記關資料庫。
        """

        conn = self.connect()
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init(self) -> None:
        """初始化資料表與索引。

        CREATE TABLE IF NOT EXISTS 代表如果資料表已存在就不重建，
        因此每次 bot 啟動都可以安全呼叫。
        """

        with self.session() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS restaurants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    area TEXT,
                    tabelog_url TEXT,
                    google_maps_url TEXT,
                    image_url TEXT,
                    comments TEXT NOT NULL,
                    keywords_json TEXT NOT NULL,
                    source_channel_id INTEGER NOT NULL,
                    source_message_id INTEGER,
                    created_by TEXT NOT NULL,
                    recommended_by TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    lunch_budget_text TEXT,
                    lunch_budget_min INTEGER,
                    lunch_budget_max INTEGER,
                    dinner_budget_text TEXT,
                    dinner_budget_min INTEGER,
                    dinner_budget_max INTEGER,
                    price_updated_at TEXT,
                    business_hours_text TEXT,
                    business_hours_updated_at TEXT,
                    visit_status TEXT NOT NULL DEFAULT 'wishlist',
                    latitude REAL,
                    longitude REAL,
                    business_hours_json TEXT,
                    tabelog_status TEXT NOT NULL DEFAULT 'open',
                    tabelog_status_checked_at TEXT,
                    google_place_id TEXT,
                    UNIQUE(name, tabelog_url)
                )
                """
            )
            self._ensure_column(conn, "image_url", "TEXT")
            self._ensure_column(conn, "lunch_budget_text", "TEXT")
            self._ensure_column(conn, "lunch_budget_min", "INTEGER")
            self._ensure_column(conn, "lunch_budget_max", "INTEGER")
            self._ensure_column(conn, "dinner_budget_text", "TEXT")
            self._ensure_column(conn, "dinner_budget_min", "INTEGER")
            self._ensure_column(conn, "dinner_budget_max", "INTEGER")
            self._ensure_column(conn, "price_updated_at", "TEXT")
            self._ensure_column(conn, "recommended_by", "TEXT")
            self._ensure_column(conn, "business_hours_text", "TEXT")
            self._ensure_column(conn, "business_hours_updated_at", "TEXT")
            self._ensure_column(conn, "visit_status", "TEXT NOT NULL DEFAULT 'wishlist'")
            self._ensure_column(conn, "latitude", "REAL")
            self._ensure_column(conn, "longitude", "REAL")
            self._ensure_column(conn, "business_hours_json", "TEXT")
            self._ensure_column(conn, "tabelog_status", "TEXT NOT NULL DEFAULT 'open'")
            self._ensure_column(conn, "tabelog_status_checked_at", "TEXT")
            self._ensure_column(conn, "google_place_id", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_restaurants_category ON restaurants(category)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_restaurants_visit_status ON restaurants(visit_status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS restaurant_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    restaurant_id INTEGER NOT NULL,
                    comment TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    source_message_id INTEGER,
                    FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS restaurant_tags (
                    restaurant_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (restaurant_id, tag),
                    FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_restaurant_comments_restaurant_id ON restaurant_comments(restaurant_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_restaurant_tags_tag ON restaurant_tags(tag)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_memory_messages (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    author_id INTEGER NOT NULL,
                    author_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_memory_channel_created
                ON chat_memory_messages(guild_id, channel_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_memory_summaries (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, channel_id)
                )
                """
            )
            self._migrate_comments_and_tags(conn)
            self._backfill_business_hours_json(conn)

    def _ensure_column(self, conn: sqlite3.Connection, name: str, definition: str) -> None:
        """舊 DB 升級用：缺欄位時自動 ALTER TABLE 加上。"""

        columns = {row["name"] for row in conn.execute("PRAGMA table_info(restaurants)").fetchall()}
        if name not in columns:
            conn.execute(f"ALTER TABLE restaurants ADD COLUMN {name} {definition}")

    def _migrate_comments_and_tags(self, conn: sqlite3.Connection) -> None:
        """Backfill normalized comments and tags from the legacy columns."""

        rows = conn.execute(
            "SELECT id, comments, keywords_json, name, category, area FROM restaurants"
        ).fetchall()
        for row in rows:
            restaurant_id = int(row["id"])
            existing_comment = conn.execute(
                "SELECT 1 FROM restaurant_comments WHERE restaurant_id = ? LIMIT 1",
                (restaurant_id,),
            ).fetchone()
            comments = _remove_basic_info_placeholder(str(row["comments"] or "").strip())
            if comments and not existing_comment:
                conn.execute(
                    """
                    INSERT INTO restaurant_comments (restaurant_id, comment, created_by)
                    VALUES (?, ?, ?)
                    """,
                    (restaurant_id, comments, "Migration"),
                )

            try:
                keywords = json.loads(row["keywords_json"] or "[]")
            except json.JSONDecodeError:
                keywords = []
            tags = clean_keyword_list(
                keywords,
                name=row["name"],
                category=row["category"],
                area=row["area"],
            )
            for tag in tags:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO restaurant_tags (restaurant_id, tag)
                    VALUES (?, ?)
                    """,
                    (restaurant_id, tag),
                )

    def _backfill_business_hours_json(self, conn: sqlite3.Connection) -> None:
        """Backfill structured business_hours_json for rows with raw hours text."""

        rows = conn.execute(
            """
            SELECT id, business_hours_text
            FROM restaurants
            WHERE business_hours_text IS NOT NULL
              AND trim(business_hours_text) != ''
              AND business_hours_json IS NULL
            """
        ).fetchall()
        for row in rows:
            hours_json = serialize_business_hours(row["business_hours_text"])
            if hours_json is not None:
                conn.execute(
                    "UPDATE restaurants SET business_hours_json = ? WHERE id = ?",
                    (hours_json, int(row["id"])),
                )

    def _append_comment_row(
        self,
        conn: sqlite3.Connection,
        *,
        restaurant_id: int,
        comment: str,
        created_by: str,
        source_message_id: int | None = None,
    ) -> None:
        """Insert one normalized comment row."""

        text = comment.strip()
        if not text:
            return
        conn.execute(
            """
            INSERT INTO restaurant_comments (
                restaurant_id, comment, created_by, source_message_id
            )
            VALUES (?, ?, ?, ?)
            """,
            (restaurant_id, text, created_by, source_message_id),
        )

    def _set_tags(
        self,
        conn: sqlite3.Connection,
        restaurant_id: int,
        tags: Iterable[str],
    ) -> None:
        """Replace normalized tags for one restaurant."""

        conn.execute("DELETE FROM restaurant_tags WHERE restaurant_id = ?", (restaurant_id,))
        for tag in clean_keyword_list(tags):
            conn.execute(
                """
                INSERT OR IGNORE INTO restaurant_tags (restaurant_id, tag)
                VALUES (?, ?)
                """,
                (restaurant_id, tag),
            )

    def add_restaurant(
        self,
        *,
        name: str,
        category: str,
        area: str | None,
        tabelog_url: str | None,
        google_maps_url: str | None,
        comments: str,
        keywords: Iterable[str],
        source_channel_id: int,
        source_message_id: int | None,
        created_by: str,
        recommended_by: str | None = None,
        image_url: str | None = None,
        lunch_budget_text: str | None = None,
        lunch_budget_min: int | None = None,
        lunch_budget_max: int | None = None,
        dinner_budget_text: str | None = None,
        dinner_budget_min: int | None = None,
        dinner_budget_max: int | None = None,
        price_updated_at: str | None = None,
        business_hours_text: str | None = None,
        business_hours_updated_at: str | None = None,
        visit_status: str = "wishlist",
        latitude: float | None = None,
        longitude: float | None = None,
        business_hours_json: str | None = None,
        tabelog_status: str = "open",
        tabelog_status_checked_at: str | None = None,
        google_place_id: str | None = None,
    ) -> int:
        """新增或覆蓋同一家餐廳。

        這裡用 UNIQUE(name, tabelog_url) 避免同一間餐廳重複建立。
        如果 name + tabelog_url 已存在，更新原列並保留 id 與既有評論。
        """

        tabelog_url = validate_url(tabelog_url)
        google_maps_url = validate_url(google_maps_url)
        image_url = validate_url(image_url, image=True)
        resolved_place_id = _clean_place_id(google_place_id) or extract_google_place_id(google_maps_url)
        category = normalize_category(category)
        area = normalize_area(area)
        normalized_visit = normalize_visit_status(visit_status)
        normalized_tabelog_status = normalize_tabelog_status(tabelog_status)
        lat, lng = _normalize_coordinates(latitude, longitude)
        clean_hours_text = (
            business_hours_text.strip()
            if business_hours_text and business_hours_text.strip()
            else None
        )
        clean_hours_json = (
            business_hours_json.strip()
            if isinstance(business_hours_json, str) and business_hours_json.strip()
            else None
        )
        if clean_hours_json is None and clean_hours_text is not None:
            clean_hours_json = serialize_business_hours(clean_hours_text)
        clean_checked_at = (
            tabelog_status_checked_at.strip()
            if isinstance(tabelog_status_checked_at, str) and tabelog_status_checked_at.strip()
            else None
        )
        clean_keywords = clean_keyword_list(keywords, name=name, category=category, area=area)
        with self.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO restaurants (
                    id, name, category, area, tabelog_url, google_maps_url, image_url, comments,
                    keywords_json, source_channel_id, source_message_id, created_by, recommended_by,
                    lunch_budget_text, lunch_budget_min, lunch_budget_max,
                    dinner_budget_text, dinner_budget_min, dinner_budget_max, price_updated_at,
                    business_hours_text, business_hours_updated_at,
                    visit_status, latitude, longitude, business_hours_json,
                    tabelog_status, tabelog_status_checked_at, google_place_id
                )
                VALUES (
                    (SELECT id FROM restaurants WHERE name = ? AND COALESCE(tabelog_url, '') = COALESCE(?, '')),
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    category = excluded.category,
                    area = excluded.area,
                    tabelog_url = excluded.tabelog_url,
                    google_maps_url = excluded.google_maps_url,
                    image_url = excluded.image_url,
                    comments = excluded.comments,
                    keywords_json = excluded.keywords_json,
                    source_channel_id = excluded.source_channel_id,
                    source_message_id = excluded.source_message_id,
                    created_by = excluded.created_by,
                    recommended_by = excluded.recommended_by,
                    lunch_budget_text = excluded.lunch_budget_text,
                    lunch_budget_min = excluded.lunch_budget_min,
                    lunch_budget_max = excluded.lunch_budget_max,
                    dinner_budget_text = excluded.dinner_budget_text,
                    dinner_budget_min = excluded.dinner_budget_min,
                    dinner_budget_max = excluded.dinner_budget_max,
                    price_updated_at = excluded.price_updated_at,
                    business_hours_text = excluded.business_hours_text,
                    business_hours_updated_at = excluded.business_hours_updated_at,
                    visit_status = CASE
                        WHEN excluded.visit_status = 'visited' THEN 'visited'
                        ELSE restaurants.visit_status
                    END,
                    latitude = COALESCE(excluded.latitude, restaurants.latitude),
                    longitude = COALESCE(excluded.longitude, restaurants.longitude),
                    business_hours_json = COALESCE(excluded.business_hours_json, restaurants.business_hours_json),
                    tabelog_status = CASE
                        WHEN excluded.tabelog_status_checked_at IS NOT NULL OR excluded.tabelog_status != 'open'
                        THEN excluded.tabelog_status
                        ELSE restaurants.tabelog_status
                    END,
                    tabelog_status_checked_at = COALESCE(
                        excluded.tabelog_status_checked_at,
                        restaurants.tabelog_status_checked_at
                    ),
                    google_place_id = COALESCE(excluded.google_place_id, restaurants.google_place_id)
                RETURNING id
                """,
                (
                    name,
                    tabelog_url,
                    name,
                    category,
                    area,
                    tabelog_url,
                    google_maps_url,
                    image_url.strip() if image_url and image_url.strip() else None,
                    comments,
                    json.dumps(clean_keywords, ensure_ascii=False),
                    source_channel_id,
                    source_message_id,
                    created_by,
                    recommended_by.strip() if recommended_by and recommended_by.strip() else None,
                    lunch_budget_text,
                    lunch_budget_min,
                    lunch_budget_max,
                    dinner_budget_text,
                    dinner_budget_min,
                    dinner_budget_max,
                    price_updated_at,
                    clean_hours_text,
                    business_hours_updated_at,
                    normalized_visit,
                    lat,
                    lng,
                    clean_hours_json,
                    normalized_tabelog_status,
                    clean_checked_at,
                    resolved_place_id,
                ),
            )
            restaurant_id = int(cur.fetchone()[0])
            self._set_tags(conn, restaurant_id, clean_keywords)
            legacy_comments = _remove_basic_info_placeholder(comments.strip())
            if legacy_comments:
                self._append_comment_row(
                    conn,
                    restaurant_id=restaurant_id,
                    comment=legacy_comments,
                    created_by=created_by,
                    source_message_id=source_message_id,
                )
            return restaurant_id

    def find_matching_restaurant(
        self,
        *,
        name: str,
        area: str | None = None,
        tabelog_url: str | None = None,
        google_place_id: str | None = None,
        google_maps_url: str | None = None,
        instagram_urls: Iterable[str] = (),
    ) -> Restaurant | None:
        """Find an existing restaurant using deterministic multi-key priority matching."""

        with self.session() as conn:
            row = self._find_matching_row_conn(
                conn,
                name=name,
                area=area,
                tabelog_url=tabelog_url,
                google_place_id=google_place_id,
                google_maps_url=google_maps_url,
                instagram_urls=instagram_urls,
            )
            if row is None:
                return None
            return self._row_to_restaurant(row, tags=self._tags_for_conn(conn, int(row["id"])))

    def _find_matching_row_conn(
        self,
        conn: sqlite3.Connection,
        *,
        name: str,
        area: str | None = None,
        tabelog_url: str | None = None,
        google_place_id: str | None = None,
        google_maps_url: str | None = None,
        instagram_urls: Iterable[str] = (),
    ) -> sqlite3.Row | None:
        rows = conn.execute("SELECT * FROM restaurants ORDER BY id ASC").fetchall()
        if not rows:
            return None

        incoming_name_key = _normalize_identity_name(name)
        incoming_canon_tabelog = canonicalize_tabelog_url(tabelog_url)
        if incoming_canon_tabelog:
            is_shop_id_url = is_tabelog_restaurant_id_url(incoming_canon_tabelog)
            for row in rows:
                if canonicalize_tabelog_url(row["tabelog_url"]) != incoming_canon_tabelog:
                    continue
                if is_shop_id_url or _normalize_identity_name(row["name"]) == incoming_name_key:
                    return row

        incoming_place_id = _clean_place_id(google_place_id) or extract_google_place_id(google_maps_url)
        if incoming_place_id:
            for row in rows:
                existing_place_id = _clean_place_id(row["google_place_id"]) or extract_google_place_id(
                    row["google_maps_url"]
                )
                if existing_place_id == incoming_place_id:
                    return row

        incoming_ig_urls: set[str] = set()
        for url in instagram_urls:
            incoming_ig_urls.update(extract_canonical_instagram_urls(str(url)))
        if incoming_ig_urls:
            comments_by_id = self._comments_for_many_conn(conn, (int(row["id"]) for row in rows))
            for row in rows:
                rid = int(row["id"])
                existing_ig_urls = extract_canonical_instagram_urls(row["comments"])
                for comment_item in comments_by_id.get(rid, ()):
                    existing_ig_urls.update(extract_canonical_instagram_urls(comment_item.comment))
                if incoming_ig_urls & existing_ig_urls:
                    return row

        incoming_area_key = _normalize_identity_area(area)
        if incoming_name_key:
            for row in rows:
                existing_canon_tabelog = canonicalize_tabelog_url(row["tabelog_url"])
                if incoming_canon_tabelog and existing_canon_tabelog:
                    continue
                if _normalize_identity_name(row["name"]) != incoming_name_key:
                    continue
                if _normalize_identity_area(row["area"]) == incoming_area_key:
                    return row
        return None

    def upsert_restaurant_idempotent(
        self,
        *,
        name: str,
        category: str,
        area: str | None,
        tabelog_url: str | None,
        google_maps_url: str | None,
        comments: str,
        keywords: Iterable[str],
        source_channel_id: int,
        source_message_id: int | None,
        created_by: str,
        recommended_by: str | None = None,
        image_url: str | None = None,
        lunch_budget_text: str | None = None,
        lunch_budget_min: int | None = None,
        lunch_budget_max: int | None = None,
        dinner_budget_text: str | None = None,
        dinner_budget_min: int | None = None,
        dinner_budget_max: int | None = None,
        price_updated_at: str | None = None,
        business_hours_text: str | None = None,
        business_hours_updated_at: str | None = None,
        visit_status: str = "wishlist",
        latitude: float | None = None,
        longitude: float | None = None,
        business_hours_json: str | None = None,
        tabelog_status: str = "open",
        tabelog_status_checked_at: str | None = None,
        google_place_id: str | None = None,
        instagram_urls: Iterable[str] = (),
    ) -> tuple[int, str, Restaurant]:
        """Atomically insert or idempotently merge a restaurant without duplicating rows or comments."""

        clean_name = name.strip()
        validated_tabelog = validate_url(tabelog_url)
        canonical_tabelog = canonicalize_tabelog_url(validated_tabelog) or validated_tabelog
        validated_maps = validate_url(google_maps_url)
        validated_image = validate_url(image_url, image=True)
        resolved_place_id = _clean_place_id(google_place_id) or extract_google_place_id(validated_maps)
        normalized_category = normalize_category(category)
        normalized_area = normalize_station_area(area)
        normalized_visit = normalize_visit_status(visit_status)
        normalized_tabelog_status = normalize_tabelog_status(tabelog_status)
        lat, lng = _normalize_coordinates(latitude, longitude)
        clean_hours_text = (
            business_hours_text.strip()
            if business_hours_text and business_hours_text.strip()
            else None
        )
        clean_hours_json = (
            business_hours_json.strip()
            if isinstance(business_hours_json, str) and business_hours_json.strip()
            else None
        )
        if clean_hours_json is None and clean_hours_text is not None:
            clean_hours_json = serialize_business_hours(clean_hours_text)
        clean_checked_at = (
            tabelog_status_checked_at.strip()
            if isinstance(tabelog_status_checked_at, str) and tabelog_status_checked_at.strip()
            else None
        )
        clean_recommended_by = (
            recommended_by.strip() if recommended_by and recommended_by.strip() else None
        )
        clean_comments = _remove_basic_info_placeholder((comments or "").strip())
        incoming_ig_urls = extract_canonical_instagram_urls(clean_comments)
        for url in instagram_urls:
            incoming_ig_urls.update(extract_canonical_instagram_urls(str(url)))
        clean_keywords = clean_keyword_list(
            keywords,
            name=clean_name,
            category=normalized_category,
            area=normalized_area,
        )

        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing_row = self._find_matching_row_conn(
                conn,
                name=clean_name,
                area=normalized_area,
                tabelog_url=canonical_tabelog,
                google_place_id=resolved_place_id,
                google_maps_url=validated_maps,
                instagram_urls=incoming_ig_urls,
            )

            if existing_row is None:
                cur = conn.execute(
                    """
                    INSERT INTO restaurants (
                        name, category, area, tabelog_url, google_maps_url, image_url, comments,
                        keywords_json, source_channel_id, source_message_id, created_by, recommended_by,
                        lunch_budget_text, lunch_budget_min, lunch_budget_max,
                        dinner_budget_text, dinner_budget_min, dinner_budget_max, price_updated_at,
                        business_hours_text, business_hours_updated_at,
                        visit_status, latitude, longitude, business_hours_json,
                        tabelog_status, tabelog_status_checked_at, google_place_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_name,
                        normalized_category,
                        normalized_area,
                        canonical_tabelog,
                        validated_maps,
                        validated_image,
                        clean_comments,
                        json.dumps(clean_keywords, ensure_ascii=False),
                        source_channel_id,
                        source_message_id,
                        created_by,
                        clean_recommended_by,
                        lunch_budget_text.strip() if lunch_budget_text and lunch_budget_text.strip() else None,
                        lunch_budget_min,
                        lunch_budget_max,
                        dinner_budget_text.strip() if dinner_budget_text and dinner_budget_text.strip() else None,
                        dinner_budget_min,
                        dinner_budget_max,
                        price_updated_at,
                        clean_hours_text,
                        business_hours_updated_at,
                        normalized_visit,
                        lat,
                        lng,
                        clean_hours_json,
                        normalized_tabelog_status,
                        clean_checked_at,
                        resolved_place_id,
                    ),
                )
                new_id = int(cur.lastrowid)
                self._set_tags(conn, new_id, clean_keywords)
                if clean_comments:
                    self._append_comment_row(
                        conn,
                        restaurant_id=new_id,
                        comment=clean_comments,
                        created_by=clean_recommended_by or created_by,
                        source_message_id=source_message_id,
                    )
                fresh_row = conn.execute("SELECT * FROM restaurants WHERE id = ?", (new_id,)).fetchone()
                fresh = self._row_to_restaurant(fresh_row, tags=self._tags_for_conn(conn, new_id))
                conn.execute("COMMIT")
                return new_id, "created", fresh

            rid = int(existing_row["id"])
            existing_tags = self._tags_for_conn(conn, rid)
            existing = self._row_to_restaurant(existing_row, tags=existing_tags)
            existing_comment_rows = self._comments_for_many_conn(conn, [rid]).get(rid, [])

            updates: dict[str, object] = {}

            if not existing.area and normalized_area:
                updates["area"] = normalized_area
            if existing.category == "未分類" and normalized_category != "未分類":
                updates["category"] = normalized_category
            if not existing.tabelog_url and canonical_tabelog:
                updates["tabelog_url"] = canonical_tabelog
            existing_place_id = existing.google_place_id or extract_google_place_id(existing.google_maps_url)
            if not existing.google_place_id and resolved_place_id:
                updates["google_place_id"] = resolved_place_id
            elif not existing.google_place_id and existing_place_id:
                updates["google_place_id"] = existing_place_id
            if validated_maps and _should_upgrade_google_maps_url(existing.google_maps_url, validated_maps):
                updates["google_maps_url"] = validated_maps
            if (existing.latitude is None or existing.longitude is None) and lat is not None and lng is not None:
                updates["latitude"] = lat
                updates["longitude"] = lng
            if not existing.business_hours_text and clean_hours_text:
                updates["business_hours_text"] = clean_hours_text
                if business_hours_updated_at:
                    updates["business_hours_updated_at"] = business_hours_updated_at
                if clean_hours_json is not None:
                    updates["business_hours_json"] = clean_hours_json
            elif not existing.business_hours_json and clean_hours_json:
                updates["business_hours_json"] = clean_hours_json
            if not existing.lunch_budget_text and lunch_budget_text and lunch_budget_text.strip():
                updates["lunch_budget_text"] = lunch_budget_text.strip()
                updates["lunch_budget_min"] = lunch_budget_min
                updates["lunch_budget_max"] = lunch_budget_max
                if price_updated_at and not existing.price_updated_at:
                    updates["price_updated_at"] = price_updated_at
            if not existing.dinner_budget_text and dinner_budget_text and dinner_budget_text.strip():
                updates["dinner_budget_text"] = dinner_budget_text.strip()
                updates["dinner_budget_min"] = dinner_budget_min
                updates["dinner_budget_max"] = dinner_budget_max
                if price_updated_at and not existing.price_updated_at:
                    updates["price_updated_at"] = price_updated_at
            if (
                not existing.image_url
                or (
                    not existing.image_url.startswith("/uploads/restaurants/")
                    and validated_image
                    and validated_image.startswith("/uploads/restaurants/")
                )
            ) and validated_image:
                if validated_image != existing.image_url:
                    updates["image_url"] = validated_image
            if existing.visit_status != "visited" and normalized_visit == "visited":
                updates["visit_status"] = "visited"
            if not existing.recommended_by and clean_recommended_by:
                updates["recommended_by"] = clean_recommended_by
            if normalized_tabelog_status != "open" and existing.tabelog_status == "open":
                updates["tabelog_status"] = normalized_tabelog_status
                if clean_checked_at:
                    updates["tabelog_status_checked_at"] = clean_checked_at

            effective_category = str(updates.get("category", existing.category))
            effective_area = updates.get("area", existing.area)
            explicit_incoming_tags = clean_keyword_list(keywords)
            merged_tags = clean_keyword_list(
                [*existing.keywords, *existing.tags, *explicit_incoming_tags],
                name=existing.name,
                category=effective_category,
                area=str(effective_area) if effective_area else None,
            )
            existing_tag_keys = {normalize_search_text(t) for t in existing.tags}
            merged_tag_keys = {normalize_search_text(t) for t in merged_tags}
            tags_changed = bool(merged_tag_keys - existing_tag_keys)
            if tags_changed:
                updates["keywords_json"] = json.dumps(merged_tags, ensure_ascii=False)

            should_append_comment = False
            if clean_comments:
                existing_ig_urls = extract_canonical_instagram_urls(existing.comments)
                for item in existing_comment_rows:
                    existing_ig_urls.update(extract_canonical_instagram_urls(item.comment))
                if incoming_ig_urls:
                    should_append_comment = not bool(incoming_ig_urls & existing_ig_urls)
                else:
                    should_append_comment = not _comment_already_recorded(
                        clean_comments,
                        existing.comments,
                        existing_comment_rows,
                    )

            if should_append_comment:
                comment_author = clean_recommended_by or created_by
                base_comments = _remove_basic_info_placeholder((existing.comments or "").strip())
                if base_comments:
                    section = f"追加評論（{comment_author}）：\n{clean_comments}"
                    updates["comments"] = f"{base_comments}\n\n{section}"
                else:
                    updates["comments"] = clean_comments

            if not updates and not should_append_comment and not tags_changed:
                conn.execute("COMMIT")
                return rid, "unchanged", existing

            if updates:
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE restaurants SET {set_clause} WHERE id = ?",
                    [*updates.values(), rid],
                )
            if tags_changed:
                self._set_tags(conn, rid, merged_tags)
            if should_append_comment:
                self._append_comment_row(
                    conn,
                    restaurant_id=rid,
                    comment=clean_comments,
                    created_by=clean_recommended_by or created_by,
                    source_message_id=source_message_id,
                )

            fresh_row = conn.execute("SELECT * FROM restaurants WHERE id = ?", (rid,)).fetchone()
            fresh = self._row_to_restaurant(fresh_row, tags=self._tags_for_conn(conn, rid))
            conn.execute("COMMIT")
            return rid, "updated", fresh
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def search(
        self,
        keyword: str,
        limit: int = 25,
        visit_status: str | None = None,
    ) -> list[Restaurant]:
        """搜尋餐廳。

        第一段用 SQLite LIKE 做快速搜尋。
        第二段在結果不足時，用 Python 做日文正規化搜尋：
        例如使用者搜尋「牛かつ」，也能命中資料中的「牛カツ」。
        """

        key = keyword.strip().lower()
        normalized_visit = (
            normalize_visit_status(visit_status)
            if visit_status is not None and str(visit_status).strip()
            else None
        )
        visit_clause = " AND visit_status = ?" if normalized_visit else ""
        like_params: list[object] = [f"%{key}%"] * 7
        if normalized_visit:
            like_params.append(normalized_visit)
        like_params.append(limit)
        with self.session() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM restaurants
                WHERE (
                    lower(name) LIKE ?
                    OR lower(category) LIKE ?
                    OR lower(area) LIKE ?
                    OR lower(comments) LIKE ?
                    OR lower(keywords_json) LIKE ?
                    OR EXISTS (
                        SELECT 1 FROM restaurant_comments
                        WHERE restaurant_comments.restaurant_id = restaurants.id
                          AND lower(restaurant_comments.comment) LIKE ?
                    )
                    OR EXISTS (
                        SELECT 1 FROM restaurant_tags
                        WHERE restaurant_tags.restaurant_id = restaurants.id
                          AND lower(restaurant_tags.tag) LIKE ?
                    )
                ){visit_clause}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                like_params,
            ).fetchall()
            tags_by_id: dict[int, list[str]] | None = None
            if len(rows) < limit:
                existing_ids = {int(row["id"]) for row in rows}
                normalized_key = normalize_search_text(keyword)
                if normalized_visit:
                    all_candidates = conn.execute(
                        "SELECT * FROM restaurants WHERE visit_status = ? ORDER BY created_at DESC",
                        (normalized_visit,),
                    ).fetchall()
                else:
                    all_candidates = conn.execute(
                        "SELECT * FROM restaurants ORDER BY created_at DESC"
                    ).fetchall()
                candidate_rows = [
                    row
                    for row in all_candidates
                    if int(row["id"]) not in existing_ids
                ]
                if candidate_rows:
                    candidate_ids = [int(row["id"]) for row in candidate_rows]
                    candidate_tags = self._tags_for_many_conn(conn, candidate_ids)
                    candidate_comments = self._comments_for_many_conn(conn, candidate_ids)
                    extra_rows = []
                    for row in candidate_rows:
                        restaurant_id = int(row["id"])
                        if normalized_key in self._normalized_restaurant_text(
                            conn,
                            row,
                            tags=candidate_tags.get(restaurant_id, []),
                            comments=candidate_comments.get(restaurant_id, []),
                        ):
                            extra_rows.append(row)
                        if len(rows) + len(extra_rows) >= limit:
                            break
                    rows = [*rows, *extra_rows]
                    if rows:
                        missing_tag_ids = [
                            int(row["id"])
                            for row in rows[:limit]
                            if int(row["id"]) not in candidate_tags
                        ]
                        tags_by_id = dict(candidate_tags)
                        if missing_tag_ids:
                            tags_by_id.update(self._tags_for_many_conn(conn, missing_tag_ids))
            return self._rows_to_restaurants(conn, rows[:limit], tags_by_id=tags_by_id)

    def get(self, restaurant_id: int) -> Restaurant | None:
        """用 ID 取得單一餐廳。"""

        with self.session() as conn:
            row = conn.execute(
                "SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)
            ).fetchone()
            if not row:
                return None
            return self._row_to_restaurant(row, tags=self._tags_for_conn(conn, int(row["id"])))

    def append_comment(
        self,
        *,
        restaurant_id: int,
        comment: str,
        created_by: str,
        source_message_id: int | None = None,
    ) -> Restaurant | None:
        """把評論文字追加到某間餐廳。

        如果原本 comments 只是「僅保存基本資料」這種佔位文字，
        追加第一則評論時會先把佔位文字拿掉。
        """

        restaurant = self.get(restaurant_id)
        if not restaurant:
            return None

        section = f"追加評論（{created_by}）：\n{comment.strip()}"
        base_comments = restaurant.comments.strip()
        if _is_basic_info_placeholder(base_comments):
            base_comments = ""
        comments = "\n\n".join(part for part in [base_comments, section] if part)
        with self.session() as conn:
            self._append_comment_row(
                conn,
                restaurant_id=restaurant_id,
                comment=comment,
                created_by=created_by,
                source_message_id=source_message_id,
            )
            conn.execute(
                "UPDATE restaurants SET comments = ? WHERE id = ?",
                (comments, restaurant_id),
            )
        return self.get(restaurant_id)

    def update_restaurant(
        self,
        *,
        restaurant_id: int,
        name: str,
        category: str,
        area: str | None,
        tabelog_url: str | None,
        google_maps_url: str | None,
        comments: str | None,
        keywords: Iterable[str],
        recommended_by: str | None = None,
        image_url: str | None = None,
        lunch_budget_text: str | None = None,
        lunch_budget_min: int | None = None,
        lunch_budget_max: int | None = None,
        dinner_budget_text: str | None = None,
        dinner_budget_min: int | None = None,
        dinner_budget_max: int | None = None,
        price_updated_at: str | None = None,
        business_hours_text: str | None = None,
        business_hours_updated_at: str | None = None,
        visit_status: str | object = _UNSET,
        latitude: float | None | object = _UNSET,
        longitude: float | None | object = _UNSET,
        business_hours_json: str | None | object = _UNSET,
        tabelog_status: str | object = _UNSET,
        tabelog_status_checked_at: str | None | object = _UNSET,
    ) -> Restaurant | None:
        """更新後台表單送來的餐廳資料。

        管理後台會直接編輯餐廳欄位，因此這裡集中處理空白清理與
        keywords_json 的 JSON 轉換，避免 admin_app.py 裡混入 SQL 細節。
        """

        tabelog_url = validate_url(tabelog_url)
        google_maps_url = validate_url(google_maps_url)
        image_url = validate_url(image_url, image=True)
        category = normalize_category(category)
        area = normalize_area(area)
        if (latitude is _UNSET) != (longitude is _UNSET):
            raise ValueError("latitude and longitude must be provided together")
        if latitude is not _UNSET:
            lat, lng = _normalize_coordinates(latitude, longitude)  # type: ignore[arg-type]
        clean_hours_text = (
            business_hours_text.strip()
            if business_hours_text and business_hours_text.strip()
            else None
        )
        clean_keywords = clean_keyword_list(keywords, name=name, category=category, area=area)
        set_clauses = [
            "name = ?",
            "category = ?",
            "area = ?",
            "tabelog_url = ?",
            "google_maps_url = ?",
            "image_url = ?",
            "comments = COALESCE(?, comments)",
            "keywords_json = ?",
            "recommended_by = ?",
            "lunch_budget_text = COALESCE(?, lunch_budget_text)",
            "lunch_budget_min = COALESCE(?, lunch_budget_min)",
            "lunch_budget_max = COALESCE(?, lunch_budget_max)",
            "dinner_budget_text = COALESCE(?, dinner_budget_text)",
            "dinner_budget_min = COALESCE(?, dinner_budget_min)",
            "dinner_budget_max = COALESCE(?, dinner_budget_max)",
            "price_updated_at = COALESCE(?, price_updated_at)",
            "business_hours_text = ?",
            "business_hours_updated_at = COALESCE(?, business_hours_updated_at)",
        ]
        params: list[object] = [
            name.strip(),
            category,
            area,
            tabelog_url.strip() if tabelog_url and tabelog_url.strip() else None,
            google_maps_url.strip() if google_maps_url and google_maps_url.strip() else None,
            image_url.strip() if image_url and image_url.strip() else None,
            comments,  # None preserves current notes; explicit text keeps its exact bytes.
            json.dumps(clean_keywords, ensure_ascii=False),
            recommended_by.strip() if recommended_by and recommended_by.strip() else None,
            lunch_budget_text.strip() if lunch_budget_text and lunch_budget_text.strip() else None,
            lunch_budget_min,
            lunch_budget_max,
            dinner_budget_text.strip() if dinner_budget_text and dinner_budget_text.strip() else None,
            dinner_budget_min,
            dinner_budget_max,
            price_updated_at,
            clean_hours_text,
            business_hours_updated_at,
        ]
        if visit_status is not _UNSET:
            set_clauses.append("visit_status = ?")
            params.append(normalize_visit_status(visit_status))  # type: ignore[arg-type]
        if latitude is not _UNSET:
            set_clauses.append("latitude = ?")
            set_clauses.append("longitude = ?")
            params.append(lat)
            params.append(lng)
        if business_hours_json is not _UNSET:
            set_clauses.append("business_hours_json = ?")
            params.append(
                business_hours_json.strip()
                if isinstance(business_hours_json, str) and business_hours_json.strip()
                else None
            )
        elif clean_hours_text is not None:
            set_clauses.append("business_hours_json = ?")
            params.append(serialize_business_hours(clean_hours_text))
        else:
            set_clauses.append(
                "business_hours_json = CASE "
                "WHEN business_hours_text IS NOT NULL AND trim(business_hours_text) != '' "
                "THEN NULL ELSE business_hours_json END"
            )
        if tabelog_status is not _UNSET:
            set_clauses.append("tabelog_status = ?")
            params.append(normalize_tabelog_status(tabelog_status))  # type: ignore[arg-type]
        if tabelog_status_checked_at is not _UNSET:
            set_clauses.append("tabelog_status_checked_at = ?")
            params.append(
                tabelog_status_checked_at.strip()
                if isinstance(tabelog_status_checked_at, str) and tabelog_status_checked_at.strip()
                else None
            )
        params.append(restaurant_id)
        with self.session() as conn:
            cur = conn.execute(
                f"UPDATE restaurants SET {', '.join(set_clauses)} WHERE id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            self._set_tags(conn, restaurant_id, clean_keywords)
        return self.get(restaurant_id)

    def import_restaurant(
        self,
        *,
        restaurant_id: int | None,
        name: str,
        category: str,
        area: str | None,
        tabelog_url: str | None,
        google_maps_url: str | None,
        comments: str,
        keywords: Iterable[str],
        created_by: str = "Google Sheet",
        recommended_by: str | None = None,
        image_url: str | None = None,
        lunch_budget_text: str | None = None,
        lunch_budget_min: int | None = None,
        lunch_budget_max: int | None = None,
        dinner_budget_text: str | None = None,
        dinner_budget_min: int | None = None,
        dinner_budget_max: int | None = None,
        price_updated_at: str | None = None,
        business_hours_text: str | None = None,
        business_hours_updated_at: str | None = None,
        visit_status: str | object = _UNSET,
        latitude: float | None | object = _UNSET,
        longitude: float | None | object = _UNSET,
        business_hours_json: str | None | object = _UNSET,
        tabelog_status: str | object = _UNSET,
        tabelog_status_checked_at: str | None | object = _UNSET,
    ) -> int:
        """從 Google Sheet 匯入一間餐廳。

        和 add_restaurant 不同，這個方法允許保留 Sheet 裡的 id。
        優先更新既有 id，其次更新同名同網址的餐廳，保留既有評論。
        只有兩者都不存在時，才用 Sheet 的 id（或自動編號）建立。
        這讓 Google Sheet 可以作為大量手動編輯後的回灌來源。
        """

        tabelog_url = validate_url(tabelog_url)
        google_maps_url = validate_url(google_maps_url)
        image_url = validate_url(image_url, image=True)
        category = normalize_category(category)
        area = normalize_area(area)
        if (latitude is _UNSET) != (longitude is _UNSET):
            raise ValueError("latitude and longitude must be provided together")
        lat: float | None = None
        lng: float | None = None
        if latitude is not _UNSET:
            lat, lng = _normalize_coordinates(latitude, longitude)  # type: ignore[arg-type]
        clean_hours_text = (
            business_hours_text.strip()
            if business_hours_text and business_hours_text.strip()
            else None
        )
        if business_hours_json is _UNSET:
            computed_hours_json = (
                serialize_business_hours(clean_hours_text) if clean_hours_text is not None else None
            )
        else:
            explicit_hours_json = (
                business_hours_json.strip()
                if isinstance(business_hours_json, str) and business_hours_json.strip()
                else None
            )
            computed_hours_json = (
                explicit_hours_json
                if explicit_hours_json is not None
                else (serialize_business_hours(clean_hours_text) if clean_hours_text is not None else None)
            )
        clean_keywords = clean_keyword_list(keywords, name=name, category=category, area=area)
        with self.session() as conn:
            existing = None
            if restaurant_id is not None:
                existing = conn.execute(
                    "SELECT id FROM restaurants WHERE id = ?", (restaurant_id,)
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT id FROM restaurants WHERE name = ? AND COALESCE(tabelog_url, '') = COALESCE(?, '')",
                    (name.strip(), tabelog_url),
                ).fetchone()
            if existing is not None:
                restaurant_id = int(existing["id"])
                set_clauses = [
                    "name = ?",
                    "category = ?",
                    "area = ?",
                    "tabelog_url = ?",
                    "google_maps_url = ?",
                    "image_url = ?",
                    "comments = ?",
                    "keywords_json = ?",
                    "recommended_by = COALESCE(?, recommended_by)",
                    "lunch_budget_text = ?",
                    "lunch_budget_min = ?",
                    "lunch_budget_max = ?",
                    "dinner_budget_text = ?",
                    "dinner_budget_min = ?",
                    "dinner_budget_max = ?",
                    "price_updated_at = ?",
                    "business_hours_text = COALESCE(?, business_hours_text)",
                    "business_hours_updated_at = COALESCE(?, business_hours_updated_at)",
                ]
                params: list[object] = [
                    name.strip(),
                    category,
                    area,
                    tabelog_url.strip() if tabelog_url and tabelog_url.strip() else None,
                    google_maps_url.strip() if google_maps_url and google_maps_url.strip() else None,
                    image_url.strip() if image_url and image_url.strip() else None,
                    comments.strip(),
                    json.dumps(clean_keywords, ensure_ascii=False),
                    recommended_by.strip() if recommended_by and recommended_by.strip() else None,
                    lunch_budget_text,
                    lunch_budget_min,
                    lunch_budget_max,
                    dinner_budget_text,
                    dinner_budget_min,
                    dinner_budget_max,
                    price_updated_at,
                    clean_hours_text,
                    business_hours_updated_at,
                ]
                if visit_status is not _UNSET:
                    set_clauses.append("visit_status = ?")
                    params.append(normalize_visit_status(visit_status))  # type: ignore[arg-type]
                if latitude is not _UNSET:
                    set_clauses.append("latitude = ?")
                    set_clauses.append("longitude = ?")
                    params.append(lat)
                    params.append(lng)
                if business_hours_json is not _UNSET:
                    set_clauses.append("business_hours_json = COALESCE(?, business_hours_json)")
                    params.append(computed_hours_json)
                elif clean_hours_text is not None:
                    set_clauses.append("business_hours_json = ?")
                    params.append(computed_hours_json)
                if tabelog_status is not _UNSET:
                    set_clauses.append("tabelog_status = ?")
                    params.append(normalize_tabelog_status(tabelog_status))  # type: ignore[arg-type]
                if tabelog_status_checked_at is not _UNSET:
                    set_clauses.append("tabelog_status_checked_at = COALESCE(?, tabelog_status_checked_at)")
                    params.append(
                        tabelog_status_checked_at.strip()
                        if isinstance(tabelog_status_checked_at, str) and tabelog_status_checked_at.strip()
                        else None
                    )
                params.append(restaurant_id)
                conn.execute(
                    f"UPDATE restaurants SET {', '.join(set_clauses)} WHERE id = ?",
                    params,
                )
                self._set_tags(conn, restaurant_id, clean_keywords)
                return restaurant_id

            cur = conn.execute(
                """
                INSERT INTO restaurants (
                    id, name, category, area, tabelog_url, google_maps_url, image_url, comments,
                    keywords_json, source_channel_id, source_message_id, created_by, recommended_by,
                    lunch_budget_text, lunch_budget_min, lunch_budget_max,
                    dinner_budget_text, dinner_budget_min, dinner_budget_max, price_updated_at,
                    business_hours_text, business_hours_updated_at,
                    visit_status, latitude, longitude, business_hours_json,
                    tabelog_status, tabelog_status_checked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    restaurant_id,
                    name.strip(),
                    category,
                    area,
                    tabelog_url.strip() if tabelog_url and tabelog_url.strip() else None,
                    google_maps_url.strip() if google_maps_url and google_maps_url.strip() else None,
                    image_url.strip() if image_url and image_url.strip() else None,
                    comments.strip(),
                    json.dumps(clean_keywords, ensure_ascii=False),
                    created_by,
                    recommended_by.strip() if recommended_by and recommended_by.strip() else None,
                    lunch_budget_text,
                    lunch_budget_min,
                    lunch_budget_max,
                    dinner_budget_text,
                    dinner_budget_min,
                    dinner_budget_max,
                    price_updated_at,
                    clean_hours_text,
                    business_hours_updated_at,
                    normalize_visit_status(visit_status) if visit_status is not _UNSET else "wishlist",  # type: ignore[arg-type]
                    lat,
                    lng,
                    computed_hours_json,
                    normalize_tabelog_status(tabelog_status) if tabelog_status is not _UNSET else "open",  # type: ignore[arg-type]
                    (
                        tabelog_status_checked_at.strip()
                        if tabelog_status_checked_at is not _UNSET
                        and isinstance(tabelog_status_checked_at, str)
                        and tabelog_status_checked_at.strip()
                        else None
                    ),
                ),
            )
            new_id = int(cur.lastrowid)
            self._set_tags(conn, new_id, clean_keywords)
            return new_id

    def update_price_info(
        self,
        *,
        restaurant_id: int,
        lunch_budget_text: str | None,
        lunch_budget_min: int | None,
        lunch_budget_max: int | None,
        dinner_budget_text: str | None,
        dinner_budget_min: int | None,
        dinner_budget_max: int | None,
        price_updated_at: str | None,
    ) -> Restaurant | None:
        """更新一間餐廳的食べログ價格資訊。"""

        with self.session() as conn:
            cur = conn.execute(
                """
                UPDATE restaurants
                SET lunch_budget_text = ?,
                    lunch_budget_min = ?,
                    lunch_budget_max = ?,
                    dinner_budget_text = ?,
                    dinner_budget_min = ?,
                    dinner_budget_max = ?,
                    price_updated_at = ?
                WHERE id = ?
                """,
                (
                    lunch_budget_text,
                    lunch_budget_min,
                    lunch_budget_max,
                    dinner_budget_text,
                    dinner_budget_min,
                    dinner_budget_max,
                    price_updated_at,
                    restaurant_id,
                ),
            )
            if cur.rowcount == 0:
                return None
        return self.get(restaurant_id)

    def restaurants_missing_prices(self, limit: int = 5) -> list[Restaurant]:
        """取得有食べログ URL、但還沒補價格的餐廳。"""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM restaurants
                WHERE tabelog_url IS NOT NULL
                  AND trim(tabelog_url) != ''
                  AND price_updated_at IS NULL
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return self._rows_to_restaurants(conn, rows)

    def update_business_hours(
        self,
        *,
        restaurant_id: int,
        business_hours_text: str | None,
        business_hours_updated_at: str | None,
    ) -> Restaurant | None:
        """更新一間餐廳的營業時間。"""

        clean_hours_text = (
            business_hours_text.strip()
            if business_hours_text and business_hours_text.strip()
            else None
        )
        hours_json = serialize_business_hours(clean_hours_text) if clean_hours_text else None
        with self.session() as conn:
            cur = conn.execute(
                """
                UPDATE restaurants
                SET business_hours_text = ?,
                    business_hours_updated_at = ?,
                    business_hours_json = ?
                WHERE id = ?
                """,
                (
                    clean_hours_text,
                    business_hours_updated_at,
                    hours_json,
                    restaurant_id,
                ),
            )
            if cur.rowcount == 0:
                return None
        return self.get(restaurant_id)

    def restaurants_missing_business_hours(self, limit: int = 5) -> list[Restaurant]:
        """取得有食べログ URL、但還沒補營業時間的餐廳。"""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM restaurants
                WHERE tabelog_url IS NOT NULL
                  AND trim(tabelog_url) != ''
                  AND business_hours_updated_at IS NULL
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return self._rows_to_restaurants(conn, rows)

    def restaurants_for_tabelog_patrol(self, limit: int = 10) -> list[Restaurant]:
        """取得有食べログ URL 的餐廳，優先巡檢最久未檢查的項目。"""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM restaurants
                WHERE tabelog_url IS NOT NULL
                  AND trim(tabelog_url) != ''
                ORDER BY COALESCE(tabelog_status_checked_at, '') ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return self._rows_to_restaurants(conn, rows)

    def update_image_url(self, restaurant_id: int, image_url: str | None) -> Restaurant | None:
        """只更新一間餐廳的圖片 URL。"""

        image_url = validate_url(image_url, image=True)
        with self.session() as conn:
            cur = conn.execute(
                "UPDATE restaurants SET image_url = ? WHERE id = ?",
                (image_url.strip() if image_url and image_url.strip() else None, restaurant_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get(restaurant_id)

    def delete_restaurant(self, restaurant_id: int) -> bool:
        """刪除一間餐廳。管理後台刪錯資料時會用到。"""

        with self.session() as conn:
            conn.execute("DELETE FROM restaurant_comments WHERE restaurant_id = ?", (restaurant_id,))
            conn.execute("DELETE FROM restaurant_tags WHERE restaurant_id = ?", (restaurant_id,))
            cur = conn.execute("DELETE FROM restaurants WHERE id = ?", (restaurant_id,))
            return cur.rowcount > 0

    def comments_for(self, restaurant_id: int) -> list[RestaurantComment]:
        """Return normalized comments for one restaurant."""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM restaurant_comments
                WHERE restaurant_id = ?
                ORDER BY created_at ASC, id ASC
                """,
                (restaurant_id,),
            ).fetchall()
        return [self._row_to_comment(row) for row in rows]

    def comments_for_many(
        self,
        restaurant_ids: Iterable[int],
    ) -> dict[int, list[RestaurantComment]]:
        """Return normalized comments for many restaurants keyed by restaurant_id."""

        unique_ids = list(dict.fromkeys(int(restaurant_id) for restaurant_id in restaurant_ids))
        if not unique_ids:
            return {}
        with self.session() as conn:
            return self._comments_for_many_conn(conn, unique_ids)

    def tags_for(self, restaurant_id: int) -> list[str]:
        """Return normalized tags for one restaurant."""

        with self.session() as conn:
            return self._tags_for_conn(conn, restaurant_id)

    def all_tags(self) -> list[str]:
        """Return every tag currently used by saved restaurants."""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT tag FROM restaurant_tags
                WHERE trim(tag) != ''
                ORDER BY tag
                """
            ).fetchall()
        return [str(row["tag"]) for row in rows]

    def areas(self) -> list[str]:
        """取得目前所有地區，用於後台篩選選單。"""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT area
                FROM restaurants
                WHERE area IS NOT NULL AND trim(area) != ''
                ORDER BY area
                """
            ).fetchall()
        return [str(row["area"]) for row in rows]

    def categories(self) -> list[str]:
        """取得目前所有分類，用於後台篩選選單。"""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT category
                FROM restaurants
                WHERE trim(category) != ''
                ORDER BY category
                """
            ).fetchall()
        return [str(row["category"]) for row in rows]

    def cleanup_comment_placeholders(self) -> int:
        """清理舊資料中殘留的 comments 佔位文字。"""

        with self.session() as conn:
            rows = conn.execute("SELECT id, comments FROM restaurants").fetchall()
            changed = 0
            for row in rows:
                comments = str(row["comments"] or "").strip()
                cleaned = _remove_basic_info_placeholder(comments)
                if cleaned != comments:
                    conn.execute(
                        "UPDATE restaurants SET comments = ? WHERE id = ?",
                        (cleaned, row["id"]),
                    )
                    changed += 1
            return changed

    def cleanup_area_categories(self) -> int:
        """Normalize existing area/category values in saved rows."""

        changed = 0
        with self.session() as conn:
            rows = conn.execute("SELECT id, name, category, area, keywords_json FROM restaurants").fetchall()
            for row in rows:
                category = normalize_category(row["category"])
                area = normalize_area(row["area"])
                if category == row["category"] and area == row["area"]:
                    continue
                try:
                    keywords = json.loads(row["keywords_json"] or "[]")
                except json.JSONDecodeError:
                    keywords = []
                clean_keywords = clean_keyword_list(
                    keywords,
                    name=row["name"],
                    category=category,
                    area=area,
                )
                conn.execute(
                    """
                    UPDATE restaurants
                    SET category = ?, area = ?, keywords_json = ?
                    WHERE id = ?
                    """,
                    (category, area, json.dumps(clean_keywords, ensure_ascii=False), row["id"]),
                )
                self._set_tags(conn, int(row["id"]), clean_keywords)
                changed += 1
        return changed

    def record_chat_memory(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        author_name: str,
        message_id: int,
        content: str,
        created_at: str,
    ) -> bool:
        """Save one user message for recommendation memory."""

        text = content.strip()
        if not text:
            return False
        with self.session() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO chat_memory_messages (
                    message_id, guild_id, channel_id, author_id, author_name, content, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    guild_id,
                    channel_id,
                    author_id,
                    author_name.strip() or str(author_id),
                    text,
                    created_at,
                ),
            )
            return cur.rowcount > 0

    def chat_memory_count(self, *, guild_id: int, channel_id: int) -> int:
        """Return short-term memory row count for one Discord channel."""

        with self.session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM chat_memory_messages
                WHERE guild_id = ? AND channel_id = ?
                """,
                (guild_id, channel_id),
            ).fetchone()
        return int(row["total"] if row else 0)

    def old_chat_memory_messages(
        self,
        *,
        guild_id: int,
        channel_id: int,
        keep_latest: int,
        limit: int,
    ) -> list[ChatMemoryMessage]:
        """Return older messages that can be summarized and deleted."""

        with self.session() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM chat_memory_messages
                WHERE guild_id = ?
                  AND channel_id = ?
                  AND message_id NOT IN (
                    SELECT message_id
                    FROM chat_memory_messages
                    WHERE guild_id = ? AND channel_id = ?
                    ORDER BY created_at DESC, message_id DESC
                    LIMIT ?
                  )
                ORDER BY created_at ASC, message_id ASC
                LIMIT ?
                """,
                (guild_id, channel_id, guild_id, channel_id, keep_latest, limit),
            ).fetchall()
        return [self._row_to_chat_memory_message(row) for row in rows]

    def delete_chat_memory_messages(self, message_ids: Iterable[int]) -> int:
        """Delete raw chat memory rows after they have been summarized."""

        ids = [int(message_id) for message_id in message_ids]
        if not ids:
            return 0
        with self.session() as conn:
            cur = conn.executemany(
                "DELETE FROM chat_memory_messages WHERE message_id = ?",
                [(message_id,) for message_id in ids],
            )
            return cur.rowcount if cur.rowcount is not None else 0

    def chat_memory_summary(self, *, guild_id: int, channel_id: int) -> str:
        """Return the long-term summary for one Discord channel."""

        with self.session() as conn:
            row = conn.execute(
                """
                SELECT summary
                FROM chat_memory_summaries
                WHERE guild_id = ? AND channel_id = ?
                """,
                (guild_id, channel_id),
            ).fetchone()
        return str(row["summary"] or "") if row else ""

    def upsert_chat_memory_summary(
        self,
        *,
        guild_id: int,
        channel_id: int,
        summary: str,
    ) -> None:
        """Save or replace the long-term chat memory summary."""

        with self.session() as conn:
            conn.execute(
                """
                INSERT INTO chat_memory_summaries (guild_id, channel_id, summary, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    summary = excluded.summary,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, channel_id, summary.strip()),
            )

    def chat_memory_context(
        self,
        *,
        guild_id: int,
        channel_id: int,
        recent_limit: int = 30,
    ) -> str:
        """Build compact memory text for recommendation prompts."""

        with self.session() as conn:
            summary_row = conn.execute(
                """
                SELECT summary
                FROM chat_memory_summaries
                WHERE guild_id = ? AND channel_id = ?
                """,
                (guild_id, channel_id),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT *
                FROM chat_memory_messages
                WHERE guild_id = ? AND channel_id = ?
                ORDER BY created_at DESC, message_id DESC
                LIMIT ?
                """,
                (guild_id, channel_id, recent_limit),
            ).fetchall()

        parts: list[str] = []
        if summary_row and str(summary_row["summary"] or "").strip():
            parts.append(f"長期聊天偏好摘要：{str(summary_row['summary']).strip()}")
        recent = [
            f"{row['author_name']}: {str(row['content']).strip()}"
            for row in reversed(rows)
            if str(row["content"] or "").strip()
        ]
        if recent:
            parts.append("最近聊天：\n" + "\n".join(recent))
        return "\n\n".join(parts).strip()

    def all(self) -> list[Restaurant]:
        """取得全部餐廳，最新建立的排前面。"""

        with self.session() as conn:
            rows = conn.execute(
                "SELECT * FROM restaurants ORDER BY created_at DESC"
            ).fetchall()
            return self._rows_to_restaurants(conn, rows)

    def _rows_to_restaurants(
        self,
        conn: sqlite3.Connection,
        rows: list[sqlite3.Row],
        *,
        tags_by_id: dict[int, list[str]] | None = None,
    ) -> list[Restaurant]:
        if not rows:
            return []
        if tags_by_id is None:
            tags_by_id = self._tags_for_many_conn(conn, (int(row["id"]) for row in rows))
        return [
            self._row_to_restaurant(row, tags=tags_by_id.get(int(row["id"]), []))
            for row in rows
        ]

    def _row_to_restaurant(
        self,
        row: sqlite3.Row,
        *,
        tags: list[str] | None = None,
    ) -> Restaurant:
        """把 SQLite row 轉成 Restaurant dataclass。"""

        if tags is None:
            with self.session() as conn:
                tags = self._tags_for_conn(conn, int(row["id"]))
        return Restaurant(
            id=int(row["id"]),
            name=row["name"],
            category=row["category"],
            area=row["area"],
            tabelog_url=row["tabelog_url"],
            google_maps_url=row["google_maps_url"],
            image_url=row["image_url"],
            comments=row["comments"],
            keywords=json.loads(row["keywords_json"]),
            tags=list(tags),
            source_channel_id=int(row["source_channel_id"]),
            source_message_id=row["source_message_id"],
            created_by=row["created_by"],
            recommended_by=row["recommended_by"],
            created_at=row["created_at"],
            lunch_budget_text=row["lunch_budget_text"],
            lunch_budget_min=row["lunch_budget_min"],
            lunch_budget_max=row["lunch_budget_max"],
            dinner_budget_text=row["dinner_budget_text"],
            dinner_budget_min=row["dinner_budget_min"],
            dinner_budget_max=row["dinner_budget_max"],
            price_updated_at=row["price_updated_at"],
            business_hours_text=row["business_hours_text"],
            business_hours_updated_at=row["business_hours_updated_at"],
            visit_status=normalize_visit_status(row["visit_status"]),
            latitude=row["latitude"],
            longitude=row["longitude"],
            business_hours_json=row["business_hours_json"],
            tabelog_status=normalize_tabelog_status(row["tabelog_status"]),
            tabelog_status_checked_at=row["tabelog_status_checked_at"],
            google_place_id=row["google_place_id"] if "google_place_id" in row.keys() else None,
        )

    @staticmethod
    def _row_to_comment(row: sqlite3.Row) -> RestaurantComment:
        """Convert a SQLite comment row into a dataclass."""

        return RestaurantComment(
            id=int(row["id"]),
            restaurant_id=int(row["restaurant_id"]),
            comment=row["comment"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            source_message_id=row["source_message_id"],
        )

    @staticmethod
    def _row_to_chat_memory_message(row: sqlite3.Row) -> ChatMemoryMessage:
        """Convert a SQLite chat memory row into a dataclass."""

        return ChatMemoryMessage(
            message_id=int(row["message_id"]),
            guild_id=int(row["guild_id"]),
            channel_id=int(row["channel_id"]),
            author_id=int(row["author_id"]),
            author_name=str(row["author_name"]),
            content=str(row["content"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _tags_for_conn(conn: sqlite3.Connection, restaurant_id: int) -> list[str]:
        """Read tags with an existing connection."""

        rows = conn.execute(
            """
            SELECT tag FROM restaurant_tags
            WHERE restaurant_id = ?
            ORDER BY tag
            """,
            (restaurant_id,),
        ).fetchall()
        return [str(row["tag"]) for row in rows]

    @staticmethod
    def _tags_for_many_conn(
        conn: sqlite3.Connection,
        restaurant_ids: Iterable[int],
    ) -> dict[int, list[str]]:
        unique_ids = list(dict.fromkeys(int(restaurant_id) for restaurant_id in restaurant_ids))
        tags_by_id: dict[int, list[str]] = {restaurant_id: [] for restaurant_id in unique_ids}
        if not unique_ids:
            return tags_by_id
        for start in range(0, len(unique_ids), _SQLITE_IN_CHUNK_SIZE):
            chunk = unique_ids[start : start + _SQLITE_IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT restaurant_id, tag FROM restaurant_tags
                WHERE restaurant_id IN ({placeholders})
                ORDER BY tag
                """,
                chunk,
            ).fetchall()
            for row in rows:
                tags_by_id[int(row["restaurant_id"])].append(str(row["tag"]))
        return tags_by_id

    @classmethod
    def _comments_for_many_conn(
        cls,
        conn: sqlite3.Connection,
        restaurant_ids: Iterable[int],
    ) -> dict[int, list[RestaurantComment]]:
        unique_ids = list(dict.fromkeys(int(restaurant_id) for restaurant_id in restaurant_ids))
        comments_by_id: dict[int, list[RestaurantComment]] = {
            restaurant_id: [] for restaurant_id in unique_ids
        }
        if not unique_ids:
            return comments_by_id
        for start in range(0, len(unique_ids), _SQLITE_IN_CHUNK_SIZE):
            chunk = unique_ids[start : start + _SQLITE_IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT * FROM restaurant_comments
                WHERE restaurant_id IN ({placeholders})
                ORDER BY created_at ASC, id ASC
                """,
                chunk,
            ).fetchall()
            for row in rows:
                comments_by_id[int(row["restaurant_id"])].append(cls._row_to_comment(row))
        return comments_by_id

    def _normalized_restaurant_text(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        tags: list[str] | None = None,
        comments: list[RestaurantComment] | None = None,
    ) -> str:
        """Build the full searchable text for normalized Python-side search."""

        restaurant_id = int(row["id"])
        if tags is None:
            tags = self._tags_for_conn(conn, restaurant_id)
        if comments is None:
            comment_texts = [
                str(comment["comment"] or "")
                for comment in conn.execute(
                    """
                    SELECT comment FROM restaurant_comments
                    WHERE restaurant_id = ?
                    """,
                    (restaurant_id,),
                ).fetchall()
            ]
        else:
            comment_texts = [str(comment.comment or "") for comment in comments]
        return normalize_search_text(
            " ".join(
                str(part or "")
                for part in [
                    row["name"],
                    row["category"],
                    row["area"],
                    row["comments"],
                    row["keywords_json"],
                    " ".join(tags),
                    " ".join(comment_texts),
                ]
            )
        )


def _is_basic_info_placeholder(comments: str) -> bool:
    """判斷 comments 是否只是沒有評論時的佔位文字。"""

    return comments in {
        "僅保存了基本餐廳資訊，無評論內容。",
        "僅保存了基本餐廳資訊，無評論內容",
    }


def _remove_basic_info_placeholder(comments: str) -> str:
    """從 comments 開頭移除舊版佔位文字。"""

    lines = comments.splitlines()
    while lines and _is_basic_info_placeholder(lines[0].strip()):
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip()


def normalize_restaurant_row(row: sqlite3.Row) -> str:
    """把餐廳 row 的可搜尋欄位合併並正規化。"""

    return normalize_search_text(
        " ".join(
            str(part or "")
            for part in [
                row["name"],
                row["category"],
                row["area"],
                row["comments"],
                row["keywords_json"],
            ]
        )
    )


def normalize_search_text(text: str) -> str:
    """把搜尋文字正規化。

    NFKC：把半形片假名等字元轉成標準形式。
    casefold：比 lower 更適合做跨語言大小寫正規化。
    katakana_to_hiragana：把片假名轉平假名，提升日文搜尋命中率。
    """

    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(katakana_to_hiragana(char) for char in normalized)


def _clean_place_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if is_valid_google_place_id(cleaned) else None


def _normalize_identity_name(name: str | None) -> str:
    return re.sub(r"\s+", "", normalize_search_text(str(name or "")))


def _normalize_identity_area(area: str | None) -> str:
    canonical = normalize_station_area(area)
    return re.sub(r"\s+", "", normalize_search_text(canonical or ""))


def _normalize_comment_for_dedup(text: str | None) -> str:
    cleaned = _remove_basic_info_placeholder(str(text or "").strip())
    return re.sub(r"\s+", " ", normalize_search_text(cleaned)).strip()


def _comment_already_recorded(
    incoming_comment: str,
    existing_legacy_comments: str,
    existing_rows: list[RestaurantComment],
) -> bool:
    incoming_key = _normalize_comment_for_dedup(incoming_comment)
    if not incoming_key:
        return True
    for item in existing_rows:
        if _normalize_comment_for_dedup(item.comment) == incoming_key:
            return True
    if _normalize_comment_for_dedup(existing_legacy_comments) == incoming_key:
        return True
    for block in re.split(r"\n{2,}", existing_legacy_comments or ""):
        stripped = re.sub(r"^追加評論（[^\r\n]*）：\s*", "", block.strip())
        if _normalize_comment_for_dedup(stripped) == incoming_key:
            return True
    return False


def _is_rich_google_maps_url(url: str | None) -> bool:
    if not url:
        return False
    lowered = url.lower()
    return bool(
        extract_google_place_id(url)
        or "cid=" in lowered
        or "!3d" in lowered
        or "/maps/place/" in lowered
    )


def _should_upgrade_google_maps_url(existing: str | None, incoming: str) -> bool:
    if not existing or not existing.strip():
        return True
    if existing.strip() == incoming.strip():
        return False
    return not _is_rich_google_maps_url(existing) and _is_rich_google_maps_url(incoming)


STATION_WALK_SUFFIX_RE = re.compile(
    r"(?:[（(][^）)]*徒歩[^）)]*[）)])?"
    r"(?:[東西南北中央改札]*口)?"
    r"(?:から|より)?"
    r"(?:徒歩|歩)\s*\d+(?:\s*[-~～〜]\s*\d+)?\s*分(?:程度|ほど)?$"
)


def normalize_station_area(area: str | None) -> str | None:
    """Normalize station/walking-minute strings like '五反田駅徒歩4分' -> '五反田'."""

    if not area:
        return None
    text = unicodedata.normalize("NFKC", str(area)).strip()
    if not text:
        return None
    compact = re.sub(r"\s+", "", text)
    compact = STATION_WALK_SUFFIX_RE.sub("", compact).strip()
    compact = re.sub(r"[（(][^）)]*徒歩[^）)]*[）)]", "", compact).strip()
    compact = re.sub(r"(?:[東西南北中央改札]+口)$", "", compact).strip()
    compact = re.sub(r"^JR(?=[\u3040-\u30ff\u4e00-\u9fff])", "", compact, flags=re.I).strip()
    if compact.endswith("駅") and compact != "東京駅" and len(compact) > 1:
        compact = compact[:-1]
    return normalize_area(compact or text)


def normalize_area(area: str | None) -> str | None:
    """Collapse long addresses into consistent station/neighborhood names."""

    if not area:
        return None
    text = unicodedata.normalize("NFKC", str(area)).strip()
    if not text:
        return None
    text = re.sub(r"\s+", "", text)
    aliases = [
        ("外神田", "秋葉原"),
        ("秋葉原", "秋葉原"),
        ("神保町", "神保町"),
        ("神田", "神田"),
        ("神谷町", "神谷町"),
        ("淡路町", "淡路町"),
        ("御茶ノ水", "御茶ノ水"),
        ("小川町", "小川町"),
        ("東京駅", "東京駅"),
        ("丸の内", "丸の内"),
        ("銀座", "銀座"),
        ("築地", "築地"),
        ("東銀座", "東銀座"),
        ("新宿三丁目", "新宿三丁目"),
        ("西武新宿", "西武新宿"),
        ("新大久保", "新大久保"),
        ("大久保", "大久保"),
        ("高田馬場", "高田馬場"),
        ("歌舞伎町", "新宿"),
        ("新宿", "新宿"),
        ("渋谷", "渋谷"),
        ("神泉", "神泉"),
        ("道玄坂", "渋谷"),
        ("代官山", "代官山"),
        ("恵比寿", "恵比寿"),
        ("原宿", "原宿"),
        ("表参道", "表参道"),
        ("池袋", "池袋"),
        ("東池袋", "東池袋"),
        ("西池袋", "池袋"),
        ("巣鴨", "巣鴨"),
        ("駒込", "駒込"),
        ("六本木", "六本木"),
        ("赤坂", "赤坂"),
        ("上野", "上野"),
        ("御徒町", "御徒町"),
        ("浅草", "浅草"),
        ("押上", "押上"),
        ("中野", "中野"),
        ("高円寺", "高円寺"),
        ("阿佐ヶ谷", "阿佐ヶ谷"),
        ("荻窪", "荻窪"),
        ("吉祥寺", "吉祥寺"),
        ("京王堀之内", "京王堀之内"),
        ("八王子", "八王子"),
        ("立川", "立川"),
        ("府中", "府中"),
        ("十条", "十条"),
        ("芦花公園", "芦花公園"),
        ("緑が丘", "緑が丘"),
        ("肥後橋", "肥後橋"),
        ("竹田", "竹田"),
        ("登戸", "登戸"),
        ("稲田堤", "稲田堤"),
        ("西川口", "西川口"),
        ("大宮", "大宮"),
        ("横浜", "横浜"),
        ("上星川", "上星川"),
    ]
    for needle, canonical in aliases:
        if needle in text:
            return canonical

    # Strip common Japanese address prefixes while keeping the local part.
    text = re.sub(r"^(東京都|神奈川県|埼玉県|千葉県)", "", text)
    city_only = re.fullmatch(r"(.+?市)", text)
    if city_only:
        return city_only.group(1).removesuffix("市")
    text = re.sub(r"^(.*?市)", "", text)
    text = re.sub(r"^(.*?[区町村])", "", text)
    return text or area.strip()


def normalize_category(category: str | None) -> str:
    """Collapse detailed food categories into cleaner filter groups."""

    text = unicodedata.normalize("NFKC", str(category or "")).strip()
    if not text:
        return "未分類"
    normalized = normalize_search_text(text)
    groups = [
        ("ラーメン", ["ラーメン", "拉麵", "拉面", "つけ麺", "沾麵", "沾面", "油そば", "まぜそば", "担々麺", "擔擔麺"]),
        ("肉料理", ["焼肉", "燒肉", "烧肉", "焼鳥", "ステーキ", "ホルモン", "肉"]),
        ("中華料理", ["中華", "台湾", "台灣", "飲茶", "点心", "點心", "餃子"]),
        ("日本料理", ["日本料理", "和食", "寿司", "おにぎり", "飯糰", "饭团", "そば", "うどん", "とんかつ", "豬排", "猪排", "カツ", "かつ", "かき氷", "刨冰"]),
        ("韓国料理", ["韓国"]),
        ("イタリアン", ["イタリア", "パスタ", "ピザ"]),
        ("カフェ・スイーツ", ["カフェ", "喫茶", "スイーツ", "ケーキ", "パン", "デザート"]),
        ("居酒屋・バー", ["居酒屋", "バー", "バル"]),
        ("カレー", ["カレー"]),
        ("朝食", ["早餐", "朝食"]),
    ]
    for canonical, values in groups:
        if any(normalize_search_text(value) in normalized for value in values):
            return canonical
    return text


def clean_keyword_list(
    keywords: Iterable[str],
    *,
    name: str | None = None,
    category: str | None = None,
    area: str | None = None,
) -> list[str]:
    """整理關鍵字，移除重複與被地區/分類涵蓋的項目。

    例如 area 是「市ヶ谷」，keywords 裡又有「市ヶ谷」時只保留一次。
    也會處理 カツ / かつ 這種日文正規化後相同的重複。
    """

    raw_parts: list[str] = []
    for value in [category, area, *keywords]:
        if not value:
            continue
        for part in str(value).replace("、", ",").replace("\n", ",").split(","):
            text = part.strip()
            if text:
                raw_parts.append(text)

    if name:
        normalized_area = normalize_search_text(area or "")
        for part in str(name).replace("、", ",").replace("\n", ",").split(","):
            text = part.strip()
            if not text:
                continue
            normalized_text = normalize_search_text(text)
            if normalized_area and normalized_text == normalized_area:
                continue
            raw_parts.append(text)

    cleaned: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        key = normalize_search_text(part)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(part)
    return cleaned


def katakana_to_hiragana(char: str) -> str:
    """單一字元的片假名轉平假名。"""

    code = ord(char)
    if 0x30A1 <= code <= 0x30F6:
        return chr(code - 0x60)
    return char
