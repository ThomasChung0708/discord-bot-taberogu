from __future__ import annotations

"""Standalone low-frequency Tabelog status patrol CLI and idempotent Discord notifier."""

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from db import Restaurant, RestaurantDB, _UNSET as DB_UNSET
from extractor import (
    check_tabelog_status,
    extract_coordinates_from_google_maps_url,
    extract_google_maps_query,
    fetch_tabelog_coordinates,
    geocode_place_coordinates,
)
from hours_parser import serialize_business_hours
from url_utils import sanitize_url, validate_url

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PATROL_LIMIT = 8
MIN_PATROL_LIMIT = 1
MAX_PATROL_LIMIT = 15
DEFAULT_PATROL_DELAY_SECONDS = 1.5
MAX_ALERT_CHARS = 1899
FLAGGED_STATUSES = frozenset({"closed", "relocated", "paused"})
STATUS_BADGES = {
    "closed": "【閉店】",
    "relocated": "【移転】",
    "paused": "【掲載保留】",
}
DISCORD_WEBHOOK_HOSTS = frozenset({"discord.com", "discordapp.com"})
DISCORD_WEBHOOK_PATH_RE = re.compile(r"^/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9._-]+/?$")
DISCORD_API_BASE_URL = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://discord.com, 1.0)"
RAW_MENTION_RE = re.compile(r"<@[^>]+>")
MASS_MENTION_RE = re.compile(r"@+(everyone|here)", re.IGNORECASE)


def clamp_patrol_limit(value: int) -> int:
    return min(max(int(value), MIN_PATROL_LIMIT), MAX_PATROL_LIMIT)


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = str(env.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_non_negative_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = str(env.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    if not math.isfinite(parsed) or parsed < 0.0:
        return default
    return parsed


def _parse_non_negative_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("delay must be a non-negative number") from exc
    if not math.isfinite(value) or value < 0.0:
        raise argparse.ArgumentTypeError("delay must be a non-negative number")
    return value


def resolve_db_path(value: str | Path | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    source_env = os.environ if env is None else env
    raw = str(source_env.get("DB_PATH", "restaurants.sqlite3") if value is None else value).strip()
    path = Path(raw or "restaurants.sqlite3")
    if not path.is_absolute():
        path = BASE_DIR / path
    return path


def build_shop_map_url(
    public_map_url: str | None,
    public_web_url: str | None,
    restaurant_id: int,
) -> str | None:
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
    return sanitize_url(urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(pairs), parsed.fragment)))


def _sanitize_alert_text(value: object) -> str:
    text = str(value or "")
    text = RAW_MENTION_RE.sub("", text)
    text = MASS_MENTION_RE.sub(r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def format_patrol_alert_message(
    newly_flagged: Sequence[Mapping[str, Any]],
    *,
    public_map_url: str | None = None,
    public_web_url: str | None = None,
    max_chars: int = MAX_ALERT_CHARS,
) -> str:
    items: list[Mapping[str, Any]] = []
    for entry in newly_flagged:
        status = str(entry.get("status") or "").strip().lower()
        previous_status = str(entry.get("previous_status") or "").strip().lower()
        if status not in FLAGGED_STATUSES:
            continue
        if previous_status and previous_status == status:
            continue
        items.append(entry)

    if not items:
        return ""

    char_budget = max(80, min(int(max_chars), MAX_ALERT_CHARS))
    header = f"食べログ狀態異動通知：新發現 {len(items)} 間餐廳狀態更新"

    formatted_lines: list[str] = []
    for entry in items:
        status = str(entry.get("status") or "").strip().lower()
        badge = STATUS_BADGES[status]
        name = _sanitize_alert_text(entry.get("name")) or "未命名餐廳"
        area = _sanitize_alert_text(entry.get("area"))
        title = f"{badge}{name}（{area}）" if area else f"{badge}{name}"

        parts = [f"- {title}"]
        relocated_url = sanitize_url(entry.get("relocated_url")) if status == "relocated" else None
        if relocated_url:
            parts.append(f"新店頁: {relocated_url}")
        tabelog_url = sanitize_url(entry.get("tabelog_url"))
        if tabelog_url:
            parts.append(f"食べログ: {tabelog_url}")
        shop_id = entry.get("id")
        if isinstance(shop_id, int) and not isinstance(shop_id, bool):
            map_url = build_shop_map_url(public_map_url, public_web_url, shop_id)
            if map_url:
                parts.append(f"地圖: {map_url}")

        formatted_lines.append("｜".join(parts))

    lines = [header]
    total = len(formatted_lines)
    for idx, line in enumerate(formatted_lines):
        remaining_after = total - (idx + 1)
        footer = f"…其餘 {remaining_after} 間略過" if remaining_after > 0 else ""
        candidate = "\n".join([*lines, line])
        candidate_with_footer = f"{candidate}\n{footer}" if footer else candidate
        if len(candidate_with_footer) <= char_budget:
            lines.append(line)
            continue

        if idx == 0:
            reserve = len(header) + 1 + (len(footer) + 1 if footer else 0) + 1
            available = max(16, char_budget - reserve)
            lines.append(f"{line[:available].rstrip()}…")
            if footer:
                lines.append(footer)
        else:
            omitted = total - idx
            lines.append(f"…其餘 {omitted} 間略過")
        break

    result = "\n".join(lines)
    if len(result) > char_budget:
        result = f"{result[: char_budget - 1].rstrip()}…"
    return result


def validate_discord_webhook_url(url: str | None) -> str:
    try:
        validated = validate_url(url)
    except ValueError:
        raise ValueError("Invalid Discord webhook URL.") from None
    if not validated:
        raise ValueError("Invalid Discord webhook URL.")

    parsed = urlsplit(validated)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or hostname not in DISCORD_WEBHOOK_HOSTS
        or not DISCORD_WEBHOOK_PATH_RE.fullmatch(parsed.path)
    ):
        raise ValueError(
            "Invalid Discord webhook URL: must be an https:// discord.com or discordapp.com webhook endpoint."
        )
    return validated


def resolve_notify_channel_id(env: Mapping[str, str] | None = None) -> str | None:
    source_env = os.environ if env is None else env
    explicit = str(source_env.get("PATROL_NOTIFY_CHANNEL_ID", "") or "").strip()
    if explicit.isdigit() and int(explicit) > 0:
        return explicit

    raw_allowed = str(source_env.get("ALLOWED_TEXT_CHANNEL_IDS", "") or "")
    for token in raw_allowed.split(","):
        cleaned = token.strip()
        if cleaned.isdigit() and int(cleaned) > 0:
            return cleaned
    return None


def _post_discord_json(
    url: str,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str],
    transport_label: str,
    timeout: float = 10.0,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib_request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None and hasattr(response, "getcode"):
                status = response.getcode()
            if isinstance(status, int) and status >= 400:
                raise RuntimeError(f"Discord {transport_label} request failed (HTTP {status}).")
    except urllib_error.HTTPError as exc:
        raise RuntimeError(f"Discord {transport_label} request failed (HTTP {exc.code}).") from None
    except urllib_error.URLError as exc:
        reason_type = type(exc.reason).__name__ if exc.reason is not None else "URLError"
        raise RuntimeError(f"Discord {transport_label} network error ({reason_type}).") from None
    except OSError as exc:
        raise RuntimeError(f"Discord {transport_label} transport error ({type(exc).__name__}).") from None


def send_discord_webhook(webhook_url: str, message: str, *, timeout: float = 10.0) -> None:
    validated_url = validate_discord_webhook_url(webhook_url)
    payload = {
        "content": message,
        "allowed_mentions": {"parse": []},
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": DISCORD_USER_AGENT,
    }
    _post_discord_json(
        validated_url,
        payload,
        headers=headers,
        transport_label="webhook",
        timeout=timeout,
    )


def send_discord_channel_message(
    bot_token: str,
    channel_id: str,
    message: str,
    *,
    timeout: float = 10.0,
) -> None:
    clean_token = bot_token.strip()
    clean_channel = str(channel_id).strip()
    if not clean_token:
        raise ValueError("Discord bot token is required.")
    if not clean_channel.isdigit() or int(clean_channel) <= 0:
        raise ValueError("Discord notification channel ID must be a positive numeric ID.")

    url = f"{DISCORD_API_BASE_URL}/channels/{clean_channel}/messages"
    payload = {
        "content": message,
        "allowed_mentions": {"parse": []},
    }
    headers = {
        "Authorization": f"Bot {clean_token}",
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": DISCORD_USER_AGENT,
    }
    _post_discord_json(
        url,
        payload,
        headers=headers,
        transport_label="bot_api",
        timeout=timeout,
    )


def send_patrol_notification(
    message: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    if not message or not message.strip():
        return False, None

    source_env = os.environ if env is None else env
    webhook_url = str(source_env.get("PATROL_DISCORD_WEBHOOK_URL", "") or "").strip()
    if webhook_url:
        send_discord_webhook(webhook_url, message, timeout=timeout)
        return True, "webhook"

    discord_token = str(source_env.get("DISCORD_TOKEN", "") or "").strip()
    channel_id = resolve_notify_channel_id(source_env)
    if discord_token and channel_id:
        send_discord_channel_message(discord_token, channel_id, message, timeout=timeout)
        return True, "bot_api"

    return False, None


def _resolve_missing_coordinates(
    shop: Restaurant,
    *,
    google_maps_server_api_key: str = "",
) -> tuple[float, float] | None:
    if shop.latitude is not None and shop.longitude is not None:
        return None
    try:
        coords = extract_coordinates_from_google_maps_url(shop.google_maps_url)
    except Exception:
        coords = None
    if coords is not None:
        return coords

    if shop.tabelog_url:
        try:
            coords = fetch_tabelog_coordinates(shop.tabelog_url)
        except Exception:
            coords = None
        if coords is not None:
            return coords

    api_key = google_maps_server_api_key.strip()
    if api_key:
        query = extract_google_maps_query(shop.google_maps_url) or (
            f"{shop.name} {shop.area or ''}".strip() if shop.name else None
        )
        if query:
            try:
                return geocode_place_coordinates(query, api_key=api_key)
            except Exception:
                return None
    return None


def run_tabelog_patrol(
    db: RestaurantDB,
    *,
    limit: int = DEFAULT_PATROL_LIMIT,
    delay_seconds: float = DEFAULT_PATROL_DELAY_SECONDS,
    dry_run: bool = False,
    no_notify: bool = False,
    sleep_fn: Callable[[float], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    source_env = os.environ if env is None else env
    safe_limit = clamp_patrol_limit(limit)
    safe_delay = float(delay_seconds)
    if not math.isfinite(safe_delay) or safe_delay < 0.0:
        raise ValueError("delay_seconds must be a non-negative finite number")

    google_maps_server_api_key = str(source_env.get("GOOGLE_MAPS_SERVER_API_KEY", "") or "").strip()
    public_map_url = str(source_env.get("PUBLIC_MAP_URL", "") or "").strip()
    public_web_url = str(source_env.get("PUBLIC_WEB_URL", "") or "").strip()

    shops = db.restaurants_for_tabelog_patrol(limit=safe_limit)
    closed_list: list[dict[str, Any]] = []
    relocated_list: list[dict[str, Any]] = []
    paused_list: list[dict[str, Any]] = []
    newly_flagged: list[dict[str, Any]] = []
    coords_updated: list[dict[str, Any]] = []
    hours_updated: list[dict[str, Any]] = []
    changed = 0
    unknown_count = 0

    for index, shop in enumerate(shops):
        if index > 0 and safe_delay > 0.0:
            (sleep_fn or time.sleep)(safe_delay)

        result = check_tabelog_status(shop.tabelog_url)
        previous_status = getattr(shop, "tabelog_status", None) or "open"
        next_status = previous_status if result.status == "unknown" else result.status
        status_changed = next_status != previous_status
        if status_changed:
            changed += 1
        if result.status == "unknown":
            unknown_count += 1

        lat_arg: float | None | object = DB_UNSET
        lng_arg: float | None | object = DB_UNSET
        if shop.latitude is None or shop.longitude is None:
            coords = _resolve_missing_coordinates(
                shop,
                google_maps_server_api_key=google_maps_server_api_key,
            )
            if coords is not None:
                lat_arg, lng_arg = coords
                coords_updated.append(
                    {
                        "id": shop.id,
                        "name": shop.name,
                        "latitude": coords[0],
                        "longitude": coords[1],
                    }
                )

        hours_json_arg: str | None | object = (
            shop.business_hours_json if shop.business_hours_json else DB_UNSET
        )
        if not shop.business_hours_json and shop.business_hours_text:
            serialized = serialize_business_hours(shop.business_hours_text)
            if serialized:
                hours_json_arg = serialized
                hours_updated.append({"id": shop.id, "name": shop.name})

        if not dry_run:
            checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.update_restaurant(
                restaurant_id=shop.id,
                name=shop.name,
                category=shop.category,
                area=shop.area,
                tabelog_url=shop.tabelog_url,
                google_maps_url=shop.google_maps_url,
                comments=None,
                keywords=shop.tags or shop.keywords,
                recommended_by=shop.recommended_by,
                image_url=shop.image_url,
                business_hours_text=shop.business_hours_text,
                business_hours_updated_at=shop.business_hours_updated_at,
                visit_status=DB_UNSET,
                latitude=lat_arg,
                longitude=lng_arg,
                business_hours_json=hours_json_arg,
                tabelog_status=next_status,
                tabelog_status_checked_at=checked_at,
            )

        item: dict[str, Any] = {
            "id": shop.id,
            "name": shop.name,
            "area": shop.area,
            "tabelog_url": sanitize_url(shop.tabelog_url),
            "previous_status": previous_status,
            "status": next_status,
            "changed": status_changed,
            "badge_text": result.badge_text,
        }
        safe_relocated_url = sanitize_url(result.relocated_url)
        if safe_relocated_url:
            item["relocated_url"] = safe_relocated_url

        if result.status == "closed":
            closed_list.append(item)
        elif result.status == "relocated":
            relocated_list.append(item)
        elif result.status == "paused":
            paused_list.append(item)

        if status_changed and next_status in FLAGGED_STATUSES:
            newly_flagged.append(item)

    alert_message = format_patrol_alert_message(
        newly_flagged,
        public_map_url=public_map_url,
        public_web_url=public_web_url,
    )
    notified = False
    notify_transport: str | None = None
    notify_error: str | None = None

    if newly_flagged and alert_message and not dry_run and not no_notify:
        try:
            notified, notify_transport = send_patrol_notification(
                alert_message,
                env=source_env,
            )
        except (ValueError, RuntimeError) as exc:
            notify_error = str(exc)

    return {
        "checked": len(shops),
        "changed": changed,
        "unknown": unknown_count,
        "dry_run": bool(dry_run),
        "closed": closed_list,
        "relocated": relocated_list,
        "paused": paused_list,
        "newly_flagged": newly_flagged,
        "coords_updated": coords_updated,
        "hours_updated": hours_updated,
        "alert_message": alert_message or None,
        "notified": notified,
        "notify_transport": notify_transport,
        "notify_error": notify_error,
    }


def format_cli_summary(summary: Mapping[str, Any]) -> str:
    mode = " [dry-run]" if summary.get("dry_run") else ""
    lines = [
        (
            f"Tabelog patrol complete{mode}: "
            f"checked={summary.get('checked', 0)} "
            f"changed={summary.get('changed', 0)} "
            f"newly_flagged={len(summary.get('newly_flagged') or ())} "
            f"coords_updated={len(summary.get('coords_updated') or ())} "
            f"hours_updated={len(summary.get('hours_updated') or ())} "
            f"notified={summary.get('notified', False)}"
        )
    ]
    alert_message = summary.get("alert_message")
    if alert_message and summary.get("dry_run"):
        lines.append("Notification preview:")
        lines.append(str(alert_message))
    if summary.get("notify_error"):
        lines.append(f"Notification skipped due to error: {summary['notify_error']}")
    return "\n".join(lines)


def build_parser(env: Mapping[str, str] | None = None) -> argparse.ArgumentParser:
    source_env = os.environ if env is None else env
    default_limit = clamp_patrol_limit(_env_int(source_env, "PATROL_LIMIT", DEFAULT_PATROL_LIMIT))
    default_delay = _env_non_negative_float(
        source_env,
        "PATROL_DELAY_SECONDS",
        DEFAULT_PATROL_DELAY_SECONDS,
    )

    parser = argparse.ArgumentParser(
        description="Run low-frequency Tabelog status patrol and send idempotent Discord alerts."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=default_limit,
        help=f"Maximum restaurants to check per run (clamped to {MIN_PATROL_LIMIT}..{MAX_PATROL_LIMIT}; default: {default_limit}).",
    )
    parser.add_argument(
        "--delay",
        type=_parse_non_negative_float,
        default=default_delay,
        help=f"Delay in seconds between restaurant requests (default: {default_delay}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check shops and preview alert output without committing DB updates or notifying Discord.",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Persist DB updates without sending Discord notifications.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print patrol summary as JSON to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    if load_dotenv is not None:
        load_dotenv(BASE_DIR / ".env")

    parser = build_parser(os.environ)
    args = parser.parse_args(argv)

    db = RestaurantDB(str(resolve_db_path(env=os.environ)))
    summary = run_tabelog_patrol(
        db,
        limit=args.limit,
        delay_seconds=args.delay,
        dry_run=args.dry_run,
        no_notify=args.no_notify,
        env=os.environ,
    )

    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(format_cli_summary(summary))

    if summary.get("notify_error"):
        print(f"Warning: {summary['notify_error']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
