"""Shared URL validation and canonicalization for stored links and local restaurant images."""

import ipaddress
import re
from urllib.parse import parse_qs, urlencode, urlsplit


UPLOAD_PATH_RE = re.compile(r"/uploads/restaurants/[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
GOOGLE_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
GOOGLE_MAPS_HOST_RE = re.compile(r"^(?:(?:www|maps)\.)?google(?:\.[a-z]{2,3}){1,2}$", re.I)
SHORT_GOOGLE_MAPS_HOSTS = frozenset({"maps.app.goo.gl", "goo.gl", "g.co"})
INSTAGRAM_URL_IN_TEXT_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/(?:(?!(?:accounts|explore|stories)/)[A-Za-z0-9._-]+/)?(?P<kind>p|reel|reels|tv)/(?P<code>[A-Za-z0-9_-]+)/?(?:\?[^\s<>()]*)?",
    re.I,
)
INSTAGRAM_PATH_RE = re.compile(
    r"^/(?:(?!(?:accounts|explore|stories)/)[A-Za-z0-9._-]+/)?(?P<kind>p|reel|reels|tv)/(?P<code>[A-Za-z0-9_-]+)/?$",
    re.I,
)
TABELOG_NON_RESTAURANT_PATHS = (
    "/rstlst/",
    "/help/",
    "/sitemap/",
    "/login/",
    "/rvwr/",
    "/support/",
    "/terms/",
)
TABELOG_RESTAURANT_CANONICAL_RE = re.compile(
    r"^/(?P<pref>[a-z0-9_-]+)/(?P<area1>A\d{4,})/(?P<area2>A\d{6,})/(?P<shop_id>\d+)(?:/.*)?$",
    re.I,
)


def valid_host(host: str) -> bool:
    """Accept IP literals and DNS/IDNA names, including local hostnames."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii").rstrip(".")
    except UnicodeError:
        return False
    return bool(ascii_host) and len(ascii_host) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in ascii_host.split(".")
    )


def validate_url(value: str | None, *, image: bool = False) -> str | None:
    """Normalize empty values; reject executable URLs and ambiguous paths."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if image and UPLOAD_PATH_RE.fullmatch(value) and ".." not in value:
        return value
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme.lower() in {"http", "https"}
            and value.lower().startswith(("http://", "https://"))
            and parsed.netloc and parsed.hostname
            and valid_host(parsed.hostname)
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            and "\\" not in value
        )
        parsed.port  # Validate malformed/out-of-range ports too.
        if valid:
            return value
    except ValueError:
        pass
    raise ValueError("網址只允許有效的 http/https 連結；圖片另可使用安全的本機上傳路徑。")


def sanitize_url(value: str | None, *, image: bool = False) -> str | None:
    """Discard unsafe imported/legacy values without aborting the whole import."""
    try:
        return validate_url(value, image=image)
    except ValueError:
        return None


def is_valid_google_place_id(value: str | None) -> bool:
    """Return True if value matches the safe Google Place ID syntax."""
    if not isinstance(value, str):
        return False
    return bool(GOOGLE_PLACE_ID_RE.fullmatch(value.strip()))


def extract_google_place_id(url: str | None) -> str | None:
    """Extract and validate query_place_id or place_id from a Google Maps URL."""
    if not url or not isinstance(url, str):
        return None
    raw_url = url.strip()
    if not raw_url:
        return None
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return None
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


def is_google_maps_url(url: str | None, *, require_https: bool = False) -> bool:
    """Return True if url is a valid Google Maps web or short redirect link."""
    safe = sanitize_url(url)
    if not safe:
        return False
    parsed = urlsplit(safe)
    scheme = parsed.scheme.lower()
    if require_https and scheme != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in SHORT_GOOGLE_MAPS_HOSTS:
        if host == "goo.gl":
            return parsed.path.lower().startswith("/maps")
        return True
    if not GOOGLE_MAPS_HOST_RE.fullmatch(host):
        return False
    if host.startswith("maps."):
        return True
    return parsed.path.lower().startswith("/maps")


def build_google_maps_place_url(name: str, place_id: str, area: str | None = None) -> str:
    """Synthesize a standard Google Maps search URL anchored by query_place_id."""
    query_text = f"{name.strip()} {area.strip()}".strip() if area and area.strip() else name.strip()
    params = urlencode({"api": "1", "query": query_text, "query_place_id": place_id.strip()})
    return f"https://www.google.com/maps/search/?{params}"


def canonicalize_instagram_url(url: str | None, *, require_https: bool = False) -> str | None:
    """Canonicalize an Instagram post/reel/tv URL to https://www.instagram.com/<kind>/<code>/."""
    safe = sanitize_url(url)
    if not safe:
        return None
    parsed = urlsplit(safe)
    if require_https and parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
        return None
    match = INSTAGRAM_PATH_RE.fullmatch(parsed.path)
    if not match:
        return None
    kind = match.group("kind").lower()
    if kind == "reels":
        kind = "reel"
    code = match.group("code")
    return f"https://www.instagram.com/{kind}/{code}/"


def extract_canonical_instagram_urls(text: str | None) -> set[str]:
    """Find and canonicalize every Instagram post/reel/tv URL present in text."""
    if not text or not isinstance(text, str):
        return set()
    urls: set[str] = set()
    for match in INSTAGRAM_URL_IN_TEXT_RE.finditer(text):
        canonical = canonicalize_instagram_url(match.group(0))
        if canonical:
            urls.add(canonical)
    return urls


def is_tabelog_restaurant_id_url(url: str | None) -> bool:
    """Return True if url points to a canonical Tabelog numeric shop page."""
    safe = sanitize_url(url)
    if not safe:
        return False
    parsed = urlsplit(safe)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != "tabelog.com" and not host.endswith(".tabelog.com"):
        return False
    return bool(TABELOG_RESTAURANT_CANONICAL_RE.fullmatch(parsed.path or ""))


def canonicalize_tabelog_url(url: str | None, *, require_https: bool = False) -> str | None:
    """Canonicalize a Tabelog restaurant URL by stripping query/fragment and mobile host prefix."""
    safe = sanitize_url(url)
    if not safe:
        return None
    parsed = urlsplit(safe)
    if require_https and parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != "tabelog.com" and not host.endswith(".tabelog.com"):
        return None
    path = parsed.path or ""
    path_lower = path.lower()
    if not path or path == "/":
        return None
    if any(skip in path_lower for skip in TABELOG_NON_RESTAURANT_PATHS):
        return None
    canonical_match = TABELOG_RESTAURANT_CANONICAL_RE.fullmatch(path)
    if canonical_match:
        pref = canonical_match.group("pref").lower()
        area1 = canonical_match.group("area1").upper()
        area2 = canonical_match.group("area2").upper()
        shop_id = canonical_match.group("shop_id")
        return f"https://tabelog.com/{pref}/{area1}/{area2}/{shop_id}/"
    return f"https://tabelog.com{path}"
