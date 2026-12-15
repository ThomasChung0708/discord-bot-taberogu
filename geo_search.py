"""Coordinate-based station and landmark proximity search and map deep-link builder."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import math
import re
import threading
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from db import Restaurant, normalize_search_text
from url_utils import sanitize_url


DEFAULT_NEARBY_MAX_KM = 1.5
WALK_METERS_PER_MIN = 80.0
WALK_ROAD_FACTOR = 1.25

_EARTH_RADIUS_KM = 6371.0
_JAPAN_LAT_MIN = 20.0
_JAPAN_LAT_MAX = 46.0
_JAPAN_LNG_MIN = 122.0
_JAPAN_LNG_MAX = 154.5
_GEOCODE_CACHE_MAX = 256
_EXCLUDED_TABELOG_STATUSES = frozenset({"closed", "relocated"})

_RAW_LANDMARK_GROUPS: tuple[tuple[tuple[str, ...], tuple[float, float]], ...] = (
    (("東京", "東京駅", "東京車站", "东京", "东京车站", "tokyo"), (35.681236, 139.767125)),
    (("新宿", "新宿駅", "shinjuku"), (35.689592, 139.700413)),
    (("新宿御苑", "新宿御苑前"), (35.685176, 139.710052)),
    (("渋谷", "澀谷", "涩谷", "shibuya"), (35.658034, 139.701636)),
    (("池袋", "ikebukuro"), (35.728926, 139.710380)),
    (("秋葉原", "秋叶原", "akihabara"), (35.698683, 139.774219)),
    (("上野", "ueno"), (35.713768, 139.777254)),
    (("浅草", "淺草", "asakusa"), (35.711906, 139.798256)),
    (("銀座", "银座", "ginza"), (35.671989, 139.763965)),
    (("新橋", "新桥", "shimbashi"), (35.666195, 139.758587)),
    (("有楽町", "有樂町", "有乐町"), (35.675069, 139.763328)),
    (("六本木", "roppongi"), (35.662836, 139.731443)),
    (("恵比寿", "惠比壽", "惠比寿", "ebisu"), (35.646690, 139.710106)),
    (("目黒", "目黑", "meguro"), (35.633998, 139.715828)),
    (("品川", "shinagawa"), (35.628471, 139.738760)),
    (("五反田", "gotanda"), (35.626446, 139.723444)),
    (("東京巨蛋", "东京巨蛋", "東京ドーム", "tokyo dome"), (35.705640, 139.751891)),
    (("水道橋", "水道桥"), (35.702044, 139.753411)),
    (("神保町",), (35.695932, 139.757627)),
    (("飯田橋", "饭田桥"), (35.702070, 139.745005)),
    (("神楽坂", "神樂坂", "神乐坂"), (35.703711, 139.734469)),
    (("市ヶ谷", "市谷", "市ケ谷"), (35.691032, 139.735584)),
    (("四ツ谷", "四谷", "四ッ谷"), (35.686041, 139.730644)),
    (("赤坂", "赤坂見附"), (35.672133, 139.736362)),
    (("表参道", "表參道"), (35.665247, 139.712314)),
    (("原宿", "harajuku"), (35.670168, 139.702687)),
    (("代官山",), (35.648096, 139.703165)),
    (("中目黒", "中目黑"), (35.644276, 139.699142)),
    (("下北沢", "下北澤", "下北泽"), (35.661603, 139.668240)),
    (("吉祥寺",), (35.703152, 139.579786)),
    (("三鷹", "三鹰"), (35.702708, 139.560831)),
    (("中野",), (35.705765, 139.665835)),
    (("高円寺", "高圓寺", "高圆寺"), (35.705326, 139.649664)),
    (("阿佐ヶ谷", "阿佐谷", "阿佐ケ谷"), (35.704894, 139.635856)),
    (("錦糸町", "锦糸町"), (35.696726, 139.814140)),
    (("新小岩",), (35.716984, 139.857921)),
    (
        ("押上", "晴空塔", "東京晴空塔", "东京晴空塔", "スカイツリー", "東京スカイツリー", "skytree"),
        (35.710063, 139.810700),
    ),
    (("東京鐵塔", "东京铁塔", "東京タワー", "tokyo tower"), (35.658581, 139.745433)),
    (("築地", "筑地"), (35.667978, 139.772512)),
    (("豊洲", "豐洲", "丰洲"), (35.655028, 139.796228)),
    (("台場", "お台場", "臺場", "odaiba"), (35.625445, 139.771251)),
    (("横浜", "橫濱", "横滨", "yokohama"), (35.465786, 139.622313)),
    (("川崎", "kawasaki"), (35.531376, 139.696883)),
    (("大宮", "大宫", "omiya"), (35.906332, 139.624034)),
    (("梅田", "大阪", "umeda", "osaka"), (34.702485, 135.495951)),
    (("難波", "难波", "なんば", "ナンバ", "namba"), (34.666008, 135.500023)),
    (("心斎橋", "心齋橋", "心斋桥"), (34.675114, 135.500419)),
    (("京都", "kyoto"), (34.985849, 135.758767)),
    (("博多", "hakata"), (33.589728, 130.420727)),
    (("天神", "tenjin"), (33.591458, 130.398971)),
    (("名古屋", "nagoya"), (35.170915, 136.881537)),
    (("札幌", "sapporo"), (43.068661, 141.350755)),
    (("神田",), (35.691690, 139.770883)),
    (("御茶ノ水", "御茶之水", "お茶の水"), (35.699605, 139.764955)),
    (("高田馬場", "高田马场"), (35.712285, 139.703782)),
    (("新大久保",), (35.701306, 139.700044)),
    (("大崎",), (35.619700, 139.728553)),
    (("田町",), (35.645736, 139.747575)),
    (("浜松町", "濱松町", "滨松町"), (35.655646, 139.756749)),
    (("麻布十番",), (35.654813, 139.736723)),
    (("自由が丘", "自由之丘"), (35.607556, 139.668694)),
    (("荻窪", "荻洼"), (35.704523, 139.620109)),
    (("北千住",), (35.749679, 139.804925)),
    (("仙台", "sendai"), (38.260132, 140.882438)),
    (("神戸", "神戶", "三宮", "三ノ宮", "kobe"), (34.694639, 135.194861)),
)


def _strip_station_suffix(normalized_key: str) -> str:
    return re.sub(r"(?:車站|车站|駅|站)+$", "", normalized_key).strip()


def _build_offline_landmarks() -> dict[str, tuple[float, float]]:
    table: dict[str, tuple[float, float]] = {}
    for aliases, coords in _RAW_LANDMARK_GROUPS:
        for alias in aliases:
            key = normalize_search_text(alias).strip()
            if key:
                table[key] = coords
                stripped = _strip_station_suffix(key)
                if stripped:
                    table[stripped] = coords
    return table


OFFLINE_JAPAN_LANDMARKS: dict[str, tuple[float, float]] = _build_offline_landmarks()

_GEOCODE_CACHE: OrderedDict[str, tuple[float, float]] = OrderedDict()
_GEOCODE_CACHE_LOCK = threading.Lock()

_ZH_NUMERALS: dict[str, int] = {
    "一": 1,
    "二": 2,
    "兩": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_WALK_TIME_RE = re.compile(
    r"(?:から|に|で)?\s*"
    r"(?:走路|步行|徒步|徒歩|歩いて|(?<![帶带拿外])走)\s*"
    r"(?:大約|大概|約|约|約莫|不到|不超過|不超过|在|只需要?|只要)?\s*"
    r"(?P<minutes>\d+)\s*(?:分鐘|分钟|分)\s*"
    r"(?:以內|以内|內|内|之內|之内|左右|ぐらい|くらい)?"
)

_DISTANCE_RE = re.compile(
    r"(?:から|に|で)?\s*"
    r"(?:大概|大約|約|约|不到|不超過|不超过|在)?\s*"
    r"(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>km|公里|キロメートル|キロ|公尺|米|メートル|m(?![a-zA-Z]))\s*"
    r"(?:以內|以内|內|内|之內|之内)?",
    re.IGNORECASE,
)

_WALKABLE_RE = re.compile(
    r"(?:から|に|で)?\s*"
    r"(?:走路能到|走得到|走路可[達到达]|步行能到|步行可[達到达]|徒步能到|歩いて行ける)"
)

_NEARBY_RE = re.compile(r"(?:の)?(?:附近|周邊|周辺|付近|近く)")

_NEAREST_STRICT_RE = re.compile(
    r"(?:から|に)(?:一番)?近い|(?:の)?最寄り?"
)

_NEAREST_ZH_RE = re.compile(
    r"(?:最|一番)近(?:的\s*(?:(?:\d+|[一二兩两三四五六七八九十])\s*(?:間|家|軒|個|个|筆)|店|餐廳|餐厅|拉麵|拉面|美食))?"
)

_LIMIT_RE = re.compile(
    r"(?P<num>\d+|[一二兩两三四五六七八九十])\s*(?:間|家|軒|個|个|筆)"
)

_PREPOSITION_RE = re.compile(r"^(?:距離|距离|離|离|從|从)\s*")

_LEADIN_RE = re.compile(
    r"^(?:"
    r"請問|请问|幫我找|帮我找|幫我查|帮我查|幫我推薦|帮我推荐|幫我|帮我|"
    r"可以推薦|可以推荐|請推薦|请推荐|推薦一下|推荐一下|推薦|推荐|"
    r"我想找|我想吃|我想去|想找|想吃|想去|"
    r"找一下|找找|找|查一下|查詢|查询|有沒有|有没有|有推薦|有推荐|"
    r"請給我|请给我|給我|给我|今天|今晚|明天|中午|晚上|最近|"
    r"在|去|到|おすすめの?|教えて|探して|"
    r"(?:\d+|[一二兩两幾几])\s*(?:間|家|軒|個|个)"
    r")+\s*"
)

_GENERIC_LANDMARKS = frozenset(
    {
        "這",
        "這裏",
        "這裡",
        "這邊",
        "这",
        "这里",
        "这边",
        "那",
        "那裏",
        "那裡",
        "那邊",
        "那里",
        "那边",
        "我",
        "我們",
        "我们",
        "你",
        "店",
        "餐廳",
        "餐厅",
        "吃",
        "吃的",
        "好吃",
        "好吃的",
        "推薦",
        "推荐",
        "附近",
        "最近",
        "ここ",
        "そこ",
        "お店",
    }
)


@dataclass(frozen=True)
class ProximityQuery:
    landmark_text: str
    geocode_query: str
    max_km: float | None = None
    max_walk_minutes: int | None = None
    limit: int | None = None
    sort_nearest: bool = True


@dataclass(frozen=True)
class ProximityMatch:
    restaurant: Restaurant
    distance_km: float
    walk_minutes: int


def _is_valid_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _validate_japan_coordinates(coords: object) -> tuple[float, float] | None:
    if not isinstance(coords, (tuple, list)) or len(coords) != 2:
        return None
    lat_raw, lng_raw = coords[0], coords[1]
    if isinstance(lat_raw, bool) or isinstance(lng_raw, bool):
        return None
    try:
        lat = float(lat_raw)
        lng = float(lng_raw)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None
    if not (_JAPAN_LAT_MIN <= lat <= _JAPAN_LAT_MAX and _JAPAN_LNG_MIN <= lng <= _JAPAN_LNG_MAX):
        return None
    return (lat, lng)


def _landmark_lookup_candidates(text: str) -> tuple[str, ...]:
    normalized = re.sub(r"\s+", " ", normalize_search_text(text)).strip()
    if not normalized:
        return ()
    without_country = re.sub(r"(?:\s*(?:日本|japan))+$", "", normalized).strip()
    seeds = [normalized]
    if without_country and without_country != normalized:
        seeds.append(without_country)

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            candidates.append(item)

    for seed in seeds:
        _add(seed)
        compact = seed.replace(" ", "")
        _add(compact)
        stripped = _strip_station_suffix(seed)
        _add(stripped)
        _add(stripped.replace(" ", ""))
        if seed.startswith("jr"):
            no_jr = re.sub(r"^jr\s*", "", seed).strip()
            _add(no_jr)
            _add(_strip_station_suffix(no_jr))
            _add(_strip_station_suffix(no_jr).replace(" ", ""))
    return tuple(candidates)


def _default_geocode(query: str) -> tuple[float, float] | None:
    import extractor

    return extractor.geocode_place_coordinates(query)


def resolve_landmark_coordinates(
    landmark_text: str,
    *,
    geocode_fn: Callable[[str], tuple[float, float] | None] | None = None,
) -> tuple[float, float] | None:
    """Resolve a station or landmark name to verified Japan (lat, lng) coordinates."""

    if not isinstance(landmark_text, str):
        return None
    cleaned = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", landmark_text)).strip()
    if not cleaned:
        return None

    candidates = _landmark_lookup_candidates(cleaned)
    for key in candidates:
        hit = OFFLINE_JAPAN_LANDMARKS.get(key)
        if hit is not None:
            return hit

    cache_key = candidates[-1] if candidates else normalize_search_text(cleaned)
    with _GEOCODE_CACHE_LOCK:
        cached = _GEOCODE_CACHE.get(cache_key)
        if cached is not None:
            _GEOCODE_CACHE.move_to_end(cache_key)
            return cached

    resolver = geocode_fn if geocode_fn is not None else _default_geocode
    verified = _validate_japan_coordinates(resolver(cleaned))
    if verified is None:
        return None

    with _GEOCODE_CACHE_LOCK:
        _GEOCODE_CACHE[cache_key] = verified
        _GEOCODE_CACHE.move_to_end(cache_key)
        while len(_GEOCODE_CACHE) > _GEOCODE_CACHE_MAX:
            _GEOCODE_CACHE.popitem(last=False)
    return verified


def _clean_landmark_from_prefix(prefix: str) -> tuple[str, bool]:
    clause = re.split(r"[，,。！？!?;；\n、]+", prefix)[-1].strip()
    if not clause:
        return "", False

    while True:
        updated = _LEADIN_RE.sub("", clause).strip()
        if updated == clause:
            break
        clause = updated
    preposition = _PREPOSITION_RE.match(clause)
    has_preposition = preposition is not None
    if preposition:
        clause = clause[preposition.end() :].strip()

    clause = re.sub(r"(?:的|の|から|に|で|へ|\s)+$", "", clause).strip()
    clause = re.sub(r"^[「『\"'(（\[【]+|[」』\"')）\]】]+$", "", clause).strip()
    if not clause:
        return "", has_preposition

    normalized = normalize_search_text(clause)
    if normalized in _GENERIC_LANDMARKS or re.fullmatch(r"[\d.\s]+", normalized):
        return "", has_preposition
    return clause, has_preposition


def _parse_limit(text: str) -> int | None:
    match = _LIMIT_RE.search(text)
    if not match:
        return None
    token = match.group("num")
    value = int(token) if token.isdigit() else _ZH_NUMERALS.get(token)
    return value if value is not None and value > 0 else None


def _parse_distance_km(text: str) -> float | None:
    match = _DISTANCE_RE.search(text)
    if not match:
        return None
    amount = float(match.group("value"))
    if not math.isfinite(amount):
        return None
    unit = match.group("unit").casefold()
    if unit in {"km", "公里", "キロ", "キロメートル"}:
        return amount
    return amount / 1000.0


def _parse_walk_minutes(text: str) -> int | None:
    match = _WALK_TIME_RE.search(text)
    if not match:
        return None
    minutes = int(match.group("minutes"))
    return minutes


def _collect_anchor_candidates(text: str) -> list[tuple[int, str, re.Match[str]]]:
    candidates: list[tuple[int, str, re.Match[str]]] = []
    for kind, pattern in (
        ("walk_time", _WALK_TIME_RE),
        ("distance", _DISTANCE_RE),
        ("walkable", _WALKABLE_RE),
        ("nearby", _NEARBY_RE),
        ("nearest_strict", _NEAREST_STRICT_RE),
        ("nearest_zh", _NEAREST_ZH_RE),
    ):
        for match in pattern.finditer(text):
            candidates.append((match.start(), kind, match))
    candidates.sort(key=lambda item: item[0])
    return candidates


def extract_proximity_query(text: str) -> ProximityQuery | None:
    """Parse Chinese or Japanese station/landmark proximity queries; return None otherwise."""

    if not isinstance(text, str):
        return None
    normalized = unicodedata.normalize("NFKC", text).strip()
    if not normalized:
        return None

    chosen_landmark = ""
    chosen_tail = ""
    for start, kind, match in _collect_anchor_candidates(normalized):
        prefix = normalized[:start]
        landmark, has_preposition = _clean_landmark_from_prefix(prefix)
        if not landmark:
            continue
        if kind == "nearest_zh":
            matched_str = match.group(0)
            if not has_preposition and "的" not in matched_str:
                continue
        chosen_landmark = landmark
        chosen_tail = normalized[start:]
        break

    if not chosen_landmark:
        return None

    max_km = _parse_distance_km(chosen_tail)
    max_walk_minutes = _parse_walk_minutes(chosen_tail)
    limit = _parse_limit(chosen_tail)

    has_nearby_marker = bool(_NEARBY_RE.search(chosen_tail) or _WALKABLE_RE.search(chosen_tail))
    if has_nearby_marker and max_km is None and max_walk_minutes is None and limit is None:
        max_km = DEFAULT_NEARBY_MAX_KM

    if "日本" in chosen_landmark or "japan" in chosen_landmark.casefold():
        geocode_query = chosen_landmark
    else:
        geocode_query = f"{chosen_landmark} 日本"

    return ProximityQuery(
        landmark_text=chosen_landmark,
        geocode_query=geocode_query,
        max_km=max_km,
        max_walk_minutes=max_walk_minutes,
        limit=limit,
        sort_nearest=True,
    )


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return great-circle distance in kilometers between two WGS84 points."""

    rlat1 = math.radians(lat1)
    rlat2 = math.radians(lat2)
    dlat = rlat2 - rlat1
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlng / 2.0) ** 2
    )
    a = min(1.0, max(0.0, a))
    return 2.0 * _EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def estimate_walk_minutes(distance_km: float) -> int:
    """Estimate walking time in minutes using road-factor adjusted straight-line distance."""

    if not _is_valid_number(distance_km):
        raise ValueError("distance_km must be a finite number")
    safe_km = max(0.0, float(distance_km))
    return max(1, round((safe_km * 1000.0 * WALK_ROAD_FACTOR) / WALK_METERS_PER_MIN))


def rank_restaurants_by_proximity(
    restaurants: Iterable[Restaurant],
    origin_lat: float,
    origin_lng: float,
    *,
    query: ProximityQuery | None = None,
    max_km: float | None = None,
    max_walk_minutes: int | None = None,
    limit: int | None = None,
    include_closed: bool = False,
) -> list[ProximityMatch]:
    """Rank coordinate-bearing restaurants by distance from origin with optional radius/walk/limit caps."""

    if not (_is_valid_number(origin_lat) and _is_valid_number(origin_lng)):
        raise ValueError("origin_lat and origin_lng must be finite numbers")

    effective_max_km = max_km if max_km is not None else (query.max_km if query is not None else None)
    effective_max_walk = (
        max_walk_minutes
        if max_walk_minutes is not None
        else (query.max_walk_minutes if query is not None else None)
    )
    effective_limit = limit if limit is not None else (query.limit if query is not None else None)

    if effective_limit is not None and effective_limit <= 0:
        return []

    matches: list[ProximityMatch] = []
    for restaurant in restaurants:
        lat = restaurant.latitude
        lng = restaurant.longitude
        if not (_is_valid_number(lat) and _is_valid_number(lng)):
            continue
        if not include_closed:
            status = str(getattr(restaurant, "tabelog_status", "open") or "open").strip().casefold()
            if status in _EXCLUDED_TABELOG_STATUSES:
                continue

        distance_km = haversine_km(float(origin_lat), float(origin_lng), float(lat), float(lng))
        walk_minutes = estimate_walk_minutes(distance_km)

        if effective_max_walk is not None and walk_minutes > effective_max_walk:
            continue
        if effective_max_km is not None and distance_km > effective_max_km:
            continue

        matches.append(
            ProximityMatch(
                restaurant=restaurant,
                distance_km=distance_km,
                walk_minutes=walk_minutes,
            )
        )

    matches.sort(key=lambda item: (item.distance_km, item.restaurant.id))
    if effective_limit is not None:
        return matches[:effective_limit]
    return matches


def format_distance_badge(
    match: ProximityMatch,
    *,
    landmark_name: str | None = None,
    japanese: bool = False,
) -> str:
    """Format a concise distance and walk-time badge for Discord/web display."""

    meters_rounded = max(10, int(round((match.distance_km * 1000.0) / 10.0) * 10))
    if match.distance_km < 1.0:
        dist_label = f"{meters_rounded}m"
    else:
        dist_label = f"{match.distance_km:.1f}km"

    clean_landmark = landmark_name.strip() if isinstance(landmark_name, str) and landmark_name.strip() else None
    if japanese:
        if clean_landmark:
            return f"{clean_landmark}から約{dist_label}（徒歩約{match.walk_minutes}分）"
        return f"約{dist_label}（徒歩約{match.walk_minutes}分）"

    if clean_landmark:
        return f"距{clean_landmark}約 {dist_label}（步行約 {match.walk_minutes} 分鐘）"
    return f"約 {dist_label}（步行約 {match.walk_minutes} 分鐘）"


def build_shop_map_url(
    public_map_url: str | None,
    public_web_url: str | None,
    restaurant_id: int,
) -> str | None:
    """Build a safe http/https /map?shop=<ID> deep link from configured map or web URL."""

    if isinstance(restaurant_id, bool) or not isinstance(restaurant_id, int) or restaurant_id <= 0:
        return None

    raw_map = public_map_url.strip() if isinstance(public_map_url, str) else ""
    raw_web = public_web_url.strip() if isinstance(public_web_url, str) else ""

    if raw_map:
        safe_base = sanitize_url(raw_map)
        if not safe_base:
            return None
        parsed = urlsplit(safe_base)
        path = parsed.path or "/map"
    elif raw_web:
        safe_base = sanitize_url(raw_web)
        if not safe_base:
            return None
        parsed = urlsplit(safe_base)
        trimmed_path = parsed.path.rstrip("/")
        path = trimmed_path if trimmed_path.endswith("/map") else f"{trimmed_path}/map"
    else:
        return None

    pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "shop"
    ]
    pairs.append(("shop", str(restaurant_id)))
    return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(pairs), parsed.fragment))
