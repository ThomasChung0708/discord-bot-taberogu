from __future__ import annotations

"""餐廳資訊抽取模組。

bot.py 會把 Discord 訊息整理成 MessageSnippet，交給這個模組。
這個模組再做三件事：
1. 從文字中找食べログ網址
2. 如果有食べログ網址，嘗試抓頁面標題補足店名
3. 呼叫 OpenAI，把訊息整理成結構化餐廳資料
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
import html
import json
import math
import os
from pathlib import Path
import re
import uuid
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from openai import OpenAI

from openai_util import create_chat_completion
from url_utils import sanitize_url


BASE_DIR = Path(__file__).resolve().parent
TABELOG_RE = re.compile(r"https?://(?:[a-z0-9-]+\.)?tabelog\.com/[^\s)>]+", re.I)
GOOGLE_MAPS_RE = re.compile(
    r"https?://(?:(?:www\.)?google\.[^\s)>/?#]+/maps[/?#][^\s)>]+|maps\.google\.[^\s)>/?#]+/[?][^\s)>]+|maps\.google\.[^\s)>/?#]+/maps[^\s)>]*|(?:maps\.app\.goo\.gl|goo\.gl/maps)/[^\s)>]+)",
    re.I,
)
INSTAGRAM_POST_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/(?:(?!(?:accounts|explore|stories)/)[A-Za-z0-9._-]+/)?(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?(?:\?[^\s<>()]*)?",
    re.I,
)
INSTAGRAM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
    "Accept-Language": "zh-TW,ja;q=0.9,en;q=0.8",
}
INSTAGRAM_LOGIN_TITLE_RE = re.compile(
    r"^(?:(?:登入|login|log\s*in)\s*[•·・|–—-]\s*)?instagram(?:\s*[•·・|–—-]\s*(?:登入|login|log\s*in))?$",
    re.I,
)
INSTAGRAM_LOGIN_BOILERPLATE_RE = re.compile(
    r"^(?:"
    r"see\s+instagram\s+photos\s+and\s+videos(?:\s+from\b.*)?"
    r"|welcome\s+back\s+to\s+instagram\b.*"
    r"|create\s+an\s+account\s+or\s+log\s*in\s+to\s+instagram\b.*"
    r"|歡迎回到\s*instagram.*"
    r"|建立帳號或登入\s*instagram.*"
    r")$",
    re.I,
)
INSTAGRAM_STATS_WRAPPER_RE = re.compile(
    r"^.+?\s+-\s+(?P<author>[^:\n]+?)(?:\s+on\s+|\s*於\s*)[^:\n]+?\s*[:：]\s*(?P<quoted>[\"\u201c\u300c].*)$",
    re.S,
)
INSTAGRAM_TITLE_WRAPPER_RE = re.compile(
    r"^(?P<author>.+?)(?:\s+on\s+|\s*在\s*)Instagram(?:[^:：\n]*?)\s*[:：]\s*(?P<quoted>[\"\u201c\u300c].*)$",
    re.S | re.I,
)
INSTAGRAM_GENERIC_QUOTED_RE = re.compile(
    r"^[^:\n]{1,120}[:：]\s*(?P<quoted>[\"\u201c\u300c].*)$",
    re.S,
)
VALID_POST_KINDS = frozenset(
    {"single_restaurant", "non_restaurant", "multi_restaurant", "unidentifiable"}
)
BOGUS_RESTAURANT_NAMES = frozenset(
    {
        "instagram",
        "登入 • instagram",
        "login • instagram",
        "log in • instagram",
        "instagram • 登入",
        "登入",
        "login",
        "log in",
    }
)
URL_IN_TEXT_RE = re.compile(r"<?https?://[^\s<>()]+>?", re.I)
SHORT_GOOGLE_MAPS_HOSTS = frozenset({"maps.app.goo.gl", "goo.gl", "g.co"})
GOOGLE_MAPS_PIN_RE = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
GOOGLE_MAPS_VIEWPORT_RE = re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
COORD_PAIR_RE = re.compile(
    r"^(?:loc:)?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)(?:\s*\(.*\))?$",
    re.I,
)
JSONLD_SCRIPT_TYPE_RE = re.compile(r"^application/ld\+json\b", re.I)
TABELOG_NON_RESTAURANT_PATHS = (
    "/rstlst/",
    "/help/",
    "/sitemap/",
    "/login/",
    "/rvwr/",
    "/support/",
    "/terms/",
)
TABELOG_STATUS_SELECTORS = (
    ".rstinfo-table__name",
    ".rst-status",
    ".rstinfo-table__notice",
    ".rstinfo-notice",
    ".rdheader-rstname",
    ".rstinfo-badge",
    ".rst-status-badge",
    ".rstheader-notice",
    ".rdheader-notice",
    "h1",
)
TABELOG_NOTICE_RELOCATION_SELECTORS = (
    ".rstinfo-table__notice",
    ".rstinfo-notice",
    ".rst-status",
    ".rdheader-notice",
    ".rstheader-notice",
    ".rstinfo-badge",
    ".rst-status-badge",
    ".rst-relocated",
)
TABELOG_HEADER_RELOCATION_SELECTORS = (
    ".rdheader-subinfo",
    ".rdheader-rstname",
    ".rstinfo-table__name",
    "header",
)
TABELOG_RESTAURANT_PATH_RE = re.compile(r"/[A-Z]\d{4,}/[A-Z]\d{6,}/\d+/?")
CLOSED_NOTICE_PHRASES = (
    "閉店しました",
    "閉店しています",
    "閉店いたしました",
    "閉店しております",
    "閉店となりました",
)
RELOCATED_NOTICE_PHRASES = (
    "移転しました",
    "移転しています",
    "移転いたしました",
    "移転前",
    "移転先",
)
TABELOG_RESTAURANT_JSONLD_TYPES = frozenset(
    {
        "restaurant",
        "foodestablishment",
        "cafeorcoffeeshop",
        "barorpub",
        "bakery",
        "fastfoodrestaurant",
        "icecreamshop",
        "localbusiness",
    }
)
TABELOG_HEADERS = {
    "User-Agent": "Mozilla/5.0 restaurant-memory-bot/0.1",
    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
}
DISCORD_IMAGE_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
CACHEABLE_IMAGE_EXACT_HOSTS = frozenset(
    {
        "cdn.discordapp.com",
        "media.discordapp.net",
        "images-ext-1.discordapp.net",
        "images-ext-2.discordapp.net",
    }
)
CACHEABLE_IMAGE_HOST_SUFFIXES = (
    "cdninstagram.com",
    "fbcdn.net",
    "public.blob.vercel-storage.com",
    "storage.googleapis.com",
    "discordapp.net",
)
NON_IMAGE_DOCUMENT_EXTENSIONS = (
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".txt",
    ".csv",
    ".zip",
    ".rar",
    ".mp4",
    ".mov",
    ".webm",
    ".mp3",
    ".wav",
)
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


@dataclass(frozen=True)
class MessageSnippet:
    """送進 AI 前的簡化版 Discord 訊息。"""

    author: str
    content: str
    attachment_urls: list[str]


@dataclass(frozen=True)
class ExtractionResult:
    """AI 抽取後回傳給 bot.py 的餐廳資料。"""

    name: str | None
    category: str
    area: str | None
    tabelog_url: str | None
    google_maps_url: str | None
    image_url: str | None
    comments: str
    keywords: list[str]
    reason: str
    lunch_budget_text: str | None = None
    lunch_budget_min: int | None = None
    lunch_budget_max: int | None = None
    dinner_budget_text: str | None = None
    dinner_budget_min: int | None = None
    dinner_budget_max: int | None = None
    price_updated_at: str | None = None
    business_hours_text: str | None = None
    business_hours_updated_at: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    tabelog_status: str = "open"
    post_kind: str = "single_restaurant"
    visit_status: str = "wishlist"


@dataclass(frozen=True)
class InstagramPostInfo:
    """Instagram 公開貼文頁面的 OpenGraph 中繼資料。"""

    url: str
    caption: str | None = None
    author_hint: str | None = None
    image_url: str | None = None
    login_walled: bool = False


@dataclass(frozen=True)
class PriceInfo:
    """食べログ頁面抓到的價格資訊。"""

    lunch_budget_text: str | None = None
    lunch_budget_min: int | None = None
    lunch_budget_max: int | None = None
    dinner_budget_text: str | None = None
    dinner_budget_min: int | None = None
    dinner_budget_max: int | None = None
    price_updated_at: str | None = None


@dataclass(frozen=True)
class BusinessHoursInfo:
    """食べログ頁面抓到的營業時間資訊。"""

    business_hours_text: str | None = None
    business_hours_updated_at: str | None = None


@dataclass(frozen=True)
class TabelogStatusResult:
    """Tabelog 店家營業狀態檢查結果。"""

    status: str
    badge_text: str | None = None
    relocated_url: str | None = None


@dataclass(frozen=True)
class GooglePlaceDetails:
    """Google Places API (New) 查詢到的座標、地圖連結、營業狀態、營業時間與價格帶。"""

    latitude: float | None = None
    longitude: float | None = None
    google_maps_url: str | None = None
    business_hours_text: str | None = None
    business_status: str | None = None
    price_text: str | None = None
    price_min: int | None = None
    price_max: int | None = None


def find_tabelog_url(text: str) -> str | None:
    """用正規表示式找出第一個食べログ網址。"""

    match = TABELOG_RE.search(text)
    return match.group(0) if match else None


def find_google_maps_url(text: str) -> str | None:
    """用正規表示式找出第一個 Google Maps 網址。"""

    match = GOOGLE_MAPS_RE.search(text)
    return match.group(0) if match else None


def find_instagram_url(text: str) -> str | None:
    """找出第一個具體的 Instagram 貼文/Reels/TV 網址，排除個人檔案與登入頁。"""

    match = INSTAGRAM_POST_RE.search(text)
    return match.group(0) if match else None


def _meta_content(soup: BeautifulSoup, **attrs: str) -> str | None:
    tag = soup.find("meta", attrs=attrs)
    if tag and tag.get("content"):
        text = html.unescape(str(tag["content"])).strip()
        return text or None
    return None


def _strip_instagram_outer_quotes(quoted: str) -> str | None:
    text = quoted.strip()
    if not text:
        return None
    quote_pairs = {'"': '"', "\u201c": "\u201d", "\u300c": "\u300d"}
    opener = text[0]
    closer = quote_pairs.get(opener)
    if not closer:
        return None
    inner = text[1:]
    inner = re.sub(rf"{re.escape(closer)}\.?\s*$", "", inner)
    if opener == "\u201c":
        inner = re.sub(r'"\.?\s*$', "", inner)
    cleaned = inner.strip()
    return cleaned or None


def _parse_instagram_meta_text(text: str | None) -> tuple[str | None, str | None]:
    if not text:
        return None, None
    unescaped = html.unescape(str(text)).strip()
    if not unescaped:
        return None, None
    for pattern in (INSTAGRAM_STATS_WRAPPER_RE, INSTAGRAM_TITLE_WRAPPER_RE):
        match = pattern.match(unescaped)
        if match:
            caption = _strip_instagram_outer_quotes(match.group("quoted"))
            author = match.group("author").strip() or None
            return caption, author
    match = INSTAGRAM_GENERIC_QUOTED_RE.match(unescaped)
    if match:
        return _strip_instagram_outer_quotes(match.group("quoted")), None
    return None, None


def fetch_instagram_post_info(url: str | None, *, timeout: int = 8) -> InstagramPostInfo | None:
    """抓取 Instagram 公開貼文的 OpenGraph 標題、內文與預覽圖。"""

    if not url or not find_instagram_url(url):
        return None
    safe_url = sanitize_url(url)
    if not safe_url:
        return None
    try:
        resp = requests.get(
            safe_url,
            timeout=timeout,
            headers=INSTAGRAM_HEADERS,
            allow_redirects=True,
        )
        resp.raise_for_status()
    except requests.RequestException:
        return None

    final_url = str(getattr(resp, "url", None) or safe_url)
    if "/accounts/login" in urlparse(final_url).path.lower():
        return InstagramPostInfo(url=safe_url, caption=None, login_walled=True)

    soup = BeautifulSoup(getattr(resp, "text", "") or "", "html.parser")
    og_title = _meta_content(soup, property="og:title")
    og_desc = _meta_content(soup, property="og:description")
    meta_desc = _meta_content(soup, name="description")
    og_image = _meta_content(soup, property="og:image")
    page_title = html.unescape(soup.title.string).strip() if soup.title and soup.title.string else None

    parsed_candidates = [
        _parse_instagram_meta_text(og_desc),
        _parse_instagram_meta_text(meta_desc),
        _parse_instagram_meta_text(og_title),
    ]
    captions = [caption for caption, _ in parsed_candidates if caption]
    authors = [author for _, author in parsed_candidates if author]
    caption = max(captions, key=len) if captions else None
    author_hint = authors[0] if authors else None

    title_for_gate = (og_title or page_title or "").strip()
    if not caption or is_instagram_login_title(title_for_gate):
        return InstagramPostInfo(url=safe_url, caption=None, login_walled=True)

    image_url = sanitize_url(og_image, image=True) if og_image else None
    return InstagramPostInfo(
        url=safe_url,
        caption=caption,
        author_hint=author_hint,
        image_url=image_url,
        login_walled=False,
    )


def _fetch_tabelog_soup(url: str | None, *, timeout: int = 6) -> BeautifulSoup | None:
    if not url:
        return None
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers=TABELOG_HEADERS,
        )
        resp.raise_for_status()
    except requests.RequestException:
        return None
    return BeautifulSoup(resp.text, "html.parser")


def _parse_tabelog_title_from_soup(soup: BeautifulSoup) -> str | None:
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        return str(og_title["content"]).strip()
    if soup.title and soup.title.string:
        return soup.title.string.strip()
    return None


def _parse_tabelog_image_url_from_soup(soup: BeautifulSoup) -> str | None:
    for selector in (
        {"property": "og:image"},
        {"name": "twitter:image"},
    ):
        image = soup.find("meta", selector)
        if image and image.get("content"):
            return str(image["content"]).strip()
    return None


def _parse_tabelog_price_info_from_soup(soup: BeautifulSoup) -> PriceInfo:
    page_text = soup.get_text("\n", strip=True)
    dinner_text = find_price_near_label(page_text, ["夜", "ディナー", "Dinner"])
    lunch_text = find_price_near_label(page_text, ["昼", "ランチ", "Lunch"])

    if not dinner_text or not lunch_text:
        prices = PRICE_RE.findall(page_text)
        if prices:
            dinner_text = dinner_text or prices[0]
        if len(prices) > 1:
            lunch_text = lunch_text or prices[1]

    lunch_min, lunch_max = parse_budget_range(lunch_text)
    dinner_min, dinner_max = parse_budget_range(dinner_text)
    updated_at = None
    if lunch_text or dinner_text:
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return PriceInfo(
        lunch_budget_text=lunch_text,
        lunch_budget_min=lunch_min,
        lunch_budget_max=lunch_max,
        dinner_budget_text=dinner_text,
        dinner_budget_min=dinner_min,
        dinner_budget_max=dinner_max,
        price_updated_at=updated_at,
    )


def _parse_tabelog_business_hours_from_soup(soup: BeautifulSoup) -> BusinessHoursInfo:
    hours_text = find_business_hours_in_tables(soup) or find_business_hours_in_text(
        soup.get_text("\n", strip=True)
    )
    if not hours_text:
        return BusinessHoursInfo()
    return BusinessHoursInfo(
        business_hours_text=normalize_business_hours_text(hours_text),
        business_hours_updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def _validate_coordinates(lat: object, lng: object) -> tuple[float, float] | None:
    if isinstance(lat, bool) or isinstance(lng, bool):
        return None
    if not isinstance(lat, (int, float, str)) or not isinstance(lng, (int, float, str)):
        return None
    try:
        lat_val = float(lat)
        lng_val = float(lng)
    except ValueError:
        return None
    if not (math.isfinite(lat_val) and math.isfinite(lng_val)):
        return None
    if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lng_val <= 180.0):
        return None
    if lat_val == 0.0 and lng_val == 0.0:
        return None
    lat_r = round(lat_val, 6)
    lng_r = round(lng_val, 6)
    lat_r = 0.0 if lat_r == 0.0 else lat_r
    lng_r = 0.0 if lng_r == 0.0 else lng_r
    if lat_r == 0.0 and lng_r == 0.0:
        return None
    return (lat_r, lng_r)


def _parse_coord_pair_text(value: str | None) -> tuple[float, float] | None:
    if not value:
        return None
    match = COORD_PAIR_RE.match(value.strip())
    if not match:
        return None
    return _validate_coordinates(match.group(1), match.group(2))


def extract_coordinates_from_google_maps_url(url: str | None) -> tuple[float, float] | None:
    if not url or not isinstance(url, str):
        return None
    raw_url = url.strip()
    if not raw_url:
        return None

    unquoted_url = unquote(raw_url)
    candidates = (raw_url, unquoted_url) if unquoted_url != raw_url else (raw_url,)

    for text in candidates:
        for match in GOOGLE_MAPS_PIN_RE.finditer(text):
            coords = _validate_coordinates(match.group(1), match.group(2))
            if coords is not None:
                return coords

    for text in candidates:
        for match in GOOGLE_MAPS_VIEWPORT_RE.finditer(text):
            coords = _validate_coordinates(match.group(1), match.group(2))
            if coords is not None:
                return coords

    parsed = urlparse(raw_url)
    query = parse_qs(parsed.query)
    for key in ("q", "ll", "center", "destination", "query"):
        for value in query.get(key, ()):
            coords = _parse_coord_pair_text(value)
            if coords is not None:
                return coords
    return None


def _extract_geo_from_jsonld(node: object) -> tuple[float, float] | None:
    if isinstance(node, list):
        for item in node:
            coords = _extract_geo_from_jsonld(item)
            if coords is not None:
                return coords
        return None
    if not isinstance(node, dict):
        return None

    geo = node.get("geo")
    if geo is not None:
        coords = _extract_geo_from_jsonld(geo)
        if coords is not None:
            return coords

    if "latitude" in node and "longitude" in node:
        coords = _validate_coordinates(node.get("latitude"), node.get("longitude"))
        if coords is not None:
            return coords

    graph = node.get("@graph")
    if isinstance(graph, list):
        return _extract_geo_from_jsonld(graph)
    return None


def _extract_coordinates_from_map_url(url: str | None) -> tuple[float, float] | None:
    if not url or not isinstance(url, str):
        return None
    raw_url = url.strip()
    if not raw_url:
        return None

    parsed = urlparse(raw_url)
    query = parse_qs(parsed.query)
    for marker_val in query.get("markers", ()):
        for segment in reversed(marker_val.split("|")):
            coords = _parse_coord_pair_text(segment)
            if coords is not None:
                return coords

    for key in ("center", "ll", "q", "destination"):
        for value in query.get(key, ()):
            coords = _parse_coord_pair_text(value)
            if coords is not None:
                return coords

    return extract_coordinates_from_google_maps_url(raw_url)


def _iter_jsonld_payloads(soup: BeautifulSoup) -> list[object]:
    payloads: list[object] = []
    for script in soup.find_all("script", attrs={"type": JSONLD_SCRIPT_TYPE_RE}):
        raw_json = script.string or script.get_text()
        if not raw_json or not raw_json.strip():
            continue
        try:
            payloads.append(json.loads(raw_json))
        except (json.JSONDecodeError, TypeError):
            continue
    return payloads


def _find_canonical_href(soup: BeautifulSoup) -> str | None:
    canonical = soup.find(
        "link",
        rel=lambda value: bool(
            value and "canonical" in (value if isinstance(value, list) else str(value).split())
        ),
    )
    if canonical and canonical.get("href"):
        return str(canonical["href"]).strip() or None
    return None


def _parse_tabelog_coordinates_from_soup(soup: BeautifulSoup) -> tuple[float, float] | None:
    for payload in _iter_jsonld_payloads(soup):
        coords = _extract_geo_from_jsonld(payload)
        if coords is not None:
            return coords

    for lat_key, lng_key in (
        ("place:location:latitude", "place:location:longitude"),
        ("og:latitude", "og:longitude"),
    ):
        lat_meta = soup.find("meta", attrs={"property": lat_key}) or soup.find("meta", attrs={"name": lat_key})
        lng_meta = soup.find("meta", attrs={"property": lng_key}) or soup.find("meta", attrs={"name": lng_key})
        if lat_meta and lng_meta:
            coords = _validate_coordinates(lat_meta.get("content"), lng_meta.get("content"))
            if coords is not None:
                return coords

    for lat_attr, lng_attr in (("data-lat", "data-lng"), ("data-latitude", "data-longitude")):
        for tag in soup.find_all(attrs={lat_attr: True, lng_attr: True}):
            coords = _validate_coordinates(tag.get(lat_attr), tag.get(lng_attr))
            if coords is not None:
                return coords

    for img in soup.find_all("img"):
        for attr in ("src", "data-original", "data-src"):
            value = img.get(attr)
            if isinstance(value, str):
                coords = _extract_coordinates_from_map_url(value)
                if coords is not None:
                    return coords

    for iframe in soup.find_all("iframe", src=True):
        coords = _extract_coordinates_from_map_url(str(iframe["src"]))
        if coords is not None:
            return coords

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"])
        lowered = href.lower()
        if any(token in lowered for token in ("staticmap", "google.", "maps.", "center=", "markers=", "!3d", "@")):
            coords = _extract_coordinates_from_map_url(href)
            if coords is not None:
                return coords

    return None


def _is_tabelog_url(url: str | None) -> bool:
    safe = sanitize_url(url)
    if not safe:
        return False
    hostname = (urlparse(safe).hostname or "").lower()
    return hostname == "tabelog.com" or hostname.endswith(".tabelog.com")


def _normalize_tabelog_identity_path(url: str | None) -> str | None:
    if not _is_tabelog_url(url):
        return None
    assert url is not None
    path = urlparse(url.strip()).path.rstrip("/")
    return path or None


def _is_candidate_relocation_url(
    candidate: str,
    self_paths: set[str],
    *,
    require_restaurant_path: bool = False,
) -> str | None:
    joined = urljoin("https://tabelog.com/", candidate.strip())
    safe = sanitize_url(joined)
    if not safe or not _is_tabelog_url(safe):
        return None
    parsed = urlparse(safe)
    path_lower = parsed.path.lower()
    if not parsed.path or parsed.path == "/":
        return None
    if any(skip in path_lower for skip in TABELOG_NON_RESTAURANT_PATHS):
        return None
    if require_restaurant_path and not TABELOG_RESTAURANT_PATH_RE.search(parsed.path):
        return None
    normalized_path = parsed.path.rstrip("/")
    for self_path in self_paths:
        if normalized_path == self_path or normalized_path.startswith(f"{self_path}/"):
            return None
    return safe


def _pick_relocation_link(anchors: list, self_paths: set[str], *, require_restaurant_path: bool = False) -> str | None:
    fallback: str | None = None
    for anchor in anchors:
        href = str(anchor["href"])
        exact = _is_candidate_relocation_url(href, self_paths, require_restaurant_path=True)
        if exact:
            return exact
        if not require_restaurant_path and fallback is None:
            fallback = _is_candidate_relocation_url(href, self_paths, require_restaurant_path=False)
    return fallback


def _find_relocated_tabelog_url(soup: BeautifulSoup, source_url: str | None = None) -> str | None:
    self_paths: set[str] = set()
    og_url = soup.find("meta", property="og:url")
    og_url_href = str(og_url["content"]) if og_url and og_url.get("content") else None
    for url in (source_url, _find_canonical_href(soup), og_url_href):
        path = _normalize_tabelog_identity_path(url)
        if path:
            self_paths.add(path)

    notice_anchors = []
    for selector in TABELOG_NOTICE_RELOCATION_SELECTORS:
        for container in soup.select(selector):
            notice_anchors.extend(container.find_all("a", href=True))
    found = _pick_relocation_link(notice_anchors, self_paths)
    if found:
        return found

    relocation_text_anchors = []
    for anchor in soup.find_all("a", href=True):
        anchor_text = anchor.get_text(" ", strip=True)
        parent_text = anchor.parent.get_text(" ", strip=True) if anchor.parent else ""
        if "移転" in anchor_text or "移転" in parent_text or "新店舗" in anchor_text or "新店舗" in parent_text:
            relocation_text_anchors.append(anchor)
    found = _pick_relocation_link(relocation_text_anchors, self_paths)
    if found:
        return found

    header_anchors = []
    for selector in TABELOG_HEADER_RELOCATION_SELECTORS:
        for container in soup.select(selector):
            header_anchors.extend(container.find_all("a", href=True))
    return _pick_relocation_link(header_anchors, self_paths, require_restaurant_path=True)


def _has_restaurant_jsonld(soup: BeautifulSoup) -> bool:
    def check_node(node: object) -> bool:
        if isinstance(node, list):
            return any(check_node(item) for item in node)
        if not isinstance(node, dict):
            return False
        node_type = node.get("@type")
        types = node_type if isinstance(node_type, list) else [node_type]
        for item in types:
            if isinstance(item, str) and item.lower() in TABELOG_RESTAURANT_JSONLD_TYPES:
                return True
        graph = node.get("@graph")
        return isinstance(graph, list) and check_node(graph)

    return any(check_node(payload) for payload in _iter_jsonld_payloads(soup))


def _parse_tabelog_status_from_soup(
    soup: BeautifulSoup,
    *,
    source_url: str | None = None,
) -> TabelogStatusResult:
    title_text = soup.title.get_text(" ", strip=True) if soup.title else ""
    og_title_tag = soup.find("meta", property="og:title")
    og_title_text = str(og_title_tag["content"]).strip() if og_title_tag and og_title_tag.get("content") else ""

    status_texts: list[str] = []
    badge_only_texts: list[str] = []
    strict_status_badge_texts: list[str] = []
    for text in (title_text, og_title_text):
        if text:
            status_texts.append(text)

    for selector in TABELOG_STATUS_SELECTORS:
        for element in soup.select(selector):
            text = element.get_text(" ", strip=True)
            if text:
                status_texts.append(text)
                if selector in {".rst-status", ".rstinfo-badge", ".rst-status-badge"}:
                    strict_status_badge_texts.append(text)
                    badge_only_texts.append(text)
                elif selector in {".rstinfo-table__notice", ".rstinfo-notice", ".rstheader-notice", ".rdheader-notice"}:
                    badge_only_texts.append(text)

    combined_status = "\n".join(status_texts)

    is_relocated = "【移転】" in combined_status or any(
        text == "移転"
        or (
            "移転オープン" not in text
            and any(phrase in text for phrase in RELOCATED_NOTICE_PHRASES)
        )
        for text in badge_only_texts
    )
    if is_relocated:
        relocated_url = _find_relocated_tabelog_url(soup, source_url=source_url)
        return TabelogStatusResult(status="relocated", badge_text="移転", relocated_url=relocated_url)

    is_closed = (
        "【閉店】" in combined_status
        or any("閉店" in text for text in strict_status_badge_texts)
        or any(
            text in {"閉店", "閉店済", "閉店済み"}
            or any(phrase in text for phrase in CLOSED_NOTICE_PHRASES)
            for text in badge_only_texts
        )
    )
    if is_closed:
        return TabelogStatusResult(status="closed", badge_text="閉店")

    if "【掲載保留】" in combined_status or "掲載保留" in combined_status:
        return TabelogStatusResult(status="paused", badge_text="掲載保留")

    has_rstinfo_markup = bool(soup.select(".rstinfo-table, .rstinfo-table__name, .rdheader-rstname, .rstinfo-table__notice"))
    og_site_tag = soup.find("meta", property="og:site_name")
    og_site_text = str(og_site_tag["content"]).strip() if og_site_tag and og_site_tag.get("content") else ""
    canonical_href = _find_canonical_href(soup) or ""
    has_tabelog_identity = (
        "食べログ" in title_text
        or "tabelog" in title_text.lower()
        or "食べログ" in og_title_text
        or "tabelog" in og_title_text.lower()
        or "食べログ" in og_site_text
        or "tabelog" in og_site_text.lower()
        or _is_tabelog_url(canonical_href)
    )
    has_og_restaurant_title = bool(og_title_text and re.search(r"[（(][^）)/]+/[^）)]+[）)]", og_title_text))

    if has_rstinfo_markup or has_tabelog_identity or has_og_restaurant_title or _has_restaurant_jsonld(soup):
        return TabelogStatusResult(status="open")

    return TabelogStatusResult(status="unknown")


def check_tabelog_status(url: str | None, timeout: int = 8) -> TabelogStatusResult:
    """檢查食べログ店家頁目前是否營業中、閉店、移転或掲載保留。"""

    if not _is_tabelog_url(url):
        return TabelogStatusResult(status="unknown")
    assert url is not None
    safe_url = url.strip()
    try:
        resp = requests.get(
            safe_url,
            headers=TABELOG_HEADERS,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return TabelogStatusResult(status="unknown", badge_text=type(exc).__name__)

    status_code = getattr(resp, "status_code", None)
    if status_code == 404:
        return TabelogStatusResult(status="closed", badge_text="HTTP 404")
    if status_code != 200:
        badge = f"HTTP {status_code}" if status_code is not None else "HTTP error"
        return TabelogStatusResult(status="unknown", badge_text=badge)

    html = getattr(resp, "text", "") or ""
    if not html.strip():
        return TabelogStatusResult(status="unknown")
    soup = BeautifulSoup(html, "html.parser")
    return _parse_tabelog_status_from_soup(soup, source_url=safe_url)


def fetch_tabelog_coordinates(url: str | None) -> tuple[float, float] | None:
    """從食べログ店家頁抓經緯度座標。"""

    soup = _fetch_tabelog_soup(url, timeout=6)
    return _parse_tabelog_coordinates_from_soup(soup) if soup is not None else None


def fetch_tabelog_title(url: str | None) -> str | None:
    """讀取食べログ頁面標題。

    這不是必要步驟；如果網路失敗或網站擋住請求，就回傳 None。
    bot 仍會把原本 Discord 訊息交給 AI 判斷。
    """

    soup = _fetch_tabelog_soup(url, timeout=3)
    return _parse_tabelog_title_from_soup(soup) if soup is not None else None


TABELOG_TITLE_STATUS_PREFIXES: tuple[tuple[str, str], ...] = (
    ("【移転】", "relocated"),
    ("【閉店】", "closed"),
    ("【掲載保留】", "paused"),
)
TABELOG_PREVIEW_TITLE_RE = re.compile(
    r"^(?P<name>.+?)\s*[（(](?P<inside>[^）)/]+/[^）)]+)[）)](?:\s*-\s*食べログ)?\s*$"
)


def _strip_tabelog_title_status_prefix(text: str | None) -> tuple[str, str | None]:
    cleaned = (text or "").strip()
    inferred_status: str | None = None
    while cleaned:
        matched = False
        for prefix, status in TABELOG_TITLE_STATUS_PREFIXES:
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
                if inferred_status is None:
                    inferred_status = status
                matched = True
                break
        if not matched:
            break
    return cleaned, inferred_status


def parse_tabelog_title(title: str | None) -> tuple[str | None, str | None, str | None]:
    """Return restaurant name, area, and category from a Tabelog page title."""

    if not title:
        return None, None, None

    cleaned = re.sub(r"\s*-\s*食べログ\s*$", "", title).strip()
    cleaned, _ = _strip_tabelog_title_status_prefix(cleaned)
    if not cleaned:
        return None, None, None

    match = re.match(r"^(?P<name>.+?)\s*[（(](?P<inside>[^）)]+)[）)]\s*$", cleaned)
    if not match:
        match = re.match(r"^(?P<name>.+?)\s*[（(](?P<inside>[^）)]+)[）)]", cleaned)
    if not match:
        return cleaned or None, None, None

    name = match.group("name").strip() or None
    inside = match.group("inside").strip()
    area = None
    category = None
    if "/" in inside:
        area_part, category_part = inside.split("/", 1)
        area = area_part.strip() or None
        category = category_part.split("/", 1)[0].strip() or None
    else:
        area = inside or None
    return name, area, category


def _find_tabelog_preview_title_in_text(text: str) -> str | None:
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or URL_IN_TEXT_RE.search(line) or line.startswith("■"):
            continue
        if not TABELOG_PREVIEW_TITLE_RE.match(line):
            continue
        name, area, category = parse_tabelog_title(line)
        if name and area and category and not _is_bogus_restaurant_name(name):
            return line
    return None


def fetch_tabelog_image_url(url: str | None) -> str | None:
    """Best-effort fetch of the restaurant preview image from Tabelog."""

    soup = _fetch_tabelog_soup(url, timeout=5)
    return _parse_tabelog_image_url_from_soup(soup) if soup is not None else None


def fetch_tabelog_price_info(url: str | None) -> PriceInfo:
    """從食べログ店家頁抓午餐/晚餐預算。

    食べログ頁面可能改版或擋請求，所以這個函式採取 best effort：
    找不到價格就回傳空 PriceInfo，不讓保存餐廳失敗。
    """

    soup = _fetch_tabelog_soup(url, timeout=6)
    return _parse_tabelog_price_info_from_soup(soup) if soup is not None else PriceInfo()


def fetch_tabelog_business_hours(url: str | None) -> BusinessHoursInfo:
    """從食べログ店家頁抓營業時間。

    食べログ頁面結構不保證固定，所以這裡先找表格裡的「営業時間」，
    找不到再用頁面文字附近的行數當備援。失敗時回傳空值，不影響保存餐廳。
    """

    soup = _fetch_tabelog_soup(url, timeout=6)
    return _parse_tabelog_business_hours_from_soup(soup) if soup is not None else BusinessHoursInfo()


_ORIG_FETCH_TABELOG_TITLE = fetch_tabelog_title
_ORIG_FETCH_TABELOG_IMAGE_URL = fetch_tabelog_image_url
_ORIG_FETCH_TABELOG_PRICE_INFO = fetch_tabelog_price_info
_ORIG_FETCH_TABELOG_BUSINESS_HOURS = fetch_tabelog_business_hours
_ORIG_FETCH_TABELOG_COORDINATES = fetch_tabelog_coordinates


def find_business_hours_in_tables(soup: BeautifulSoup) -> str | None:
    """從食べログ常見的店鋪資訊表格抓「営業時間」欄位。"""

    for row in soup.find_all("tr"):
        header = row.find(["th", "dt"])
        if not header:
            continue
        header_text = header.get_text(" ", strip=True)
        if "営業時間" not in header_text:
            continue
        cells = row.find_all(["td", "dd"])
        if not cells:
            continue
        value = cells[0].get_text("\n", strip=True)
        if value:
            return value

    for label in soup.find_all(string=re.compile("営業時間")):
        parent = label.parent
        if not parent:
            continue
        row = parent.find_parent("tr")
        if row:
            cells = row.find_all(["td", "dd"])
            if cells:
                value = cells[0].get_text("\n", strip=True)
                if value:
                    return value
    return None


def find_business_hours_in_text(text: str) -> str | None:
    """用頁面文字備援搜尋營業時間。"""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    stop_words = {"定休日", "予算", "席", "個室", "貸切", "駐車場", "メニュー", "口コミ"}
    for index, line in enumerate(lines):
        if "営業時間" not in line:
            continue
        collected: list[str] = []
        for candidate in lines[index + 1 : index + 10]:
            if any(word in candidate for word in stop_words):
                break
            collected.append(candidate)
        if collected:
            return "\n".join(collected)
    return None


def normalize_business_hours_text(text: str) -> str:
    """整理營業時間文字，避免把整頁內容塞進 DB。"""

    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    cleaned = [line for line in lines if line and line not in {"営業時間"}]
    return "\n".join(cleaned)[:800]


PRICE_RE = re.compile(
    r"[￥¥]\s*[\d,]+\s*未満|[￥¥]\s*[\d,]+(?:\s*[～〜-]\s*[￥¥]?\s*[\d,]+)?|[～〜]\s*[￥¥]\s*[\d,]+"
)


def find_price_near_label(text: str, labels: list[str]) -> str | None:
    """在頁面文字中找靠近指定標籤的價格。"""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if not any(label in line for label in labels):
            continue
        window = "\n".join(lines[index : index + 8])
        match = PRICE_RE.search(window)
        if match:
            return normalize_price_text(match.group(0))
    return None


def _parse_tabelog_price_info_from_text(text: str) -> PriceInfo:
    if not text or "予算" not in text:
        return PriceInfo()
    segments = [segment.strip() for segment in re.split(r"[\r\n■]+", text) if segment.strip()]
    dinner_text: str | None = None
    lunch_text: str | None = None
    for segment in segments:
        if "予算" not in segment:
            continue
        for part in re.split(r"(?=予算\s*[（(])", segment):
            part = part.strip()
            if not part or "予算" not in part:
                continue
            match = PRICE_RE.search(part)
            if not match:
                continue
            price = normalize_price_text(match.group(0))
            if not dinner_text and any(label in part for label in ("夜", "ディナー", "Dinner")):
                dinner_text = price
            elif not lunch_text and any(label in part for label in ("昼", "ランチ", "Lunch")):
                lunch_text = price

    lunch_min, lunch_max = parse_budget_range(lunch_text)
    dinner_min, dinner_max = parse_budget_range(dinner_text)
    updated_at = (
        datetime.now(timezone.utc).isoformat(timespec="seconds")
        if (lunch_text or dinner_text)
        else None
    )
    return PriceInfo(
        lunch_budget_text=lunch_text,
        lunch_budget_min=lunch_min,
        lunch_budget_max=lunch_max,
        dinner_budget_text=dinner_text,
        dinner_budget_min=dinner_min,
        dinner_budget_max=dinner_max,
        price_updated_at=updated_at,
    )


def parse_budget_range(text: str | None) -> tuple[int | None, int | None]:
    """把 '￥1,000～￥1,999' 解析成 (1000, 1999)，'～￥999' 解析成 (0, 999)。"""

    if not text:
        return None, None
    numbers = [int(value.replace(",", "")) for value in re.findall(r"\d[\d,]*", text)]
    if "未満" in text and numbers:
        return 0, numbers[0] - 1
    if len(numbers) >= 2:
        return numbers[0], numbers[1]
    if len(numbers) == 1:
        if text.lstrip().startswith(("～", "〜")):
            return 0, numbers[0]
        return numbers[0], None
    return None, None


def normalize_price_text(text: str) -> str:
    """統一價格文字格式。"""

    return re.sub(r"\s+", "", text).replace("〜", "～")


def _fetch_short_google_maps_final_url(url: str, *, timeout: int = 8) -> str | None:
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            headers=TABELOG_HEADERS,
        )
    except requests.RequestException:
        return None
    status_code = getattr(resp, "status_code", 200)
    if isinstance(status_code, int) and status_code >= 400:
        return None
    final_url = getattr(resp, "url", None) or url
    return str(final_url)


GOOGLE_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
GOOGLE_MAPS_HOST_RE = re.compile(r"^(?:(?:www|maps)\.)?google(?:\.[a-z]{2,3}){1,2}$", re.I)


def extract_google_place_id(url: str | None) -> str | None:
    """Extract and validate query_place_id or place_id from a Google Maps URL."""

    if not url or not isinstance(url, str):
        return None
    raw_url = url.strip()
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not GOOGLE_MAPS_HOST_RE.fullmatch(host):
        return None
    query = parse_qs(parsed.query)
    for key in ("query_place_id", "place_id"):
        for raw in query.get(key, ()):
            candidate = raw.strip()
            if GOOGLE_PLACE_ID_RE.fullmatch(candidate):
                return candidate
    return None


def extract_google_maps_query(url: str | None) -> str | None:
    """Extract a non-coordinate q=/query= search string from a Google Maps URL."""

    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url.strip())
    query = parse_qs(parsed.query)
    for key in ("query", "q"):
        for raw in query.get(key, ()):
            cleaned = cleanup_place_name(raw)
            if cleaned and _parse_coord_pair_text(cleaned) is None:
                return cleaned
    return None


def fetch_google_maps_coordinates(
    url: str | None,
    timeout: int = 8,
) -> tuple[float, float] | None:
    """Resolve explicit coordinates from a Google Maps URL, following short links when needed.

    Only explicit coordinates in the URL (!3d!4d, @lat,lng, or coordinate query params)
    are accepted; Google Maps HTML (e.g. og:image staticmap defaults) is never scraped.
    """

    coords = extract_coordinates_from_google_maps_url(url)
    if coords is not None:
        return coords
    safe_url = sanitize_url(url)
    if not safe_url or not _is_short_google_maps_url(safe_url):
        return None
    final_url = _fetch_short_google_maps_final_url(safe_url, timeout=timeout)
    if not final_url:
        return None
    return extract_coordinates_from_google_maps_url(final_url)


def geocode_place_coordinates(
    query: str | None,
    *,
    api_key: str | None = None,
    timeout: int = 8,
) -> tuple[float, float] | None:
    """Geocode a place query via Google Places Essentials (places.location), falling back to Geocoding API."""

    resolved_key = (os.getenv("GOOGLE_MAPS_SERVER_API_KEY", "") if api_key is None else api_key).strip()
    cleaned_query = re.sub(r"\s+", " ", str(query or "")).strip()
    if not resolved_key or not cleaned_query:
        return None

    try:
        resp = requests.post(
            "https://places.googleapis.com/v1/places:searchText",
            headers={
                "X-Goog-Api-Key": resolved_key,
                "X-Goog-FieldMask": "places.location",
                "Content-Type": "application/json",
            },
            json={
                "textQuery": cleaned_query,
                "regionCode": "JP",
                "languageCode": "ja",
            },
            timeout=timeout,
        )
        status_code = getattr(resp, "status_code", 200)
        if not (isinstance(status_code, int) and status_code >= 400):
            payload = resp.json()
            if isinstance(payload, dict):
                for place in payload.get("places") or ():
                    if not isinstance(place, dict):
                        continue
                    loc = place.get("location")
                    if isinstance(loc, dict):
                        coords = _validate_coordinates(loc.get("latitude"), loc.get("longitude"))
                        if coords is not None:
                            return coords
    except (requests.RequestException, ValueError, TypeError):
        pass

    try:
        resp = requests.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={
                "address": cleaned_query,
                "region": "jp",
                "language": "ja",
                "key": resolved_key,
            },
            timeout=timeout,
        )
        status_code = getattr(resp, "status_code", 200)
        if isinstance(status_code, int) and status_code >= 400:
            return None
        payload = resp.json()
        if isinstance(payload, dict):
            for result in payload.get("results") or ():
                if not isinstance(result, dict):
                    continue
                geometry = result.get("geometry")
                loc = geometry.get("location") if isinstance(geometry, dict) else None
                if isinstance(loc, dict):
                    coords = _validate_coordinates(loc.get("lat"), loc.get("lng"))
                    if coords is not None:
                        return coords
    except (requests.RequestException, ValueError, TypeError):
        return None
    return None


GOOGLE_PLACES_FULL_FIELD_MASK = (
    "places.location,places.googleMapsUri,places.businessStatus,"
    "places.regularOpeningHours.weekdayDescriptions,places.priceRange"
)
GOOGLE_PLACES_DETAILS_FIELD_MASK = (
    "places.location,places.googleMapsUri,places.regularOpeningHours.weekdayDescriptions"
)
GOOGLE_PLACES_BASIC_FIELD_MASK = "places.location,places.googleMapsUri"
GOOGLE_PLACE_ID_FULL_FIELD_MASK = (
    "location,googleMapsUri,businessStatus,"
    "regularOpeningHours.weekdayDescriptions,priceRange"
)
GOOGLE_PLACE_ID_DETAILS_FIELD_MASK = (
    "location,googleMapsUri,regularOpeningHours.weekdayDescriptions"
)
GOOGLE_PLACE_ID_BASIC_FIELD_MASK = "location,googleMapsUri"
GOOGLE_BUSINESS_STATUS_MAP = {
    "OPERATIONAL": "open",
    "CLOSED_PERMANENTLY": "closed",
    "CLOSED_TEMPORARILY": "paused",
}


def _parse_google_jpy_units(money: object) -> int | None:
    if not isinstance(money, dict):
        return None
    if str(money.get("currencyCode") or "").strip().upper() != "JPY":
        return None
    units = money.get("units")
    if isinstance(units, bool) or units is None:
        return None
    if isinstance(units, int):
        return units if units >= 0 else None
    if isinstance(units, str):
        cleaned = units.strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _parse_google_price_range(price_range: object) -> tuple[str | None, int | None, int | None]:
    if not isinstance(price_range, dict):
        return None, None, None
    start = _parse_google_jpy_units(price_range.get("startPrice"))
    end = _parse_google_jpy_units(price_range.get("endPrice"))
    if start is not None and end is not None:
        if end < start:
            return None, None, None
        return f"￥{start:,}～￥{end:,}", start, end
    if end is not None:
        return f"～￥{end:,}", 0, end
    if start is not None:
        return f"￥{start:,}～", start, None
    return None, None, None


def _parse_google_place_object(place: object) -> GooglePlaceDetails | None:
    if not isinstance(place, dict):
        return None
    loc = place.get("location")
    coords = (
        _validate_coordinates(loc.get("latitude"), loc.get("longitude"))
        if isinstance(loc, dict)
        else None
    )
    raw_uri = place.get("googleMapsUri")
    maps_url = sanitize_url(raw_uri) if isinstance(raw_uri, str) else None
    hours_obj = place.get("regularOpeningHours")
    weekday_descriptions = (
        hours_obj.get("weekdayDescriptions") if isinstance(hours_obj, dict) else None
    )
    hours_text: str | None = None
    if isinstance(weekday_descriptions, list):
        lines = [
            str(item).strip()
            for item in weekday_descriptions
            if isinstance(item, str) and item.strip()
        ]
        if lines:
            normalized = normalize_business_hours_text("\n".join(lines))
            hours_text = normalized or None
    raw_status = place.get("businessStatus")
    business_status = (
        GOOGLE_BUSINESS_STATUS_MAP.get(raw_status.strip().upper())
        if isinstance(raw_status, str)
        else None
    )
    price_text, price_min, price_max = _parse_google_price_range(place.get("priceRange"))
    if coords is not None or maps_url or hours_text or business_status or price_text:
        return GooglePlaceDetails(
            latitude=coords[0] if coords is not None else None,
            longitude=coords[1] if coords is not None else None,
            google_maps_url=maps_url,
            business_hours_text=hours_text,
            business_status=business_status,
            price_text=price_text,
            price_min=price_min,
            price_max=price_max,
        )
    return None


def _parse_google_place_details_payload(payload: object) -> GooglePlaceDetails | None:
    if not isinstance(payload, dict):
        return None
    for place in payload.get("places") or ():
        details = _parse_google_place_object(place)
        if details is not None:
            return details
    return None


def fetch_google_place_details_by_id(
    place_id: str | None,
    *,
    api_key: str | None = None,
    timeout: int = 8,
) -> GooglePlaceDetails | None:
    """Query Google Places Place Details (New) by place_id with progressive field-mask fallback."""

    resolved_key = (os.getenv("GOOGLE_MAPS_SERVER_API_KEY", "") if api_key is None else api_key).strip()
    clean_place_id = str(place_id or "").strip()
    if not resolved_key or not GOOGLE_PLACE_ID_RE.fullmatch(clean_place_id):
        return None

    for field_mask in (
        GOOGLE_PLACE_ID_FULL_FIELD_MASK,
        GOOGLE_PLACE_ID_DETAILS_FIELD_MASK,
        GOOGLE_PLACE_ID_BASIC_FIELD_MASK,
    ):
        try:
            resp = requests.get(
                f"https://places.googleapis.com/v1/places/{clean_place_id}",
                params={"languageCode": "ja", "regionCode": "JP"},
                headers={
                    "X-Goog-Api-Key": resolved_key,
                    "X-Goog-FieldMask": field_mask,
                },
                timeout=timeout,
            )
            status_code = getattr(resp, "status_code", 200)
            if isinstance(status_code, int) and status_code >= 400:
                continue
            return _parse_google_place_object(resp.json())
        except (requests.RequestException, ValueError, TypeError):
            break
    return None


def fetch_google_place_details(
    query: str | None,
    *,
    api_key: str | None = None,
    timeout: int = 8,
) -> GooglePlaceDetails | None:
    """Query Google Places Text Search (New) for coordinates, Maps URI, status, opening hours, and price."""

    resolved_key = (os.getenv("GOOGLE_MAPS_SERVER_API_KEY", "") if api_key is None else api_key).strip()
    cleaned_query = re.sub(r"\s+", " ", str(query or "")).strip()
    if not resolved_key or not cleaned_query:
        return None

    details: GooglePlaceDetails | None = None
    for field_mask in (
        GOOGLE_PLACES_FULL_FIELD_MASK,
        GOOGLE_PLACES_DETAILS_FIELD_MASK,
        GOOGLE_PLACES_BASIC_FIELD_MASK,
    ):
        try:
            resp = requests.post(
                "https://places.googleapis.com/v1/places:searchText",
                headers={
                    "X-Goog-Api-Key": resolved_key,
                    "X-Goog-FieldMask": field_mask,
                    "Content-Type": "application/json",
                },
                json={
                    "textQuery": cleaned_query,
                    "regionCode": "JP",
                    "languageCode": "ja",
                },
                timeout=timeout,
            )
            status_code = getattr(resp, "status_code", 200)
            if isinstance(status_code, int) and status_code >= 400:
                continue
            details = _parse_google_place_details_payload(resp.json())
            break
        except (requests.RequestException, ValueError, TypeError):
            break

    if details is None or details.latitude is None or details.longitude is None:
        fallback_coords = geocode_place_coordinates(
            cleaned_query,
            api_key=resolved_key,
            timeout=timeout,
        )
        if fallback_coords is not None:
            details = GooglePlaceDetails(
                latitude=fallback_coords[0],
                longitude=fallback_coords[1],
                google_maps_url=details.google_maps_url if details else None,
                business_hours_text=details.business_hours_text if details else None,
                business_status=details.business_status if details else None,
                price_text=details.price_text if details else None,
                price_min=details.price_min if details else None,
                price_max=details.price_max if details else None,
            )

    return details


_ORIG_GEOCODE_PLACE_COORDINATES = geocode_place_coordinates
_ORIG_FETCH_GOOGLE_PLACE_DETAILS = fetch_google_place_details
_ORIG_FETCH_GOOGLE_PLACE_DETAILS_BY_ID = fetch_google_place_details_by_id


def resolve_google_maps_url(url: str | None, timeout: int = 8) -> str | None:
    """把 Google Maps 短網址展開。

    maps.app.goo.gl 這類短網址本身看不出店名，因此先用 HEAD/GET
    跟隨跳轉，再從最後網址解析 /maps/place/店名。
    """

    if not url:
        return None
    final_url = _fetch_short_google_maps_final_url(url, timeout=timeout)
    return final_url or url


def _is_short_google_maps_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower()
    if hostname == "maps.app.goo.gl":
        return True
    if hostname == "goo.gl":
        return parsed.path.lower().startswith("/maps")
    return hostname in SHORT_GOOGLE_MAPS_HOSTS


def _parse_place_name_from_google_maps_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    for key in ("query", "q"):
        values = query.get(key)
        if values and values[0].strip():
            return cleanup_place_name(values[0])

    marker = "/maps/place/"
    if marker in parsed.path:
        place_part = parsed.path.split(marker, 1)[1].split("/", 1)[0]
        return cleanup_place_name(unquote(place_part.replace("+", " ")))
    return None


def place_name_from_google_maps_url(url: str | None) -> str | None:
    """從 Google Maps URL 解析可能的店名。

    支援常見格式：
    - /maps/place/店名/...
    - /maps/search/?api=1&query=店名
    - ?q=店名
    """

    if not url:
        return None
    resolved_url = resolve_google_maps_url(url) if _is_short_google_maps_url(url) else url
    return _parse_place_name_from_google_maps_url(resolved_url)


_ORIG_PLACE_NAME_FROM_GOOGLE_MAPS_URL = place_name_from_google_maps_url


def cleanup_place_name(value: str) -> str | None:
    """清理 Google Maps URL 裡解析出的店名。"""

    text = unquote(value).replace("+", " ").strip()
    text = re.sub(r"\s+", " ", text)
    return text or None


def find_tabelog_url_by_search(name: str | None, area: str | None = None) -> str | None:
    """用店名反查食べログ店家頁。

    優先走使用者期待的流程：
    1. 從 Google Maps 得到店名
    2. 直接打食べログ站內搜尋
    3. 從站內搜尋結果挑最像的店家頁

    如果站內搜尋失敗，才退回搜尋引擎備援。

    找不到時回傳 None，不影響餐廳保存。
    """

    if not name:
        return None
    return find_tabelog_url_by_site_search(name, area) or find_tabelog_url_by_web_search(name, area)


def find_tabelog_url_by_site_search(name: str, area: str | None = None) -> str | None:
    """直接使用食べログ站內搜尋找店家頁。"""

    query = tabelog_search_query(name, area)
    try:
        resp = requests.get(
            "https://tabelog.com/rstLst/",
            params={"sw": query, "SrtT": "trend"},
            timeout=8,
            headers={
                "User-Agent": "Mozilla/5.0 restaurant-memory-bot/0.1",
                "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
            },
        )
        resp.raise_for_status()
    except requests.RequestException:
        return None

    return best_tabelog_candidate(resp.text, name=name, area=area)


def find_tabelog_url_by_web_search(name: str, area: str | None = None) -> str | None:
    """搜尋引擎備援：站內搜尋找不到時才使用。"""

    query = f"site:tabelog.com {tabelog_search_query(name, area)}".strip()
    try:
        resp = requests.get(
            "https://duckduckgo.com/html/",
            params={"q": query},
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0 restaurant-memory-bot/0.1"},
        )
        resp.raise_for_status()
    except requests.RequestException:
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for anchor in soup.find_all("a", href=True):
        candidate = extract_tabelog_result_url(str(anchor["href"]))
        if candidate:
            return candidate
    return None


def tabelog_search_query(name: str, area: str | None = None) -> str:
    """組合食べログ搜尋關鍵字，避免店名和地區重複。"""

    clean_name = cleanup_place_name(name) or name
    clean_area = cleanup_place_name(area or "") or ""
    if clean_area and normalize_match_text(clean_area) not in normalize_match_text(clean_name):
        return f"{clean_name} {clean_area}".strip()
    return clean_name.strip()


def best_tabelog_candidate(html: str, *, name: str, area: str | None) -> str | None:
    """從食べログ搜尋結果 HTML 中挑最像目標店家的 URL。"""

    soup = BeautifulSoup(html, "html.parser")
    scored_candidates: list[tuple[float, str]] = []
    for anchor in soup.find_all("a", href=True):
        candidate = extract_tabelog_result_url(str(anchor["href"]))
        if not candidate:
            continue
        text = anchor.get_text(" ", strip=True)
        score = tabelog_candidate_score(text, name=name, area=area)
        scored_candidates.append((score, candidate))

    if not scored_candidates:
        return None
    scored_candidates.sort(key=lambda item: item[0], reverse=True)
    best_score, best_url = scored_candidates[0]
    return best_url if best_score >= 0.35 else None


def tabelog_candidate_score(candidate_text: str, *, name: str, area: str | None) -> float:
    """用簡單相似度幫食べログ搜尋結果排序。

    搜尋結果的 HTML class 名稱容易變動，所以不要依賴特定 CSS class。
    只用連結文字和目標店名/地區做粗略排序，夠穩也好維護。
    """

    candidate = normalize_match_text(candidate_text)
    target_name = normalize_match_text(name)
    target_area = normalize_match_text(area or "")
    if not candidate or not target_name:
        return 0.0

    score = SequenceMatcher(None, candidate, target_name).ratio()
    if target_name in candidate:
        score += 0.5
    if target_area and target_area in candidate:
        score += 0.15
    return score


def normalize_match_text(value: str) -> str:
    """比對搜尋結果時用的輕量正規化。"""

    text = cleanup_place_name(value) or ""
    return re.sub(r"[\s　・･|｜/／\\()（）【】\[\]-]+", "", text).casefold()


def extract_tabelog_result_url(url: str) -> str | None:
    """從搜尋結果連結中取出食べログ店家 URL。"""

    parsed = urlparse(url)
    if parsed.netloc.endswith("duckduckgo.com"):
        redirected = parse_qs(parsed.query).get("uddg")
        if redirected:
            url = redirected[0]
            parsed = urlparse(url)

    if "tabelog.com" not in parsed.netloc:
        return None
    if any(skip in parsed.path for skip in ("/rstLst/", "/help/", "/sitemap/")):
        return None
    if not re.search(r"/[A-Z]\d{4,}/[A-Z]\d{6,}/\d+/?", parsed.path):
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def google_maps_search_url(name: str, area: str | None = None) -> str:
    """產生 Google Maps 搜尋連結。

    這不是精準座標，而是用店名 + 地區讓 Google Maps 自己搜尋。
    My Maps 匯入時也可以用 name + area 做定位。
    """

    query = f"{name} {area or ''}".strip()
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(query)}"


def is_instagram_login_title(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return cleaned.lower() in BOGUS_RESTAURANT_NAMES or bool(INSTAGRAM_LOGIN_TITLE_RE.fullmatch(cleaned))


def is_instagram_login_boilerplate(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return bool(INSTAGRAM_LOGIN_BOILERPLATE_RE.fullmatch(cleaned))


def _has_substantive_text_without_urls(text: str) -> bool:
    for raw_line in (text or "").splitlines():
        without_urls = URL_IN_TEXT_RE.sub(" ", raw_line).strip()
        if not without_urls:
            continue
        if is_instagram_login_title(without_urls) or is_instagram_login_boilerplate(without_urls):
            continue
        if re.sub(r"[\s<>()\[\]{}.,;:!?！？。、「」『』/\\|·•\-–—]+", "", without_urls):
            return True
    return False


def _is_bogus_restaurant_name(value: str | None) -> bool:
    if not value:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    if is_instagram_login_title(cleaned):
        return True
    lowered = cleaned.lower()
    if re.match(r"^(?:https?://|www\.)", lowered):
        return True
    if re.fullmatch(r"@[A-Za-z0-9._-]+", cleaned):
        return True
    return False


VISIT_UNVISITED_RE = re.compile(
    r"還沒(?:去)?吃|還沒(?:去過|造訪)|尚未(?:造訪|吃過|去過)|想去但還沒"
)
VISIT_DIRECT_EVIDENCE_RE = re.compile(
    r"造訪日期|訪問日|到訪日期|用餐日期|二訪|三訪|再訪|回訪|剛吃完|吃過了|實吃|去吃了"
)
VISIT_ORDERED_PRICE_RE = re.compile(
    r"點了.{0,80}?(?:[¥￥]\s*\d[\d,]*|\d[\d,]*\s*(?:円|日圓|日幣|元))"
    r"|(?:[¥￥]\s*\d[\d,]*|\d[\d,]*\s*(?:円|日圓|日幣|元)).{0,80}?點了",
    re.S,
)
VISIT_ORDERED_DISH_RE = re.compile(
    r"點了[^\n。！？!?]{1,30}?(?:拉麵|沾麵|拉面|沾面|中華そば|ラーメン|つけ麺|燒肉|壽司|烏龍麵|蕎麥麵|定食|丼|咖哩|漢堡排|披薩|義大利麵|甜點|刨冰|蛋糕|咖啡|套餐|碗|份)"
)


def infer_visit_status_from_text(text: str | None) -> str:
    """Infer 'visited' vs 'wishlist' from message text."""

    if not text or not isinstance(text, str):
        return "wishlist"
    cleaned = text.strip()
    if not cleaned:
        return "wishlist"
    if VISIT_UNVISITED_RE.search(cleaned):
        return "wishlist"
    if (
        VISIT_DIRECT_EVIDENCE_RE.search(cleaned)
        or VISIT_ORDERED_PRICE_RE.search(cleaned)
        or VISIT_ORDERED_DISH_RE.search(cleaned)
    ):
        return "visited"
    return "wishlist"


def extract_restaurant(
    *,
    client: OpenAI,
    model: str,
    messages: list[MessageSnippet],
) -> ExtractionResult:
    """從多則訊息抽取一間餐廳資料。

    目前設計是「指定訊息」或「指定訊息 + 被回覆的原訊息」抽一間餐廳。
    如果未來要一次抽多間餐廳，這裡的回傳型別就要改成 list[ExtractionResult]。
    """

    plain_messages = []
    all_text = []
    for msg in messages:
        attachment_note = ""
        if msg.attachment_urls:
            attachment_note = f" attachments={msg.attachment_urls}"
        line = f"{msg.author}: {msg.content}{attachment_note}".strip()
        plain_messages.append(line)
        all_text.append(msg.content)

    combined = "\n".join(all_text)
    tabelog_url = find_tabelog_url(combined)
    google_maps_url = find_google_maps_url(combined)
    instagram_url = find_instagram_url(combined)
    ig_info = fetch_instagram_post_info(instagram_url) if instagram_url else None

    if (
        instagram_url
        and not tabelog_url
        and not google_maps_url
        and not _has_substantive_text_without_urls(combined)
        and (ig_info is None or ig_info.login_walled or not (ig_info.caption or "").strip())
    ):
        return ExtractionResult(
            name=None,
            category="未分類",
            area=None,
            tabelog_url=None,
            google_maps_url=None,
            image_url=None,
            comments="",
            keywords=[],
            reason="無法讀取此 Instagram 貼文內容，可能為私人帳號或需登入，請在訊息補上店名後再試。",
            post_kind="unidentifiable",
        )

    resolved_google_maps_url = google_maps_url
    short_gmaps_fetched = False
    if place_name_from_google_maps_url is _ORIG_PLACE_NAME_FROM_GOOGLE_MAPS_URL:
        if google_maps_url and _is_short_google_maps_url(google_maps_url):
            resolved_google_maps_url = resolve_google_maps_url(google_maps_url)
            short_gmaps_fetched = True
        google_maps_place_name = (
            _parse_place_name_from_google_maps_url(resolved_google_maps_url)
            if resolved_google_maps_url
            else None
        )
    else:
        google_maps_place_name = place_name_from_google_maps_url(google_maps_url)
    fetched_soups: dict[str, BeautifulSoup | None] = {}

    def get_tabelog_soup(url: str | None) -> BeautifulSoup | None:
        if not url:
            return None
        if url not in fetched_soups:
            fetched_soups[url] = _fetch_tabelog_soup(url, timeout=6)
        return fetched_soups[url]

    if fetch_tabelog_title is _ORIG_FETCH_TABELOG_TITLE:
        soup = get_tabelog_soup(tabelog_url)
        tabelog_title = _parse_tabelog_title_from_soup(soup) if soup is not None else None
    else:
        tabelog_title = fetch_tabelog_title(tabelog_url)
    if tabelog_url and not tabelog_title:
        tabelog_title = _find_tabelog_preview_title_in_text(combined)
    tabelog_title_name, tabelog_title_area, tabelog_title_category = parse_tabelog_title(tabelog_title)
    _, tabelog_title_status = _strip_tabelog_title_status_prefix(tabelog_title)

    prompt: dict[str, object] = {
        "messages": plain_messages,
        "tabelog_url": tabelog_url,
        "tabelog_title": tabelog_title,
        "google_maps_url": google_maps_url,
        "google_maps_place_name": google_maps_place_name,
        "rule": "Extract restaurant information only. Do not judge whether the restaurant is good or recommended. If a restaurant name or Tabelog title is available, return it.",
    }
    if instagram_url:
        prompt["instagram_url"] = instagram_url
        prompt["instagram_caption"] = ig_info.caption if ig_info else None

    response = create_chat_completion(
        client,
        model=model,
        temperature=0.1,
        max_completion_tokens=1536,
        timeout=20,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "You extract restaurant memory from Discord chat and classify the post. "
                    "Return compact JSON with keys: post_kind(string), name(string|null), "
                    "category(string), area(string|null), address(string|null), comments(string), "
                    "keywords(array of strings), reason(string). "
                    "post_kind MUST be one of: "
                    "'single_restaurant' (one specific visitable restaurant, cafe, ramen shop, bar, or dessert shop; "
                    "identify the shop name from message text, Instagram caption, hashtags like #中華ソバビリケン浅草店, "
                    "or Discord embed title/fields), "
                    "'non_restaurant' (name=null: travel/sightseeing, pets, memes, outfits, shopping, daily life, events, "
                    "home cooking, supermarket/konbini packaged snacks, or anything not about a visitable restaurant/cafe/bar/dessert shop), "
                    "'multi_restaurant' (name=null: multi-shop roundups or listicles without one single focal restaurant), "
                    "'unidentifiable' (name=null: food shown without any identifiable restaurant name). "
                    "Use Traditional Chinese for comments/reason. "
                    "Do not reject restaurants because there is no review or recommendation. "
                    "If there is no review text, comments can briefly say that only basic restaurant info was saved. "
                    "Category should be short, e.g. 拉麵, 燒肉, 咖啡, 居酒屋."
                ),
            },
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    )

    raw = response.choices[0].message.content or "{}"
    data = json.loads(raw)
    raw_post_kind = _clean_optional(data.get("post_kind"))
    post_kind = raw_post_kind if raw_post_kind in VALID_POST_KINDS else "single_restaurant"

    name = _clean_optional(data.get("name"))
    if _is_bogus_restaurant_name(name):
        name = None
    name_status: str | None = None
    if name:
        cleaned_name, name_status = _strip_tabelog_title_status_prefix(name)
        name = cleaned_name or None
    if not name and post_kind == "single_restaurant":
        name = google_maps_place_name or tabelog_title_name
    if _is_bogus_restaurant_name(name):
        name = None
    if post_kind != "single_restaurant" and not tabelog_url:
        name = None

    area = _clean_optional(data.get("area"))
    if not area:
        area = tabelog_title_area
    address = _clean_optional(data.get("address"))
    category = str(data.get("category") or "未分類").strip()
    if category == "未分類" and tabelog_title_category:
        category = tabelog_title_category

    comments = str(data.get("comments") or "").strip()
    if instagram_url and name and post_kind == "single_restaurant" and instagram_url not in comments:
        comments = f"{comments}\nInstagram: {instagram_url}" if comments else f"Instagram: {instagram_url}"

    if not name and not tabelog_url:
        return ExtractionResult(
            name=None,
            category=category,
            area=area,
            tabelog_url=None,
            google_maps_url=google_maps_url,
            image_url=None,
            comments=comments,
            keywords=[str(k).strip() for k in data.get("keywords", []) if str(k).strip()],
            reason=str(data.get("reason") or "").strip(),
            post_kind=post_kind,
        )

    if not tabelog_url:
        tabelog_url = find_tabelog_url_by_search(name, area)
    google_url = google_maps_url or (google_maps_search_url(name, area) if name else None)
    if fetch_tabelog_price_info is _ORIG_FETCH_TABELOG_PRICE_INFO:
        soup = get_tabelog_soup(tabelog_url)
        price_info = _parse_tabelog_price_info_from_soup(soup) if soup is not None else PriceInfo()
    else:
        price_info = fetch_tabelog_price_info(tabelog_url)
    if (
        tabelog_url
        and not price_info.price_updated_at
        and not price_info.lunch_budget_text
        and not price_info.dinner_budget_text
    ):
        preview_price = _parse_tabelog_price_info_from_text(combined)
        if preview_price.price_updated_at:
            price_info = preview_price
    if fetch_tabelog_business_hours is _ORIG_FETCH_TABELOG_BUSINESS_HOURS:
        soup = get_tabelog_soup(tabelog_url)
        hours_info = _parse_tabelog_business_hours_from_soup(soup) if soup is not None else BusinessHoursInfo()
    else:
        hours_info = fetch_tabelog_business_hours(tabelog_url)
    attachment_image_url = _resolve_attachment_image_url(messages)
    if attachment_image_url:
        image_url = attachment_image_url
    else:
        ig_image_url = _resolve_instagram_image_url(ig_info)
        if ig_image_url:
            image_url = ig_image_url
        elif fetch_tabelog_image_url is _ORIG_FETCH_TABELOG_IMAGE_URL:
            soup = get_tabelog_soup(tabelog_url)
            image_url = _parse_tabelog_image_url_from_soup(soup) if soup is not None else None
        else:
            image_url = fetch_tabelog_image_url(tabelog_url)

    coords = extract_coordinates_from_google_maps_url(resolved_google_maps_url)
    if coords is None:
        if fetch_tabelog_coordinates is _ORIG_FETCH_TABELOG_COORDINATES:
            soup = fetched_soups.get(tabelog_url) if tabelog_url else None
            coords = _parse_tabelog_coordinates_from_soup(soup) if soup is not None else None
        else:
            coords = fetch_tabelog_coordinates(tabelog_url)
    if coords is None and not short_gmaps_fetched and google_maps_url and _is_short_google_maps_url(google_maps_url):
        resolved_google_maps_url = resolve_google_maps_url(google_maps_url) or google_maps_url
        coords = extract_coordinates_from_google_maps_url(resolved_google_maps_url)
    place_id = extract_google_place_id(resolved_google_maps_url)
    place_query = extract_google_maps_query(resolved_google_maps_url) or (
        f"{name} {address}".strip()
        if name and address
        else (f"{name} {area or ''}".strip() if name else None)
    )
    use_custom_place_details = fetch_google_place_details is not _ORIG_FETCH_GOOGLE_PLACE_DETAILS
    use_custom_place_details_by_id = (
        fetch_google_place_details_by_id is not _ORIG_FETCH_GOOGLE_PLACE_DETAILS_BY_ID
    )
    use_custom_geocode = geocode_place_coordinates is not _ORIG_GEOCODE_PLACE_COORDINATES
    missing_price = (
        not price_info.price_updated_at
        and not price_info.lunch_budget_text
        and not price_info.dinner_budget_text
    )
    needs_place_enrichment = (
        coords is None or not hours_info.business_hours_text or missing_price
    )
    place_details: GooglePlaceDetails | None = None
    if place_id or place_query:
        should_fetch_place_details = (
            use_custom_place_details
            and (coords is None or not google_maps_url or not hours_info.business_hours_text or missing_price)
        ) or (
            use_custom_place_details_by_id
            and bool(place_id)
            and needs_place_enrichment
        ) or (
            not use_custom_place_details
            and not use_custom_geocode
            and needs_place_enrichment
        )
        if should_fetch_place_details:
            if not use_custom_place_details and place_id:
                place_details = fetch_google_place_details_by_id(place_id)
                if place_details is None and place_query:
                    place_details = fetch_google_place_details(place_query)
            elif place_query:
                place_details = fetch_google_place_details(place_query)
            if place_details is not None:
                if coords is None and place_details.latitude is not None and place_details.longitude is not None:
                    coords = (place_details.latitude, place_details.longitude)
                if not google_maps_url and place_details.google_maps_url:
                    google_url = place_details.google_maps_url
                if not hours_info.business_hours_text and place_details.business_hours_text:
                    hours_info = BusinessHoursInfo(
                        business_hours_text=place_details.business_hours_text,
                        business_hours_updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    )
                if missing_price and place_details.price_text:
                    price_info = PriceInfo(
                        dinner_budget_text=place_details.price_text,
                        dinner_budget_min=place_details.price_min,
                        dinner_budget_max=place_details.price_max,
                        price_updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    )
            if coords is None and use_custom_place_details and place_query:
                coords = geocode_place_coordinates(place_query)
        elif coords is None and place_query:
            coords = geocode_place_coordinates(place_query)
    latitude, longitude = coords if coords is not None else (None, None)

    inferred_title_status = tabelog_title_status or name_status
    tabelog_soup = fetched_soups.get(tabelog_url) if tabelog_url else None
    if tabelog_soup is not None:
        parsed_status = _parse_tabelog_status_from_soup(tabelog_soup, source_url=tabelog_url).status
        tabelog_status = parsed_status if parsed_status in {"closed", "relocated", "paused"} else "open"
    elif tabelog_url and inferred_title_status in {"closed", "relocated", "paused"}:
        tabelog_status = inferred_title_status
    elif (
        inferred_title_status is None
        and place_details is not None
        and place_details.business_status in {"closed", "paused"}
    ):
        tabelog_status = place_details.business_status
    else:
        tabelog_status = "open"

    visit_status = (
        infer_visit_status_from_text(combined)
        if post_kind == "single_restaurant"
        else "wishlist"
    )

    return ExtractionResult(
        name=name,
        category=category,
        area=area,
        tabelog_url=tabelog_url,
        google_maps_url=google_url,
        image_url=image_url,
        comments=comments,
        keywords=[str(k).strip() for k in data.get("keywords", []) if str(k).strip()],
        reason=str(data.get("reason") or "").strip(),
        lunch_budget_text=price_info.lunch_budget_text,
        lunch_budget_min=price_info.lunch_budget_min,
        lunch_budget_max=price_info.lunch_budget_max,
        dinner_budget_text=price_info.dinner_budget_text,
        dinner_budget_min=price_info.dinner_budget_min,
        dinner_budget_max=price_info.dinner_budget_max,
        price_updated_at=price_info.price_updated_at,
        business_hours_text=hours_info.business_hours_text,
        business_hours_updated_at=hours_info.business_hours_updated_at,
        latitude=latitude,
        longitude=longitude,
        tabelog_status=tabelog_status,
        post_kind=post_kind,
        visit_status=visit_status,
    )


def _clean_optional(value: object) -> str | None:
    """把 AI 回傳的欄位整理成 None 或非空字串。"""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


def detect_image_type(data: bytes | bytearray) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_discord_attachment_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        return False
    parsed = urlparse(raw)
    return (
        parsed.scheme.lower() in {"http", "https"}
        and parsed.username is None
        and parsed.password is None
        and (parsed.hostname or "").lower() in DISCORD_IMAGE_HOSTS
    )


def is_cacheable_external_image_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        return False
    parsed = urlparse(raw)
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if parsed.path.lower().endswith(NON_IMAGE_DOCUMENT_EXTENSIONS):
        return False
    scheme = parsed.scheme.lower()
    if host in DISCORD_IMAGE_HOSTS:
        return scheme in {"http", "https"}
    if scheme != "https":
        return False
    if host in CACHEABLE_IMAGE_EXACT_HOSTS:
        return True
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in CACHEABLE_IMAGE_HOST_SUFFIXES)


def _header_value(headers: object, name: str) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return None


def _restaurant_image_dir() -> Path:
    upload_dir_value = os.getenv("UPLOAD_DIR", "uploads").strip() or "uploads"
    upload_dir = Path(upload_dir_value)
    if not upload_dir.is_absolute():
        upload_dir = BASE_DIR / upload_dir
    return upload_dir / "restaurants"


def _download_cached_image(url: str, *, validator, filename_prefix: str) -> str | None:
    if not validator(url):
        return None
    resp = None
    try:
        resp = requests.get(
            url,
            timeout=6,
            stream=True,
            allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 restaurant-memory-bot/0.1"},
        )
        resp.raise_for_status()
        final_url = getattr(resp, "url", None)
        if isinstance(final_url, str) and final_url and not validator(final_url):
            return None
        content_length = _header_value(getattr(resp, "headers", None), "content-length")
        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                return None
            if size < 0 or size > MAX_IMAGE_BYTES:
                return None
        data = bytearray()
        iter_content = getattr(resp, "iter_content", None)
        chunks = iter_content(chunk_size=65536) if callable(iter_content) else [getattr(resp, "content", b"")]
        for chunk in chunks:
            if not chunk:
                continue
            if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                return None
            data.extend(chunk)
    except requests.RequestException:
        return None
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()

    if not data:
        return None
    detected_type = detect_image_type(data)
    if not detected_type:
        return None
    suffix = ALLOWED_IMAGE_TYPES[detected_type]
    filename = f"{filename_prefix}-{uuid.uuid4().hex}{suffix}"
    image_dir = _restaurant_image_dir()
    try:
        image_dir.mkdir(parents=True, exist_ok=True)
        (image_dir / filename).write_bytes(data)
    except OSError:
        return None
    return f"/uploads/restaurants/{filename}"


def download_discord_image_attachment(url: str) -> str | None:
    return _download_cached_image(url, validator=is_discord_attachment_url, filename_prefix="discord")


def download_external_restaurant_image(url: str) -> str | None:
    prefix = "discord" if is_discord_attachment_url(url) else "ext"
    return _download_cached_image(url, validator=is_cacheable_external_image_url, filename_prefix=prefix)


def _iter_image_attachment_urls(messages: list[MessageSnippet]) -> list[str]:
    urls: list[str] = []
    for message in messages:
        for url in message.attachment_urls:
            raw_url = str(url).strip()
            if not raw_url:
                continue
            if urlparse(raw_url).path.lower().endswith(IMAGE_EXTENSIONS) or is_cacheable_external_image_url(raw_url):
                urls.append(raw_url)
    return urls


def first_image_url(messages: list[MessageSnippet]) -> str | None:
    """Use the first Discord image attachment as the restaurant card image."""

    urls = _iter_image_attachment_urls(messages)
    return urls[0] if urls else None


def _resolve_attachment_image_url(messages: list[MessageSnippet]) -> str | None:
    for url in _iter_image_attachment_urls(messages):
        if is_discord_attachment_url(url):
            local_url = download_discord_image_attachment(url)
            if local_url:
                return local_url
        elif is_cacheable_external_image_url(url):
            local_url = download_external_restaurant_image(url)
            if local_url:
                return local_url
        else:
            safe = sanitize_url(url, image=True)
            if safe:
                return safe
    return None


def _resolve_instagram_image_url(ig_info: InstagramPostInfo | None) -> str | None:
    if not ig_info or not ig_info.image_url:
        return None
    if is_cacheable_external_image_url(ig_info.image_url):
        return download_external_restaurant_image(ig_info.image_url)
    return sanitize_url(ig_info.image_url, image=True)
