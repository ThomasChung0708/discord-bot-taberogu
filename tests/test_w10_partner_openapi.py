"""Offline Wave 10 behavioral & contract tests for Partner Ingest OpenAPI 3.1.0 and Swagger UI."""

from __future__ import annotations

import ast
from contextlib import ExitStack
import importlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient

from db import RestaurantDB
import ingest_service

try:
    from tests.test_round4_docs import deployment_issues
except ImportError:
    from test_round4_docs import deployment_issues


ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "docs" / "openapi.partner-ingest.json"
CANONICAL_BASE_URL = "https://discord-bottaberogudb.org"


def _parse_csp(header_value: str) -> dict[str, set[str]]:
    directives: dict[str, set[str]] = {}
    for chunk in header_value.split(";"):
        parts = chunk.strip().split()
        if parts:
            directives[parts[0].lower()] = set(parts[1:])
    return directives


def _origin_of(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return None


class PartnerOpenApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.root = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DB_PATH": str(cls.root / "startup.sqlite3"),
                    "UPLOAD_DIR": str(cls.root / "uploads"),
                    "BACKUP_DIR": str(cls.root / "backups"),
                    "ADMIN_PASSWORD": "w10-admin-password",
                    "SESSION_SECRET": "w10-session-secret-" * 6,
                    "GOOGLE_MY_MAPS_URL": "",
                    "GOOGLE_MAPS_SERVER_API_KEY": "",
                    "INGEST_API_KEYS": "",
                },
            )
        )
        cls.stack.enter_context(patch("dotenv.load_dotenv"))
        previous = sys.modules.pop("admin_app", None)

        def restore_module() -> None:
            sys.modules.pop("admin_app", None)
            if previous is not None:
                sys.modules["admin_app"] = previous

        cls.stack.callback(restore_module)
        cls.admin = importlib.import_module("admin_app")

    def setUp(self) -> None:
        self.case_dir = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.case_dir.cleanup)
        self.path = Path(self.case_dir.name)
        self.db = RestaurantDB(str(self.path / "w10.sqlite3"))
        self.upload_dir = self.path / "uploads"
        self.images = self.upload_dir / "restaurants"
        self.images.mkdir(parents=True)
        for name, value in {
            "db": self.db,
            "DB_PATH": self.db.path,
            "UPLOAD_DIR": self.upload_dir,
            "RESTAURANT_IMAGE_DIR": self.images,
            "BACKUP_DIR": self.path / "backups",
            "GOOGLE_MAPS_SERVER_API_KEY": "",
        }.items():
            patched = patch.object(self.admin, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.admin.login_attempts.clear()
        self.admin.ingest_rate_limiter.clear()
        self.client = TestClient(self.admin.app)
        self.addCleanup(self.client.close)

    def test_default_docs_routes_remain_404(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                res = self.client.get(path)
                self.assertEqual(res.status_code, 404)

    def test_scoped_openapi_json_contract_cors_and_zero_admin_leakage(self) -> None:
        with patch.dict(
            os.environ,
            {
                "INGEST_API_KEYS": "",
                "PUBLIC_BASE_URL": f"{CANONICAL_BASE_URL}/",
                "PUBLIC_WEB_URL": "",
            },
            clear=False,
        ):
            res = self.client.get("/api/v1/openapi.json")
            opt = self.client.options("/api/v1/openapi.json")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("access-control-allow-origin"), "*")
        self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(opt.status_code, 204)
        self.assertEqual(opt.headers.get("access-control-allow-origin"), "*")

        schema = res.json()
        self.assertRegex(schema["openapi"], r"^3\.1\.\d+$")
        self.assertEqual(
            schema["servers"],
            [{"url": CANONICAL_BASE_URL, "description": "正式環境 HTTPS 伺服器"}],
        )

        # Strictly scoped to POST /api/v1/ingest/restaurants only.
        self.assertEqual(set(schema["paths"].keys()), {"/api/v1/ingest/restaurants"})
        path_item = schema["paths"]["/api/v1/ingest/restaurants"]
        self.assertEqual(set(path_item.keys()), {"post"})

        op = path_item["post"]
        self.assertEqual(op["security"], [{"PartnerBearerAuth": []}])
        bearer = schema["components"]["securitySchemes"]["PartnerBearerAuth"]
        self.assertEqual(bearer["type"], "http")
        self.assertEqual(bearer["scheme"], "bearer")

        # All expected HTTP responses including 429 Retry-After and 401 WWW-Authenticate.
        responses = op["responses"]
        for code in ("200", "201", "400", "401", "403", "422", "429", "503"):
            with self.subTest(status_code=code):
                self.assertIn(code, responses)
        self.assertIn("Retry-After", responses["429"].get("headers", {}))
        self.assertIn("WWW-Authenticate", responses["401"].get("headers", {}))

        # Full PartnerIngestPayload properties and examples derived from Pydantic.
        payload_schema = schema["components"]["schemas"]["PartnerIngestPayload"]
        expected_fields = {
            "name",
            "area",
            "nearest_station",
            "station",
            "category",
            "visit_status",
            "visited_at",
            "dish",
            "price_jpy",
            "comment",
            "instagram_url",
            "tabelog_url",
            "google_place_id",
            "google_maps_url",
            "latitude",
            "longitude",
            "lunch_budget_text",
            "dinner_budget_text",
            "business_hours_text",
            "image_url",
            "tags",
            "keywords",
            "recommended_by",
            "notify_discord",
            "discord_channel_id",
        }
        self.assertTrue(expected_fields.issubset(payload_schema["properties"].keys()))
        self.assertIn("name", payload_schema["required"])
        self.assertTrue(payload_schema.get("examples"))
        for field_name in expected_fields:
            prop = payload_schema["properties"][field_name]
            self.assertTrue(prop.get("description"), f"Missing description for {field_name}")
            self.assertIn("examples", prop, f"Missing examples for {field_name}")

        # Public restaurant schema must never expose internal Discord fields.
        for model_name in ("PublicRestaurantSummary", "PublicRestaurantComment"):
            props = schema["components"]["schemas"][model_name]["properties"]
            for private_key in ("source_channel_id", "source_message_id", "created_by"):
                self.assertNotIn(private_key, props)

        # Zero occurrences of "admin" anywhere in the serialized schema.
        serialized = json.dumps(schema, ensure_ascii=False)
        self.assertNotIn("admin", serialized.lower())

    def test_live_openapi_matches_committed_canonical_spec_without_drift(self) -> None:
        raw_committed = SPEC_PATH.read_text(encoding="utf-8")
        self.assertTrue(raw_committed.endswith("\n"))
        committed_schema = json.loads(raw_committed)

        with patch.dict(
            os.environ,
            {"PUBLIC_BASE_URL": CANONICAL_BASE_URL, "PUBLIC_WEB_URL": ""},
            clear=False,
        ):
            live_schema = self.client.get("/api/v1/openapi.json").json()

        self.assertEqual(live_schema, committed_schema)
        canonical_formatted = json.dumps(live_schema, indent=2, ensure_ascii=False) + "\n"
        self.assertEqual(raw_committed, canonical_formatted)

    def test_runtime_ingest_responses_conform_to_openapi_pydantic_models(self) -> None:
        with patch.dict(
            os.environ,
            {
                "INGEST_API_KEYS": "奶辰吃拉麵:tok_w10_secret",
                "PUBLIC_BASE_URL": CANONICAL_BASE_URL,
                "GOOGLE_MAPS_SERVER_API_KEY": "",
            },
            clear=False,
        ):
            unauth = self.client.post("/api/v1/ingest/restaurants", json={"name": "驗證測試店"})
            self.assertEqual(unauth.status_code, 401)
            err = ingest_service.IngestErrorResponse.model_validate(unauth.json())
            self.assertTrue(err.detail)

            headers = {"Authorization": "Bearer tok_w10_secret"}
            payload = {
                "name": "平太周 味庵",
                "area": "五反田駅徒歩4分",
                "category": "拉麵",
                "visited_at": "2026-10-01",
                "dish": "こってり 特別套餐",
                "price_jpy": 1630,
                "comment": "背脂爆量但意外順口。",
                "instagram_url": "https://www.instagram.com/p/DhAcncwjz4M/",
                "tags": ["背脂", "濃厚"],
            }
            created = self.client.post("/api/v1/ingest/restaurants", headers=headers, json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            parsed_created = ingest_service.PartnerIngestResponse.model_validate(created.json())
            self.assertEqual(parsed_created.action, "created")
            self.assertEqual(parsed_created.restaurant.area, "五反田")
            self.assertEqual(parsed_created.restaurant.category, "ラーメン")

            unchanged = self.client.post("/api/v1/ingest/restaurants", headers=headers, json=payload)
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            parsed_unchanged = ingest_service.PartnerIngestResponse.model_validate(unchanged.json())
            self.assertEqual(parsed_unchanged.action, "unchanged")
            self.assertEqual(parsed_unchanged.restaurant_id, parsed_created.restaurant_id)

    def test_swagger_ui_page_assets_csp_and_existing_route_isolation(self) -> None:
        with patch.dict(
            os.environ,
            {"INGEST_API_KEYS": "", "PUBLIC_BASE_URL": CANONICAL_BASE_URL, "PUBLIC_WEB_URL": ""},
            clear=False,
        ):
            docs_res = self.client.get("/api/v1/docs")
            root_res = self.client.get("/")
            admin_res = self.client.get("/admin")

        self.assertEqual(docs_res.status_code, 200)
        self.assertIn("text/html", docs_res.headers.get("content-type", ""))
        self.assertEqual(docs_res.headers.get("x-content-type-options"), "nosniff")
        html = docs_res.text
        self.assertIn("/api/v1/openapi.json", html)
        self.assertIn("SwaggerUIBundle", html)
        self.assertIn("/static/favicon.svg", html)
        self.assertNotIn("/admin", html)

        # Verify CSP on /api/v1/docs permits every script/style/icon rendered in HTML.
        csp_raw = docs_res.headers.get("content-security-policy", "")
        self.assertTrue(csp_raw)
        csp = _parse_csp(csp_raw)
        self.assertEqual(csp.get("object-src"), {"'none'"})
        self.assertEqual(csp.get("frame-ancestors"), {"'none'"})
        self.assertIn("'self'", csp.get("connect-src", set()))
        self.assertIn(CANONICAL_BASE_URL, csp.get("connect-src", set()))
        self.assertIn("'unsafe-inline'", csp.get("script-src", set()))
        self.assertIn("'unsafe-inline'", csp.get("style-src", set()))

        for src in re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE):
            origin = _origin_of(src)
            if origin:
                self.assertIn(origin, csp.get("script-src", set()), f"script-src missing {origin}")

        for href in re.findall(r'<link[^>]+rel=["\']stylesheet["\'][^>]+href=["\']([^"\']+)["\']', html, re.IGNORECASE):
            origin = _origin_of(href)
            if origin:
                self.assertIn(origin, csp.get("style-src", set()), f"style-src missing {origin}")

        # Existing /, /admin routes must not inherit Swagger UI's relaxed CDN CSP.
        for page_res in (root_res, admin_res):
            self.assertEqual(page_res.status_code, 200)
            self.assertNotIn("cdn.jsdelivr.net", page_res.headers.get("content-security-policy", ""))
            self.assertNotIn("cdn.jsdelivr.net", page_res.text)

    def test_boundary_hygiene_and_docs_references(self) -> None:
        tree = ast.parse((ROOT / "ingest_service.py").read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden in ("fastapi", "starlette", "openai", "bot", "dotenv"):
            self.assertNotIn(forbidden, imported)

        required_refs = (
            "https://discord-bottaberogudb.org/api/v1/openapi.json",
            "https://discord-bottaberogudb.org/api/v1/docs",
            "docs/openapi.partner-ingest.json",
        )
        for rel_path in (
            "docs/PARTNER_INGEST_API.md",
            "README.md",
            "README.ja.md",
            "deploy/README_GCP_VM.md",
        ):
            content = (ROOT / rel_path).read_text(encoding="utf-8")
            with self.subTest(doc=rel_path):
                self.assertEqual(deployment_issues(content), [])
                for token in required_refs:
                    self.assertIn(token, content)


if __name__ == "__main__":
    unittest.main()
