from __future__ import annotations

"""Discord 食べログ Bot 的管理後台。

這個檔案是一個獨立的 FastAPI 小網站，和 Discord bot 共用同一份
SQLite 資料庫。它的目標不是取代 Discord 操作，而是補上管理者常用功能：
- 查看所有餐廳
- 搜尋、分類、地區篩選
- 編輯餐廳資料
- 刪除錯誤餐廳
- 追加評論
- 一鍵同步 Google Sheet

啟動方式：
    uvicorn admin_app:app --host 127.0.0.1 --port 8000
"""

import os
import re
import hashlib
import hmac
import html
import ipaddress
import logging
import math
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, Security
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool

from db import (
    Restaurant,
    RestaurantComment,
    RestaurantDB,
    VALID_TABELOG_STATUSES,
    VALID_VISIT_STATUSES,
    _UNSET,
    normalize_tabelog_status,
    normalize_visit_status,
)
from extractor import (
    _is_short_google_maps_url,
    check_tabelog_status,
    extract_coordinates_from_google_maps_url,
    extract_google_maps_query,
    fetch_tabelog_business_hours,
    fetch_tabelog_coordinates,
    fetch_tabelog_price_info,
    geocode_place_coordinates,
    resolve_google_maps_url,
)
from hours_parser import (
    TOKYO_TZ,
    deserialize_business_hours,
    is_open_at,
    is_open_on_sunday,
)
from ingest_service import (
    DEFAULT_PUBLIC_BASE_URL,
    IngestErrorResponse,
    PartnerIngestPayload,
    PartnerIngestResponse,
    SlidingWindowRateLimiter,
    authenticate_bearer_token,
    ingest_partner_restaurant,
    parse_ingest_api_keys,
    parse_rate_limit_per_minute,
)
from sheets_sync import read_restaurants_from_sheet, sync_restaurants_to_sheet
from url_utils import sanitize_url, validate_url


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_PATH_VALUE = os.getenv("DB_PATH", "restaurants.sqlite3")
DB_PATH = Path(DB_PATH_VALUE)
if not DB_PATH.is_absolute():
    DB_PATH = BASE_DIR / DB_PATH

GOOGLE_SHEETS_ID = os.getenv("GOOGLE_SHEETS_ID", "").strip()
GOOGLE_SERVICE_ACCOUNT_FILE_VALUE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
GOOGLE_SERVICE_ACCOUNT_FILE = (
    Path(GOOGLE_SERVICE_ACCOUNT_FILE_VALUE) if GOOGLE_SERVICE_ACCOUNT_FILE_VALUE else None
)
if GOOGLE_SERVICE_ACCOUNT_FILE and not GOOGLE_SERVICE_ACCOUNT_FILE.is_absolute():
    GOOGLE_SERVICE_ACCOUNT_FILE = BASE_DIR / GOOGLE_SERVICE_ACCOUNT_FILE
GOOGLE_SHEETS_WORKSHEET = os.getenv("GOOGLE_SHEETS_WORKSHEET", "restaurants").strip() or "restaurants"
GOOGLE_MY_MAPS_URL = os.getenv("GOOGLE_MY_MAPS_URL", "").strip()
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
GOOGLE_MAPS_SERVER_API_KEY = os.getenv("GOOGLE_MAPS_SERVER_API_KEY", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip()
if not SESSION_SECRET:
    SESSION_SECRET = secrets.token_hex(32)
    logging.getLogger(__name__).warning("未設定 SESSION_SECRET，使用暫時金鑰；重啟後管理登入將失效。")
SESSION_COOKIE = "tabelog_admin_session"
SESSION_TTL = 12 * 60 * 60
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_FAILURES = 5
login_attempts: dict[str, tuple[list[float], float]] = {}
login_lock = threading.Lock()
ingest_rate_limiter = SlidingWindowRateLimiter()
BACKUP_DIR_VALUE = os.getenv("BACKUP_DIR", "backups").strip() or "backups"
BACKUP_DIR = Path(BACKUP_DIR_VALUE)
if not BACKUP_DIR.is_absolute():
    BACKUP_DIR = BASE_DIR / BACKUP_DIR
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "14"))
UPLOAD_DIR_VALUE = os.getenv("UPLOAD_DIR", "uploads").strip() or "uploads"
UPLOAD_DIR = Path(UPLOAD_DIR_VALUE)
if not UPLOAD_DIR.is_absolute():
    UPLOAD_DIR = BASE_DIR / UPLOAD_DIR
RESTAURANT_IMAGE_DIR = UPLOAD_DIR / "restaurants"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

db = RestaurantDB(str(DB_PATH))
app = FastAPI(title="Discord 食べログ Bot Admin", docs_url=None, redoc_url=None, openapi_url=None)
RESTAURANT_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.middleware("http")
async def uploads_nosniff(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/uploads/", "/static/")):
        response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


class RestaurantPayload(BaseModel):
    """前端送來的餐廳編輯資料。"""

    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    area: str | None = None
    tabelog_url: str | None = None
    google_maps_url: str | None = None
    image_url: str | None = None
    recommended_by: str | None = None
    comments: str | None = None
    keywords: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    lunch_budget_text: str | None = None
    lunch_budget_min: int | None = None
    lunch_budget_max: int | None = None
    dinner_budget_text: str | None = None
    dinner_budget_min: int | None = None
    dinner_budget_max: int | None = None
    business_hours_text: str | None = None
    visit_status: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    tabelog_status: str | None = None
    business_hours_json: str | None = None

    @field_validator("tabelog_url", "google_maps_url")
    @classmethod
    def validate_link(cls, value: str | None) -> str | None:
        return validate_url(value)

    @field_validator("image_url")
    @classmethod
    def validate_image(cls, value: str | None) -> str | None:
        return validate_url(value, image=True)


class EnrichPricesPayload(BaseModel):
    limit: int = Field(default=5, ge=1, le=20)


class CommentPayload(BaseModel):
    """前端送來的追加評論資料。"""

    comment: str = Field(min_length=1)
    created_by: str = "Admin"


def comment_to_dict(comment, *, internal: bool = False) -> dict:
    """Convert a normalized comment row to JSON."""

    result = {
        "id": comment.id,
        "restaurant_id": comment.restaurant_id,
        "comment": comment.comment,
        "created_by": comment.created_by,
        "created_at": comment.created_at,
        "source_message_id": comment.source_message_id,
    }
    if internal:
        return result
    return public_fields(result)


def current_tokyo_now() -> datetime:
    """Return the current Asia/Tokyo timestamp (patchable in tests)."""

    return datetime.now(TOKYO_TZ)


def restaurant_to_dict(
    restaurant: Restaurant,
    *,
    internal: bool = False,
    preloaded_comments: list[RestaurantComment] | None = None,
) -> dict:
    """把 dataclass 轉成 JSON-friendly dict。"""

    comments = db.comments_for(restaurant.id) if preloaded_comments is None else preloaded_comments
    if restaurant.tabelog_status == "closed":
        open_now_flag: bool | None = False
        open_sunday_flag: bool | None = False
    else:
        schedule = deserialize_business_hours(
            restaurant.business_hours_json,
            restaurant.business_hours_text,
        )
        open_now_flag = is_open_at(schedule, current_tokyo_now())
        open_sunday_flag = is_open_on_sunday(schedule)
    result = {
        "id": restaurant.id,
        "name": restaurant.name,
        "category": restaurant.category,
        "area": restaurant.area,
        "tabelog_url": restaurant.tabelog_url,
        "google_maps_url": restaurant.google_maps_url,
        "image_url": restaurant.image_url,
        "comments": restaurant.comments,
        "keywords": restaurant.keywords,
        "tags": restaurant.tags,
        "comment_items": [comment_to_dict(comment, internal=internal) for comment in comments],
        "source_channel_id": restaurant.source_channel_id,
        "source_message_id": restaurant.source_message_id,
        "created_by": restaurant.created_by,
        "recommended_by": restaurant.recommended_by,
        "created_at": restaurant.created_at,
        "lunch_budget_text": restaurant.lunch_budget_text,
        "lunch_budget_min": restaurant.lunch_budget_min,
        "lunch_budget_max": restaurant.lunch_budget_max,
        "dinner_budget_text": restaurant.dinner_budget_text,
        "dinner_budget_min": restaurant.dinner_budget_min,
        "dinner_budget_max": restaurant.dinner_budget_max,
        "price_updated_at": restaurant.price_updated_at,
        "business_hours_text": restaurant.business_hours_text,
        "business_hours_updated_at": restaurant.business_hours_updated_at,
        "visit_status": restaurant.visit_status,
        "latitude": restaurant.latitude,
        "longitude": restaurant.longitude,
        "business_hours_json": restaurant.business_hours_json,
        "tabelog_status": restaurant.tabelog_status,
        "tabelog_status_checked_at": restaurant.tabelog_status_checked_at,
        "is_open_now": open_now_flag,
        "is_open_sunday": open_sunday_flag,
    }
    if internal:
        return result
    public = public_fields(result)
    # append_comment historically mirrors creator metadata into generated legacy headers.
    # Only the public projection redacts that metadata; DB/admin keep the exact original.
    public["comments"] = re.sub(r"(?m)^追加評論（[^\r\n]*）：", "追加評論：", restaurant.comments)
    return public


def public_fields(data: dict) -> dict:
    return {key: value for key, value in data.items()
            if key not in {"source_channel_id", "source_message_id", "created_by"}}


def session_signature(payload: str) -> str:
    # Changing the admin password also invalidates existing sessions.
    key = hmac.new(SESSION_SECRET.encode(), ADMIN_PASSWORD.encode(), hashlib.sha256).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def is_admin_authenticated(request: Request) -> bool:
    if not ADMIN_PASSWORD:
        return False
    token = request.cookies.get(SESSION_COOKIE, "")
    try:
        expires, nonce, signature = token.split(".")
        payload = f"{expires}.{nonce}"
        now = time.time()
        return (now < int(expires) <= now + SESSION_TTL
                and len(nonce) == 64
                and hmac.compare_digest(signature, session_signature(payload)))
    except (ValueError, TypeError, OverflowError):
        return False


def require_admin(request: Request) -> None:
    """保護會修改資料的 API。

    公開頁只能讀資料；編輯、刪除、匯入、同步都需要管理密碼。
    密碼放在 .env 的 ADMIN_PASSWORD，不寫進 GitHub。
    """

    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=403, detail="尚未設定 ADMIN_PASSWORD")
    if not is_admin_authenticated(request):
        raise HTTPException(status_code=401, detail="請先登入管理後台，或登入已過期。")


class LoginPayload(BaseModel):
    password: str


def is_loopback_peer(request: Request) -> bool:
    try:
        return bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        return False


def login_client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    # Only trust forwarded addresses from a local reverse proxy; use its last hop.
    if is_loopback_peer(request) and request.headers.get("x-forwarded-for"):
        forwarded = request.headers["x-forwarded-for"].split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return host


@app.post("/api/admin/login")
def admin_login(payload: LoginPayload, request: Request, response: Response) -> dict:
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=403, detail="尚未設定 ADMIN_PASSWORD")
    now = time.monotonic()
    ip = login_client_ip(request)
    with login_lock:
        for key, (failures, until) in list(login_attempts.items()):
            if until <= now and (not failures or failures[-1] <= now - LOGIN_WINDOW):
                del login_attempts[key]
        failures, until = login_attempts.get(ip, ([], 0))
        if until > now:
            raise HTTPException(status_code=429, detail="登入失敗次數過多，請於 15 分鐘後再試。",
                                headers={"Retry-After": str(math.ceil(until - now))})
        failures = [attempt for attempt in failures if attempt > now - LOGIN_WINDOW]
        if not hmac.compare_digest(payload.password.encode(), ADMIN_PASSWORD.encode()):
            failures.append(now)
            until = now + LOGIN_WINDOW if len(failures) >= LOGIN_MAX_FAILURES else 0
            login_attempts[ip] = (failures, until)
            if until:
                raise HTTPException(status_code=429, detail="登入失敗次數過多，請於 15 分鐘後再試。",
                                    headers={"Retry-After": str(LOGIN_WINDOW)})
            raise HTTPException(status_code=401, detail="管理密碼錯誤")
        login_attempts.pop(ip, None)
    signed_payload = f"{int(time.time()) + SESSION_TTL}.{secrets.token_hex(32)}"
    response.set_cookie(SESSION_COOKIE, f"{signed_payload}.{session_signature(signed_payload)}",
                        max_age=SESSION_TTL, httponly=True, samesite="strict", path="/",
                        secure=request.url.scheme == "https" or
                        (is_loopback_peer(request) and
                         request.headers.get("x-forwarded-proto", "").lower() == "https"))
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@app.post("/api/admin/logout")
def admin_logout(response: Response) -> dict:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """公開只讀頁。"""

    return PUBLIC_HTML


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> RedirectResponse:
    """Public stamp favicon, including browsers requesting the conventional path."""
    return RedirectResponse("/static/favicon.svg", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/map", response_class=HTMLResponse)
def map_index() -> str:
    """公開地圖頁。"""

    return (
        MAP_HTML.replace("__MY_MAPS_EMBED_URL__", my_maps_embed_url(GOOGLE_MY_MAPS_URL))
        .replace("__GOOGLE_MAPS_API_KEY__", html.escape(GOOGLE_MAPS_API_KEY, quote=True))
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_index(request: Request) -> HTMLResponse:
    """管理後台首頁。

    HTML 從 templates 載入，CSS 與 JavaScript 由 static 提供。
    """

    return HTMLResponse(ADMIN_HTML if is_admin_authenticated(request) else ADMIN_LOGIN_HTML,
                        headers={"Cache-Control": "no-store"})


@app.get("/api/admin/status")
def admin_status(request: Request, response: Response) -> dict:
    """讓前端知道管理密碼是否已設定。"""

    response.headers["Cache-Control"] = "no-store"
    return {"password_configured": bool(ADMIN_PASSWORD), "authenticated": is_admin_authenticated(request)}


@app.post("/api/admin/check")
def admin_check(_: None = Depends(require_admin)) -> dict:
    """檢查管理密碼。"""

    return {"ok": True}


def require_ingest_partner(request: Request) -> str:
    """Authenticate external partner Bearer token and enforce sliding-window rate limits."""

    configured_keys = parse_ingest_api_keys(os.getenv("INGEST_API_KEYS", ""))
    if not configured_keys:
        raise HTTPException(
            status_code=503,
            detail="尚未設定 INGEST_API_KEYS，合作夥伴寫入 API 目前未啟用。",
        )
    partner = authenticate_bearer_token(
        request.headers.get("authorization"),
        configured_keys,
    )
    if not partner:
        raise HTTPException(
            status_code=401,
            detail="缺少或無效的 Bearer Token。",
            headers={"WWW-Authenticate": "Bearer"},
        )
    limit = parse_rate_limit_per_minute(os.getenv("INGEST_RATE_LIMIT_PER_MINUTE"))
    client_ip = login_client_ip(request)
    allowed, retry_after = ingest_rate_limiter.check_and_record(
        [f"partner:{partner}", f"ip:{client_ip}"],
        limit=limit,
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="寫入請求過於頻繁，請稍後再試。",
            headers={"Retry-After": str(retry_after)},
        )
    return partner


PARTNER_OPENAPI_TITLE = "TC 的食事筆記 - Partner Ingest API"
PARTNER_DOCS_TITLE = "TC 的食事筆記 - Partner Ingest API Docs"
PARTNER_OPENAPI_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "X-Content-Type-Options": "nosniff",
}


def resolve_partner_openapi_base_url() -> str:
    """Resolve the canonical public HTTPS server URL advertised in the partner OpenAPI schema."""

    return (
        os.getenv("PUBLIC_BASE_URL", "").strip()
        or os.getenv("PUBLIC_WEB_URL", "").strip()
        or DEFAULT_PUBLIC_BASE_URL
    ).rstrip("/")


def build_partner_openapi_schema(public_base_url: str = DEFAULT_PUBLIC_BASE_URL) -> dict[str, Any]:
    """Build a strictly scoped OpenAPI 3.1.0 schema containing only POST /api/v1/ingest/restaurants."""

    clean_base_url = (public_base_url or DEFAULT_PUBLIC_BASE_URL).strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    bearer_scheme = HTTPBearer(
        scheme_name="PartnerBearerAuth",
        description="合作夥伴專屬 Bearer Token（對應伺服器 `.env` 的 `INGEST_API_KEYS` 設定）。",
    )
    router = APIRouter()

    @router.post(
        "/api/v1/ingest/restaurants",
        operation_id="ingestPartnerRestaurant",
        tags=["Partner Ingest"],
        summary="寫入或冪等更新單筆餐廳資料",
        description=(
            "提供可信任合作夥伴寫入結構化餐廳資料，全程零 OpenAI 呼叫，預設靜默入庫（`notify_discord: false`）。\n\n"
            "依序以正規化 `tabelog_url` → `google_place_id` → 正規化 `instagram_url` → `(name, area)` "
            "進行多鍵冪等比對，並自動執行車站地區正規化、Google Places 缺漏補齊與受信任白名單圖片快取。"
        ),
        status_code=201,
        response_model=PartnerIngestResponse,
        responses={
            200: {
                "model": PartnerIngestResponse,
                "description": "命中既有餐廳並完成更新（`action: \"updated\"`）或冪等無異動（`action: \"unchanged\"`）。",
            },
            201: {
                "model": PartnerIngestResponse,
                "description": "新建立一間餐廳（`action: \"created\"`）。",
            },
            400: {
                "model": IngestErrorResponse,
                "description": "請求內容不是有效的 JSON 語法。",
            },
            401: {
                "model": IngestErrorResponse,
                "description": "缺少或無效的 `Authorization: Bearer` Token。",
                "headers": {
                    "WWW-Authenticate": {
                        "description": "要求使用 Bearer 驗證方案。",
                        "schema": {"type": "string", "examples": ["Bearer"]},
                    }
                },
            },
            403: {
                "model": IngestErrorResponse,
                "description": "`notify_discord` 為 `true` 且指定的 `discord_channel_id` 不在允許頻道名單內。",
            },
            429: {
                "model": IngestErrorResponse,
                "description": "超過每分鐘滑動視窗限流上限（依合作夥伴與來源 IP 各自計算）。",
                "headers": {
                    "Retry-After": {
                        "description": "建議重試前等待的秒數。",
                        "schema": {"type": "integer", "minimum": 1, "examples": [15]},
                    }
                },
            },
            503: {
                "model": IngestErrorResponse,
                "description": "伺服器尚未設定 `INGEST_API_KEYS`，合作夥伴寫入 API 目前未啟用。",
            },
        },
    )
    def _partner_ingest_schema_stub(
        payload: PartnerIngestPayload,
        _: HTTPAuthorizationCredentials = Security(bearer_scheme),
    ) -> PartnerIngestResponse:
        raise NotImplementedError

    return get_openapi(
        title=PARTNER_OPENAPI_TITLE,
        version="1.0.0",
        openapi_version="3.1.0",
        description=(
            "TC 的食事筆記（Discord 餐廳記憶系統）對外合作夥伴餐廳寫入 API 規格。\n\n"
            "- **認證方式**：獨立 `Authorization: Bearer <token>`（`INGEST_API_KEYS`）\n"
            "- **限流機制**：依合作夥伴與來源 IP 計算每分鐘滑動視窗上限，超額回傳 `429` 與 `Retry-After`\n"
            "- **零 OpenAI 與預設靜默**：不觸發 LLM 呼叫，僅在 `notify_discord: true` 時發送無提及 Discord Embed"
        ),
        routes=router.routes,
        servers=[{"url": clean_base_url, "description": "正式環境 HTTPS 伺服器"}],
    )


def partner_docs_csp(public_base_url: str) -> str:
    """Build a scoped Content-Security-Policy for Swagger UI on /api/v1/docs only."""

    parsed = urlparse(public_base_url)
    connect_sources = ["'self'"]
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in connect_sources:
            connect_sources.append(origin)
    return (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
        "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' https://cdn.jsdelivr.net data:; "
        f"connect-src {' '.join(connect_sources)}; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )


@app.get("/api/v1/openapi.json")
def partner_openapi_json() -> JSONResponse:
    """Serve the strictly scoped OpenAPI 3.1.0 JSON schema for external partners."""

    schema = build_partner_openapi_schema(resolve_partner_openapi_base_url())
    return JSONResponse(content=schema, headers=PARTNER_OPENAPI_CORS_HEADERS)


@app.options("/api/v1/openapi.json")
def partner_openapi_options() -> Response:
    """Allow CORS preflight for read-only OpenAPI schema discovery tools."""

    return Response(status_code=204, headers=PARTNER_OPENAPI_CORS_HEADERS)


@app.get("/api/v1/docs", response_class=HTMLResponse)
def partner_swagger_ui() -> HTMLResponse:
    """Serve Swagger UI backed exclusively by /api/v1/openapi.json."""

    response = get_swagger_ui_html(
        openapi_url="/api/v1/openapi.json",
        title=PARTNER_DOCS_TITLE,
        swagger_favicon_url="/static/favicon.svg",
    )
    response.headers["Content-Security-Policy"] = partner_docs_csp(resolve_partner_openapi_base_url())
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.post("/api/v1/ingest/restaurants")
async def ingest_partner_restaurant_endpoint(
    request: Request,
    partner: str = Depends(require_ingest_partner),
) -> JSONResponse:
    """Zero-OpenAI authenticated partner ingestion endpoint."""

    try:
        raw_body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="請求內容必須為有效的 JSON 物件。")
    if not isinstance(raw_body, dict):
        raise HTTPException(status_code=422, detail="請求內容必須為 JSON 物件。")
    try:
        payload = PartnerIngestPayload.model_validate(raw_body)
    except ValidationError as exc:
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})

    public_base_url = (
        os.getenv("PUBLIC_BASE_URL", "").strip()
        or os.getenv("PUBLIC_WEB_URL", "").strip()
        or str(request.base_url)
    ).rstrip("/")
    server_api_key = os.getenv("GOOGLE_MAPS_SERVER_API_KEY", "").strip() or GOOGLE_MAPS_SERVER_API_KEY

    outcome = await run_in_threadpool(
        ingest_partner_restaurant,
        db=db,
        payload=payload,
        partner_name=partner,
        public_base_url=public_base_url,
        env=os.environ,
        serialize_public_restaurant=lambda item: restaurant_to_dict(item, internal=False),
        cleanup_unused_image=cleanup_local_image,
        google_maps_server_api_key=server_api_key,
    )
    return JSONResponse(
        status_code=outcome.status_code,
        content=outcome.body,
        headers={"Cache-Control": "no-store"},
    )


def parse_visit_status_filter(visit_status: str | None) -> str | None:
    """Validate optional visit_status query filter."""

    if visit_status is None:
        return None
    key = visit_status.strip().lower()
    if not key:
        return None
    if key not in VALID_VISIT_STATUSES:
        raise HTTPException(status_code=400, detail="無效的探店狀態，只支援 wishlist 或 visited")
    return key


@app.get("/api/restaurants")
def list_restaurants(
    keyword: str = "",
    area: str = "",
    category: str = "",
    visit_status: str | None = None,
    open_now: bool = False,
    open_sunday: bool = False,
) -> dict:
    """回傳餐廳列表，支援關鍵字、地區、分類、探店狀態與營業時段篩選。"""

    return restaurant_list(
        keyword,
        area,
        category,
        visit_status=visit_status,
        open_now=open_now,
        open_sunday=open_sunday,
    )


def restaurant_list(
    keyword: str,
    area: str,
    category: str,
    visit_status: str | None = None,
    open_now: bool = False,
    open_sunday: bool = False,
    *,
    internal: bool = False,
) -> dict:
    """Share list filters while keeping internal serialization explicit."""
    normalized_visit = parse_visit_status_filter(visit_status)
    if keyword.strip():
        restaurants = db.search(keyword, limit=200, visit_status=normalized_visit)
    else:
        restaurants = db.all()
        if normalized_visit:
            restaurants = [
                restaurant for restaurant in restaurants if restaurant.visit_status == normalized_visit
            ]
    if area:
        restaurants = [restaurant for restaurant in restaurants if (restaurant.area or "") == area]
    if category:
        restaurants = [restaurant for restaurant in restaurants if restaurant.category == category]
    comments_by_id = db.comments_for_many(restaurant.id for restaurant in restaurants)
    items = [
        restaurant_to_dict(
            restaurant,
            internal=internal,
            preloaded_comments=comments_by_id.get(restaurant.id, []),
        )
        for restaurant in restaurants
    ]
    if open_now:
        items = [item for item in items if item["is_open_now"] is True]
    if open_sunday:
        items = [item for item in items if item["is_open_sunday"] is True]
    return {
        "restaurants": items,
        "areas": db.areas(),
        "categories": db.categories(),
        "tags": db.all_tags(),
    }


@app.get("/api/admin/restaurants")
def admin_list_restaurants(
    response: Response,
    keyword: str = "",
    area: str = "",
    category: str = "",
    visit_status: str | None = None,
    open_now: bool = False,
    open_sunday: bool = False,
    _: None = Depends(require_admin),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return restaurant_list(
        keyword,
        area,
        category,
        visit_status=visit_status,
        open_now=open_now,
        open_sunday=open_sunday,
        internal=True,
    )


@app.get("/api/admin/restaurants/{restaurant_id}")
def admin_get_restaurant(restaurant_id: int, response: Response,
                         _: None = Depends(require_admin)) -> dict:
    restaurant = db.get(restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    response.headers["Cache-Control"] = "no-store"
    return restaurant_to_dict(restaurant, internal=True)


@app.get("/api/restaurants/{restaurant_id}")
def get_restaurant(restaurant_id: int) -> dict:
    """取得單一餐廳。"""

    restaurant = db.get(restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    return restaurant_to_dict(restaurant)


@app.get("/api/restaurants/{restaurant_id}/comments")
def list_restaurant_comments(restaurant_id: int) -> dict:
    """取得單一餐廳的正式評論列。"""

    if not db.get(restaurant_id):
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    return {
        "comments": [comment_to_dict(comment) for comment in db.comments_for(restaurant_id)]
    }


@app.put("/api/restaurants/{restaurant_id}")
def update_restaurant(
    restaurant_id: int,
    payload: RestaurantPayload,
    _: None = Depends(require_admin),
) -> dict:
    """更新餐廳資料。"""

    fields_set = payload.model_fields_set
    visit_status_arg: str | object = _UNSET
    if "visit_status" in fields_set and payload.visit_status is not None:
        key = payload.visit_status.strip().lower()
        if key not in VALID_VISIT_STATUSES:
            raise HTTPException(status_code=400, detail="無效的探店狀態，只支援 wishlist 或 visited")
        visit_status_arg = key

    tabelog_status_arg: str | object = _UNSET
    if "tabelog_status" in fields_set and payload.tabelog_status is not None:
        key = payload.tabelog_status.strip().lower()
        if key not in VALID_TABELOG_STATUSES:
            raise HTTPException(status_code=400, detail="無效的食べログ狀態")
        tabelog_status_arg = key

    lat_arg: float | None | object = _UNSET
    lng_arg: float | None | object = _UNSET
    has_lat = "latitude" in fields_set
    has_lng = "longitude" in fields_set
    if has_lat or has_lng:
        if has_lat != has_lng or (payload.latitude is None) != (payload.longitude is None):
            raise HTTPException(status_code=400, detail="緯度與經度必須同時填寫或同時清空")
        if payload.latitude is not None and payload.longitude is not None:
            if not (math.isfinite(payload.latitude) and math.isfinite(payload.longitude)):
                raise HTTPException(status_code=400, detail="緯度與經度必須為有效數值")
            if not (-90.0 <= payload.latitude <= 90.0) or not (-180.0 <= payload.longitude <= 180.0):
                raise HTTPException(status_code=400, detail="緯度須介於 -90 到 90，經度須介於 -180 到 180")
            lat_arg = float(payload.latitude)
            lng_arg = float(payload.longitude)
        else:
            lat_arg = None
            lng_arg = None

    business_hours_json_arg: str | None | object = (
        payload.business_hours_json if "business_hours_json" in fields_set else _UNSET
    )

    previous = db.get(restaurant_id)
    restaurant = db.update_restaurant(
        restaurant_id=restaurant_id,
        name=payload.name,
        category=payload.category,
        area=payload.area,
        tabelog_url=payload.tabelog_url,
        google_maps_url=payload.google_maps_url,
        image_url=payload.image_url,
        recommended_by=payload.recommended_by,
        comments=payload.comments,
        keywords=payload.tags or payload.keywords,
        lunch_budget_text=payload.lunch_budget_text,
        lunch_budget_min=payload.lunch_budget_min,
        lunch_budget_max=payload.lunch_budget_max,
        dinner_budget_text=payload.dinner_budget_text,
        dinner_budget_min=payload.dinner_budget_min,
        dinner_budget_max=payload.dinner_budget_max,
        business_hours_text=payload.business_hours_text,
        business_hours_updated_at="manual" if payload.business_hours_text else None,
        price_updated_at="manual",
        visit_status=visit_status_arg,
        latitude=lat_arg,
        longitude=lng_arg,
        tabelog_status=tabelog_status_arg,
        business_hours_json=business_hours_json_arg,
    )
    if not restaurant:
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    if previous and previous.image_url != restaurant.image_url:
        cleanup_local_image(previous.image_url)
    return restaurant_to_dict(restaurant, internal=True)


@app.delete("/api/restaurants/{restaurant_id}")
def delete_restaurant(
    restaurant_id: int,
    _: None = Depends(require_admin),
) -> dict:
    """刪除餐廳。"""

    restaurant = db.get(restaurant_id)
    if not restaurant or not db.delete_restaurant(restaurant_id):
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    cleanup_local_image(restaurant.image_url)
    return {"ok": True}


@app.post("/api/restaurants/{restaurant_id}/comments")
def append_comment(
    restaurant_id: int,
    payload: CommentPayload,
    _: None = Depends(require_admin),
) -> dict:
    """追加評論到指定餐廳。"""

    restaurant = db.append_comment(
        restaurant_id=restaurant_id,
        comment=payload.comment,
        created_by=payload.created_by,
    )
    if not restaurant:
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    return restaurant_to_dict(restaurant, internal=True)


@app.post("/api/restaurants/{restaurant_id}/image")
async def upload_restaurant_image(
    restaurant_id: int,
    request: Request,
    _: None = Depends(require_admin),
) -> dict:
    """Upload a local image for one restaurant and store its public URL."""

    if not db.get(restaurant_id):
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    length = request.headers.get("content-length")
    if length is not None:
        try:
            size = int(length)
        except ValueError:
            raise HTTPException(status_code=400, detail="無效的 Content-Length")
        if size < 0:
            raise HTTPException(status_code=400, detail="無效的 Content-Length")
        if size > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="圖片不能超過 5 MB")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="圖片不能超過 5 MB")
        data.extend(chunk)
    if not data:
        raise HTTPException(status_code=400, detail="沒有收到圖片資料")
    detected_type = detect_image_type(data)
    if not detected_type or (content_type.startswith("image/") and content_type != detected_type):
        raise HTTPException(status_code=400, detail="圖片內容或格式不符，只支援 JPG、PNG、WEBP、GIF")
    suffix = ALLOWED_IMAGE_TYPES[detected_type]
    filename = f"restaurant-{restaurant_id}-{uuid.uuid4().hex}{suffix}"
    path = RESTAURANT_IMAGE_DIR / filename
    path.write_bytes(data)

    try:
        previous = db.get(restaurant_id)
        if not previous:
            raise HTTPException(status_code=404, detail="找不到這間餐廳")
        restaurant = db.update_image_url(restaurant_id, f"/uploads/restaurants/{filename}")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    if not restaurant:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="找不到這間餐廳")
    cleanup_local_image(previous.image_url)
    return restaurant_to_dict(restaurant, internal=True)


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


def cleanup_local_image(url: str | None) -> None:
    """Remove only safe, unreferenced uploads contained in the image directory."""
    safe = sanitize_url(url, image=True)
    if not safe or not safe.startswith("/uploads/restaurants/"):
        return
    with db.session() as conn:
        if conn.execute("SELECT 1 FROM restaurants WHERE image_url = ? LIMIT 1", (safe,)).fetchone():
            return
    root = RESTAURANT_IMAGE_DIR.resolve()
    path = root / safe.rsplit("/", 1)[-1]
    if not path.resolve().is_relative_to(root):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("無法清除舊的餐廳圖片：%s", path)


@app.post("/api/sync-sheet")
def sync_sheet(_: None = Depends(require_admin)) -> dict:
    """從後台手動同步 Google Sheet。"""

    if not GOOGLE_SHEETS_ID:
        raise HTTPException(status_code=400, detail="尚未設定 GOOGLE_SHEETS_ID")
    if not GOOGLE_SERVICE_ACCOUNT_FILE or not GOOGLE_SERVICE_ACCOUNT_FILE.exists():
        raise HTTPException(status_code=400, detail="找不到 Google service account JSON")

    result = sync_restaurants_to_sheet(
        restaurants=db.all(),
        spreadsheet_id=GOOGLE_SHEETS_ID,
        credentials_path=GOOGLE_SERVICE_ACCOUNT_FILE,
        worksheet_name=GOOGLE_SHEETS_WORKSHEET,
    )
    return {
        "ok": True,
        "count": result.count,
        "verified_count": result.verified_count,
        "max_id": result.max_id,
        "worksheet_name": result.worksheet_name,
        "worksheet_url": result.worksheet_url,
    }


@app.post("/api/import-sheet")
def import_sheet(_: None = Depends(require_admin)) -> dict:
    """從 Google Sheet 匯入餐廳到 SQLite。"""

    if not GOOGLE_SHEETS_ID:
        raise HTTPException(status_code=400, detail="尚未設定 GOOGLE_SHEETS_ID")
    if not GOOGLE_SERVICE_ACCOUNT_FILE or not GOOGLE_SERVICE_ACCOUNT_FILE.exists():
        raise HTTPException(status_code=400, detail="找不到 Google service account JSON")

    rows = read_restaurants_from_sheet(
        spreadsheet_id=GOOGLE_SHEETS_ID,
        credentials_path=GOOGLE_SERVICE_ACCOUNT_FILE,
        worksheet_name=GOOGLE_SHEETS_WORKSHEET,
    )
    imported = 0
    skipped = 0
    for row in rows:
        name = row.get("name", "").strip()
        if not name:
            skipped += 1
            continue
        keywords = split_keywords(row.get("keywords", ""))
        category = row.get("category", "").strip() or "未分類"
        raw_visit = row.get("visit_status", "").strip()
        raw_tabelog_status = row.get("tabelog_status", "").strip()
        raw_lat = parse_optional_float(row.get("latitude", ""))
        raw_lng = parse_optional_float(row.get("longitude", ""))
        if (
            raw_lat is not None
            and raw_lng is not None
            and -90.0 <= raw_lat <= 90.0
            and -180.0 <= raw_lng <= 180.0
        ):
            lat_arg: float | None | object = raw_lat
            lng_arg: float | None | object = raw_lng
        else:
            lat_arg = _UNSET
            lng_arg = _UNSET
        db.import_restaurant(
            restaurant_id=parse_optional_int(row.get("id", "")),
            name=name,
            category=category,
            area=row.get("area", "").strip() or None,
            google_maps_url=sanitize_url(row.get("google_maps_url")),
            tabelog_url=sanitize_url(row.get("tabelog_url")),
            image_url=sanitize_url(row.get("image_url"), image=True),
            recommended_by=row.get("recommended_by", "").strip() or None,
            comments=row.get("comments", "").strip(),
            keywords=keywords or [name, category],
            lunch_budget_text=row.get("lunch_budget", "").strip() or None,
            dinner_budget_text=row.get("dinner_budget", "").strip() or None,
            business_hours_text=row.get("business_hours", "").strip() or None,
            business_hours_updated_at="google-sheet" if row.get("business_hours", "").strip() else None,
            visit_status=normalize_visit_status(raw_visit) if raw_visit else _UNSET,
            latitude=lat_arg,
            longitude=lng_arg,
            tabelog_status=normalize_tabelog_status(raw_tabelog_status) if raw_tabelog_status else _UNSET,
        )
        imported += 1
    return {"ok": True, "imported": imported, "skipped": skipped}


@app.post("/api/cleanup-taxonomy")
def cleanup_taxonomy(_: None = Depends(require_admin)) -> dict:
    """Normalize existing area/category values."""

    changed = db.cleanup_area_categories()
    return {"ok": True, "changed": changed}


@app.post("/api/enrich-prices")
def enrich_prices(payload: EnrichPricesPayload, _: None = Depends(require_admin)) -> dict:
    """Fetch missing lunch/dinner prices from saved Tabelog URLs."""

    restaurants = db.restaurants_missing_prices(limit=payload.limit)
    updated: list[str] = []
    not_found: list[str] = []
    for restaurant in restaurants:
        price = fetch_tabelog_price_info(restaurant.tabelog_url)
        if not price.price_updated_at:
            not_found.append(restaurant.name)
            continue
        db.update_price_info(
            restaurant_id=restaurant.id,
            lunch_budget_text=price.lunch_budget_text,
            lunch_budget_min=price.lunch_budget_min,
            lunch_budget_max=price.lunch_budget_max,
            dinner_budget_text=price.dinner_budget_text,
            dinner_budget_min=price.dinner_budget_min,
            dinner_budget_max=price.dinner_budget_max,
            price_updated_at=price.price_updated_at,
        )
        updated.append(
            f"ID {restaurant.id}: {restaurant.name} "
            f"午餐 {price.lunch_budget_text or '-'} / 晚餐 {price.dinner_budget_text or '-'}"
        )

    return {
        "ok": True,
        "checked": len(restaurants),
        "updated": len(updated),
        "not_found": len(not_found),
        "updated_items": updated[:10],
        "not_found_items": not_found[:10],
    }


def _resolve_missing_coordinates(restaurant: Restaurant) -> tuple[float, float] | None:
    """Best-effort coordinate backfill from Google Maps URL, Tabelog page, then Places geocoding."""

    if restaurant.latitude is not None and restaurant.longitude is not None:
        return None
    try:
        coords = extract_coordinates_from_google_maps_url(restaurant.google_maps_url)
    except Exception:
        coords = None
    if coords is not None:
        return coords
    try:
        coords = fetch_tabelog_coordinates(restaurant.tabelog_url)
    except Exception:
        coords = None
    if coords is not None:
        return coords
    if GOOGLE_MAPS_SERVER_API_KEY:
        resolved_maps_url = restaurant.google_maps_url
        if resolved_maps_url and _is_short_google_maps_url(resolved_maps_url):
            try:
                resolved_maps_url = resolve_google_maps_url(resolved_maps_url) or resolved_maps_url
                coords = extract_coordinates_from_google_maps_url(resolved_maps_url)
            except Exception:
                coords = None
            if coords is not None:
                return coords
        query = extract_google_maps_query(resolved_maps_url) or (
            f"{restaurant.name} {restaurant.area or ''}".strip() if restaurant.name else None
        )
        if query:
            try:
                return geocode_place_coordinates(query, api_key=GOOGLE_MAPS_SERVER_API_KEY)
            except Exception:
                return None
    return None


@app.post("/api/enrich-hours")
def enrich_hours(payload: EnrichPricesPayload, _: None = Depends(require_admin)) -> dict:
    """Fetch missing business hours from saved Tabelog URLs and backfill missing coordinates."""

    restaurants = db.restaurants_missing_business_hours(limit=payload.limit)
    updated: list[str] = []
    not_found: list[str] = []
    coords_updated = 0
    for restaurant in restaurants:
        hours = fetch_tabelog_business_hours(restaurant.tabelog_url)
        current = restaurant
        if not hours.business_hours_updated_at:
            not_found.append(restaurant.name)
        else:
            refreshed = db.update_business_hours(
                restaurant_id=restaurant.id,
                business_hours_text=hours.business_hours_text,
                business_hours_updated_at=hours.business_hours_updated_at,
            )
            if refreshed is not None:
                current = refreshed
            first_line = (hours.business_hours_text or "").splitlines()[0] if hours.business_hours_text else "-"
            updated.append(f"ID {restaurant.id}: {restaurant.name} {first_line}")

        coords = _resolve_missing_coordinates(current)
        if coords is not None:
            db.update_restaurant(
                restaurant_id=current.id,
                name=current.name,
                category=current.category,
                area=current.area,
                tabelog_url=current.tabelog_url,
                google_maps_url=current.google_maps_url,
                image_url=current.image_url,
                recommended_by=current.recommended_by,
                comments=None,
                keywords=current.tags or current.keywords,
                business_hours_text=current.business_hours_text,
                business_hours_json=current.business_hours_json,
                latitude=coords[0],
                longitude=coords[1],
            )
            coords_updated += 1

    return {
        "ok": True,
        "checked": len(restaurants),
        "updated": len(updated),
        "not_found": len(not_found),
        "coords_updated": coords_updated,
        "updated_items": updated[:10],
        "not_found_items": not_found[:10],
    }


@app.post("/api/patrol-tabelog")
def patrol_tabelog(
    payload: EnrichPricesPayload = EnrichPricesPayload(),
    _: None = Depends(require_admin),
) -> dict:
    """Low-frequency patrol for closed/relocated/paused Tabelog pages and missing coordinates."""

    limit = max(1, min(20, payload.limit))
    shops = db.restaurants_for_tabelog_patrol(limit=limit)
    changed = 0
    coords_updated = 0
    closed: list[dict] = []
    relocated: list[dict] = []
    paused: list[dict] = []
    flagged_buckets = {
        "closed": closed,
        "relocated": relocated,
        "paused": paused,
    }
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    for shop in shops:
        result = check_tabelog_status(shop.tabelog_url)
        next_status = shop.tabelog_status if result.status == "unknown" else result.status
        if next_status != shop.tabelog_status:
            changed += 1
        bucket = flagged_buckets.get(result.status)
        if bucket is not None:
            bucket.append(
                {
                    "id": shop.id,
                    "name": shop.name,
                    "tabelog_status": next_status,
                    "relocated_url": result.relocated_url,
                }
            )
        coords = _resolve_missing_coordinates(shop)
        lat_arg: float | None | object = _UNSET
        lng_arg: float | None | object = _UNSET
        if coords is not None:
            lat_arg, lng_arg = coords
            coords_updated += 1
        db.update_restaurant(
            restaurant_id=shop.id,
            name=shop.name,
            category=shop.category,
            area=shop.area,
            tabelog_url=shop.tabelog_url,
            google_maps_url=shop.google_maps_url,
            image_url=shop.image_url,
            recommended_by=shop.recommended_by,
            comments=None,
            keywords=shop.tags or shop.keywords,
            business_hours_text=shop.business_hours_text,
            business_hours_json=shop.business_hours_json,
            latitude=lat_arg,
            longitude=lng_arg,
            tabelog_status=next_status,
            tabelog_status_checked_at=checked_at,
        )

    return {
        "ok": True,
        "checked": len(shops),
        "changed": changed,
        "closed": closed,
        "relocated": relocated,
        "paused": paused,
        "coords_updated": coords_updated,
    }


@app.post("/api/backups")
def create_backup(_: None = Depends(require_admin)) -> dict:
    """Create a timestamped SQLite backup and rotate old backup files."""

    path = create_database_backup()
    return {"ok": True, "filename": path.name, "path": str(path), "count": len(list_backups())}


@app.get("/api/backups")
def backup_list(_: None = Depends(require_admin)) -> dict:
    """List available local database backups."""

    return {"backups": [backup.name for backup in list_backups()]}


@app.get("/api/backups/{filename}")
def download_backup(filename: str, _: None = Depends(require_admin)) -> FileResponse:
    """Download one local database backup."""

    backup = BACKUP_DIR / filename
    if backup.parent != BACKUP_DIR or not backup.exists() or backup.suffix != ".sqlite3":
        raise HTTPException(status_code=404, detail="找不到備份檔")
    return FileResponse(backup, filename=backup.name)


def create_database_backup() -> Path:
    """Use SQLite's backup API so the file is consistent while the app is running."""

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"restaurants_{timestamp}.sqlite3"
    source = sqlite3.connect(DB_PATH, timeout=15.0)
    source.execute("PRAGMA busy_timeout = 15000")
    destination = sqlite3.connect(backup_path)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    rotate_backups()
    return backup_path


def list_backups() -> list[Path]:
    """Return backup files newest first."""

    if not BACKUP_DIR.exists():
        return []
    return sorted(BACKUP_DIR.glob("restaurants_*.sqlite3"), key=lambda path: path.stat().st_mtime, reverse=True)


def rotate_backups() -> None:
    """Keep only the newest configured number of backups."""

    for old_backup in list_backups()[BACKUP_KEEP:]:
        old_backup.unlink(missing_ok=True)


def parse_optional_int(value: str) -> int | None:
    """把 Sheet 裡的 id 轉成 int；空白或非數字就讓 SQLite 自動編號。"""

    text = str(value).strip()
    return int(text) if text.isdigit() else None


def parse_optional_float(value: str) -> float | None:
    """Parse an optional finite float from a Sheet cell."""

    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def split_keywords(value: str) -> list[str]:
    """支援逗號、日文頓號、換行分隔的關鍵字欄位。"""

    text = str(value).replace("、", ",").replace("\n", ",")
    return [part.strip() for part in text.split(",") if part.strip()]


def my_maps_embed_url(url: str) -> str:
    """Convert a Google My Maps edit/share URL into an embeddable URL."""

    parsed = urlparse(url.strip())
    if not parsed.netloc:
        return ""
    query = parse_qs(parsed.query)
    mid = (query.get("mid") or [""])[0].strip()
    if not mid and "/maps/d/" in parsed.path:
        parts = [part for part in parsed.path.split("/") if part]
        if "d" in parts:
            index = parts.index("d")
            if index + 1 < len(parts):
                mid = parts[index + 1]
    if not mid:
        return ""
    return "https://www.google.com/maps/d/embed?" + urlencode({"mid": mid, "ehbc": "2E312F"})


def load_html_template(name: str) -> str:
    """Version local asset references by content when templates load at import time."""

    html = (BASE_DIR / "templates" / name).read_text(encoding="utf-8")

    def version_asset(match: re.Match) -> str:
        prefix, url, quote = match.groups()
        content = (BASE_DIR / url.lstrip("/")).read_bytes()
        version = hashlib.sha256(content).hexdigest()[:8]
        return f"{prefix}{url}?v={version}{quote}"

    return re.sub(r'''(\b(?:href|src)=["'])(/static/[^"'?#]+)(["'])''', version_asset, html)


ADMIN_LOGIN_HTML = load_html_template("login.html")
PUBLIC_HTML = load_html_template("public.html")
MAP_HTML = load_html_template("map.html")
ADMIN_HTML = load_html_template("admin.html")
