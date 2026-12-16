"""Offline tests for Wave 5: standalone Tabelog patrol CLI, alerts, and systemd units."""

from __future__ import annotations

import configparser
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib import error as urllib_error

from db import RestaurantDB
from extractor import TabelogStatusResult
from hours_parser import serialize_business_hours
import patrol_runner


ROOT = Path(__file__).resolve().parents[1]


class _FakeHTTPResponse:
    def __init__(self, status: int = 204) -> None:
        self.status = status

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class PatrolRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "patrol.sqlite3"
        self.db = RestaurantDB(str(self.db_path))

    def _add_shop(self, name: str, **overrides):
        idx = len(self.db.all()) + 1
        values = dict(
            name=name,
            category="拉麵",
            area="新宿",
            tabelog_url=f"https://tabelog.com/tokyo/A1304/A130401/{15000000 + idx}/",
            google_maps_url=f"https://maps.google.com/?q={name}",
            comments="一定要留著這則原始評論",
            keywords=["濃厚"],
            source_channel_id=9876543210,
            source_message_id=555555000 + idx,
            created_by="secret_author_alice",
            recommended_by="推薦人A",
            visit_status="wishlist",
        )
        values.update(overrides)
        rid = self.db.add_restaurant(**values)
        return self.db.get(rid)

    def _clear_business_hours_json(self, restaurant_id: int) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE restaurants SET business_hours_json = NULL WHERE id = ?",
                (restaurant_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def test_status_transitions_notify_once_and_repeat_run_is_idempotent(self) -> None:
        closed_shop = self._add_shop(
            "新閉店拉麵",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1001/",
            area="新宿",
        )
        relocated_shop = self._add_shop(
            "新搬家燒肉",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1002/",
            area="渋谷",
        )
        paused_shop = self._add_shop(
            "新保留咖啡",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1003/",
            area="銀座",
        )
        already_closed = self._add_shop(
            "早已閉店壽司",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1004/",
            tabelog_status="closed",
            area="池袋",
        )
        unknown_shop = self._add_shop(
            "暫時逾時拉麵",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1005/",
            tabelog_status="paused",
            area="上野",
        )
        reopened_shop = self._add_shop(
            "重新開幕拉麵",
            tabelog_url="https://tabelog.com/tokyo/A1304/A130401/1006/",
            tabelog_status="closed",
            area="秋葉原",
        )

        status_map = {
            closed_shop.tabelog_url: TabelogStatusResult(status="closed", badge_text="閉店"),
            relocated_shop.tabelog_url: TabelogStatusResult(
                status="relocated",
                badge_text="移転",
                relocated_url="https://tabelog.com/tokyo/A1303/A130301/99990001/",
            ),
            paused_shop.tabelog_url: TabelogStatusResult(status="paused", badge_text="掲載保留"),
            already_closed.tabelog_url: TabelogStatusResult(status="closed", badge_text="閉店"),
            unknown_shop.tabelog_url: TabelogStatusResult(status="unknown", badge_text="Timeout"),
            reopened_shop.tabelog_url: TabelogStatusResult(status="open"),
        }
        webhook = "https://discord.com/api/webhooks/1234567890/super-secret-webhook-token"
        env = {
            "PATROL_DISCORD_WEBHOOK_URL": webhook,
            "PUBLIC_MAP_URL": "https://discord-bottaberogudb.org/map",
        }
        captured_requests = []

        def fake_urlopen(req, timeout=10):
            captured_requests.append((req, timeout))
            return _FakeHTTPResponse(204)

        with (
            patch.object(patrol_runner, "check_tabelog_status", side_effect=lambda url: status_map[url]),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner.urllib_request, "urlopen", side_effect=fake_urlopen),
        ):
            first = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=10,
                delay_seconds=0.0,
                env=env,
            )

        self.assertEqual(first["checked"], 6)
        self.assertEqual(first["changed"], 4)
        self.assertEqual(first["unknown"], 1)
        self.assertEqual(
            [item["id"] for item in first["newly_flagged"]],
            [closed_shop.id, relocated_shop.id, paused_shop.id],
        )
        self.assertTrue(first["notified"])
        self.assertEqual(first["notify_transport"], "webhook")
        self.assertIsNone(first["notify_error"])
        self.assertEqual(len(captured_requests), 1)

        req, _ = captured_requests[0]
        self.assertEqual(req.full_url, webhook)
        self.assertEqual(req.get_method(), "POST")
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        content = payload["content"]
        self.assertIn("【閉店】新閉店拉麵（新宿）", content)
        self.assertIn("【移転】新搬家燒肉（渋谷）", content)
        self.assertIn("https://tabelog.com/tokyo/A1303/A130301/99990001/", content)
        self.assertIn("【掲載保留】新保留咖啡（銀座）", content)
        self.assertIn(f"https://discord-bottaberogudb.org/map?shop={closed_shop.id}", content)
        self.assertNotIn("早已閉店壽司", content)
        self.assertNotIn("暫時逾時拉麵", content)
        self.assertNotIn("重新開幕拉麵", content)
        self.assertNotIn("secret_author_alice", content)
        self.assertNotIn("9876543210", content)

        self.assertEqual(self.db.get(closed_shop.id).tabelog_status, "closed")
        self.assertEqual(self.db.get(relocated_shop.id).tabelog_status, "relocated")
        self.assertEqual(self.db.get(paused_shop.id).tabelog_status, "paused")
        self.assertEqual(self.db.get(unknown_shop.id).tabelog_status, "paused")
        self.assertEqual(self.db.get(reopened_shop.id).tabelog_status, "open")

        with (
            patch.object(patrol_runner, "check_tabelog_status", side_effect=lambda url: status_map[url]),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner.urllib_request, "urlopen", side_effect=fake_urlopen) as mock_open,
        ):
            second = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=10,
                delay_seconds=0.0,
                env=env,
            )

        self.assertEqual(second["checked"], 6)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(second["newly_flagged"], [])
        self.assertEqual(len(second["closed"]), 2)
        self.assertFalse(second["notified"])
        self.assertIsNone(second["notify_transport"])
        mock_open.assert_not_called()

    def test_backfills_coordinates_and_hours_without_touching_comments_or_visit_status(self) -> None:
        gmaps_shop = self._add_shop(
            "地圖座標店",
            comments="超好吃不可覆蓋",
            visit_status="visited",
            google_maps_url="https://www.google.com/maps/place/Test/@35.6911,139.7011,17z",
            business_hours_text="月・火・水・木・金・土・日 11:00-22:00",
        )
        self._clear_business_hours_json(gmaps_shop.id)

        tabelog_shop = self._add_shop(
            "食べログ座標店",
            comments="保留這則評論B",
            visit_status="wishlist",
            google_maps_url="https://maps.google.com/?q=ramen",
        )
        geocode_shop = self._add_shop(
            "地理編碼店",
            comments="保留這則評論C",
            visit_status="visited",
            area="渋谷",
            google_maps_url="https://maps.google.com/?q=Shibuya+Ramen",
        )
        existing_coords_shop = self._add_shop(
            "已有座標店",
            latitude=35.658,
            longitude=139.7016,
            visit_status="visited",
        )

        def fake_tabelog_coords(url):
            if url == tabelog_shop.tabelog_url:
                return (35.7295, 139.7109)
            return None

        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="open"),
            ),
            patch.object(
                patrol_runner,
                "fetch_tabelog_coordinates",
                side_effect=fake_tabelog_coords,
            ) as mock_tabelog_coords,
            patch.object(
                patrol_runner,
                "geocode_place_coordinates",
                return_value=(35.6591, 139.7005),
            ) as mock_geocode,
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=10,
                delay_seconds=0.0,
                no_notify=True,
                env={"GOOGLE_MAPS_SERVER_API_KEY": "server-key-123"},
            )

        self.assertEqual(len(summary["coords_updated"]), 3)
        self.assertEqual([item["id"] for item in summary["hours_updated"]], [gmaps_shop.id])
        self.assertEqual(mock_tabelog_coords.call_count, 2)
        mock_geocode.assert_called_once_with("Shibuya Ramen", api_key="server-key-123")

        refreshed_gmaps = self.db.get(gmaps_shop.id)
        self.assertAlmostEqual(refreshed_gmaps.latitude, 35.6911)
        self.assertAlmostEqual(refreshed_gmaps.longitude, 139.7011)
        self.assertEqual(
            refreshed_gmaps.business_hours_json,
            serialize_business_hours("月・火・水・木・金・土・日 11:00-22:00"),
        )
        self.assertEqual(refreshed_gmaps.comments, "超好吃不可覆蓋")
        self.assertEqual(refreshed_gmaps.visit_status, "visited")
        self.assertIsNotNone(refreshed_gmaps.tabelog_status_checked_at)

        refreshed_tabelog = self.db.get(tabelog_shop.id)
        self.assertAlmostEqual(refreshed_tabelog.latitude, 35.7295)
        self.assertAlmostEqual(refreshed_tabelog.longitude, 139.7109)
        self.assertEqual(refreshed_tabelog.comments, "保留這則評論B")
        self.assertEqual(refreshed_tabelog.visit_status, "wishlist")

        refreshed_geo = self.db.get(geocode_shop.id)
        self.assertAlmostEqual(refreshed_geo.latitude, 35.6591)
        self.assertAlmostEqual(refreshed_geo.longitude, 139.7005)
        self.assertEqual(refreshed_geo.comments, "保留這則評論C")
        self.assertEqual(refreshed_geo.visit_status, "visited")

        refreshed_existing = self.db.get(existing_coords_shop.id)
        self.assertAlmostEqual(refreshed_existing.latitude, 35.658)
        self.assertAlmostEqual(refreshed_existing.longitude, 139.7016)
        self.assertEqual(refreshed_existing.visit_status, "visited")

    def test_geocode_not_called_when_server_api_key_missing(self) -> None:
        self._add_shop("無金鑰店", google_maps_url="https://maps.google.com/?q=NoKey")
        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="open"),
            ),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner, "geocode_place_coordinates") as mock_geocode,
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=5,
                delay_seconds=0.0,
                no_notify=True,
                env={},
            )
        self.assertEqual(summary["coords_updated"], [])
        mock_geocode.assert_not_called()

    def test_dry_run_previews_without_db_writes_or_notifications(self) -> None:
        shop = self._add_shop(
            "乾跑測試店",
            google_maps_url="https://www.google.com/maps/place/Dry/@35.68,139.76,17z",
            business_hours_text="11:00-21:00",
        )
        self._clear_business_hours_json(shop.id)
        env = {
            "PATROL_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/111/tok",
            "PUBLIC_WEB_URL": "https://example.org/",
        }

        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="closed", badge_text="閉店"),
            ),
            patch.object(patrol_runner.urllib_request, "urlopen") as mock_open,
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=5,
                delay_seconds=0.0,
                dry_run=True,
                env=env,
            )

        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(len(summary["newly_flagged"]), 1)
        self.assertFalse(summary["notified"])
        self.assertIn("【閉店】乾跑測試店", summary["alert_message"])
        self.assertIn(f"https://example.org/map?shop={shop.id}", summary["alert_message"])
        mock_open.assert_not_called()

        after = self.db.get(shop.id)
        self.assertEqual(after.tabelog_status, "open")
        self.assertIsNone(after.tabelog_status_checked_at)
        self.assertIsNone(after.latitude)
        self.assertIsNone(after.business_hours_json)

    def test_no_notify_persists_db_without_sending_discord_request(self) -> None:
        shop = self._add_shop("靜音更新店")
        env = {"PATROL_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/111/tok"}

        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="closed", badge_text="閉店"),
            ),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner.urllib_request, "urlopen") as mock_open,
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=5,
                delay_seconds=0.0,
                no_notify=True,
                env=env,
            )

        self.assertEqual(len(summary["newly_flagged"]), 1)
        self.assertFalse(summary["notified"])
        mock_open.assert_not_called()
        after = self.db.get(shop.id)
        self.assertEqual(after.tabelog_status, "closed")
        self.assertIsNotNone(after.tabelog_status_checked_at)

    def test_bot_rest_transport_payload_and_channel_fallback(self) -> None:
        shop = self._add_shop("機器人通知店")
        captured = []

        def fake_urlopen(req, timeout=10):
            captured.append(req)
            return _FakeHTTPResponse(200)

        env = {
            "DISCORD_TOKEN": "bot-secret-xyz",
            "ALLOWED_TEXT_CHANNEL_IDS": "invalid, 222333444, 555666777",
            "PUBLIC_WEB_URL": "https://example.com/",
        }
        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="paused", badge_text="掲載保留"),
            ),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner.urllib_request, "urlopen", side_effect=fake_urlopen),
        ):
            summary = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=5,
                delay_seconds=0.0,
                env=env,
            )

        self.assertTrue(summary["notified"])
        self.assertEqual(summary["notify_transport"], "bot_api")
        self.assertEqual(len(captured), 1)
        req = captured[0]
        self.assertEqual(
            req.full_url,
            "https://discord.com/api/v10/channels/222333444/messages",
        )
        self.assertEqual(req.get_header("Authorization"), "Bot bot-secret-xyz")
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn("【掲載保留】機器人通知店", payload["content"])
        self.assertIn(f"https://example.com/map?shop={shop.id}", payload["content"])

        self.assertEqual(
            patrol_runner.resolve_notify_channel_id(
                {
                    "PATROL_NOTIFY_CHANNEL_ID": "999888777",
                    "ALLOWED_TEXT_CHANNEL_IDS": "222333444",
                }
            ),
            "999888777",
        )

    def test_webhook_validation_rejects_unsafe_or_non_discord_urls_without_leaking_secrets(self) -> None:
        valid_urls = [
            "https://discord.com/api/webhooks/123456789/abc_DEF-123.456",
            "https://discordapp.com/api/webhooks/123456789/abc-token",
            "https://discord.com/api/v10/webhooks/123456789/abc-token?wait=true",
        ]
        for url in valid_urls:
            with self.subTest(valid_url=url):
                self.assertEqual(patrol_runner.validate_discord_webhook_url(url), url)

        unsafe_urls = [
            "",
            "http://discord.com/api/webhooks/123/secret_tok_1",
            "https://evil.example.com/api/webhooks/123/secret_tok_2",
            "https://discord.com.evil.com/api/webhooks/123/secret_tok_3",
            "https://user:pass@discord.com/api/webhooks/123/secret_tok_4",
            "https://discord.com:8443/api/webhooks/123/secret_tok_5",
            "https://discord.com/login?token=secret_tok_6",
            "javascript:alert('secret_tok_7')",
            "https://discord.com/api/webhooks/123/secret_tok_8\r\nX-Inject: 1",
        ]
        for bad_url in unsafe_urls:
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError) as ctx:
                    patrol_runner.validate_discord_webhook_url(bad_url)
                self.assertNotIn("secret_tok_", str(ctx.exception))

        with patch.object(patrol_runner.urllib_request, "urlopen") as mock_open:
            with self.assertRaises(ValueError):
                patrol_runner.send_patrol_notification(
                    "test alert",
                    env={"PATROL_DISCORD_WEBHOOK_URL": "https://evil.example/api/webhooks/1/secret_tok_9"},
                )
            mock_open.assert_not_called()

    def test_http_errors_never_leak_webhook_url_or_bot_token(self) -> None:
        secret_webhook = "https://discord.com/api/webhooks/999/MY_WEBHOOK_SECRET_999"
        http_err = urllib_error.HTTPError(
            url=secret_webhook,
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=None,
        )
        with patch.object(patrol_runner.urllib_request, "urlopen", side_effect=http_err):
            with self.assertRaises(RuntimeError) as ctx:
                patrol_runner.send_discord_webhook(secret_webhook, "alert")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertNotIn("MY_WEBHOOK_SECRET_999", str(ctx.exception))
        self.assertNotIn(secret_webhook, str(ctx.exception))

        secret_token = "SUPER_SECRET_BOT_TOKEN_XYZ"
        bot_err = urllib_error.HTTPError(
            url="https://discord.com/api/v10/channels/123/messages",
            code=403,
            msg=f"Forbidden {secret_token}",
            hdrs=None,
            fp=None,
        )
        with patch.object(patrol_runner.urllib_request, "urlopen", side_effect=bot_err):
            with self.assertRaises(RuntimeError) as ctx:
                patrol_runner.send_discord_channel_message(secret_token, "123", "alert")
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertNotIn(secret_token, str(ctx.exception))

    def test_alert_formatting_redacts_mentions_private_fields_and_truncates_under_1900(self) -> None:
        items = [
            {
                "id": 10,
                "name": "@everyone <@123456789> <@!999> <@&777> @here拉麵",
                "area": "@everyone新宿",
                "status": "relocated",
                "previous_status": "open",
                "tabelog_url": "javascript:alert(1)",
                "relocated_url": "https://tabelog.com/tokyo/A1304/A130401/8888/",
                "created_by": "private_user",
                "source_message_id": 777777,
                "source_channel_id": 888888,
            }
        ]
        msg = patrol_runner.format_patrol_alert_message(
            items,
            public_map_url="https://discord-bottaberogudb.org/map",
        )
        self.assertIn("【移転】", msg)
        self.assertIn("https://tabelog.com/tokyo/A1304/A130401/8888/", msg)
        self.assertIn("https://discord-bottaberogudb.org/map?shop=10", msg)
        for forbidden in (
            "@everyone",
            "@here",
            "<@",
            "javascript:",
            "private_user",
            "777777",
            "888888",
        ):
            self.assertNotIn(forbidden, msg)

        many_items = [
            {
                "id": i,
                "name": f"超長閉店拉麵店_{i:02d}_" + ("極上濃厚豚骨魚介" * 12),
                "area": "新宿",
                "status": "closed",
                "previous_status": "open",
                "tabelog_url": f"https://tabelog.com/tokyo/A1304/A130401/{16000000 + i}/",
            }
            for i in range(1, 25)
        ]
        truncated = patrol_runner.format_patrol_alert_message(
            many_items,
            public_map_url="https://discord-bottaberogudb.org/map",
        )
        self.assertLess(len(truncated), 1900)
        self.assertIn("略過", truncated)

    def test_rate_limit_delay_and_limit_clamping(self) -> None:
        for i in range(18):
            self._add_shop(f"限流測試店{i:02d}")

        sleeps: list[float] = []
        with (
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="open"),
            ),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
        ):
            res_max = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=50,
                delay_seconds=0.25,
                no_notify=True,
                sleep_fn=sleeps.append,
                env={},
            )
            self.assertEqual(res_max["checked"], 15)
            self.assertEqual(sleeps, [0.25] * 14)

            sleeps.clear()
            res_min = patrol_runner.run_tabelog_patrol(
                self.db,
                limit=0,
                delay_seconds=0.25,
                no_notify=True,
                sleep_fn=sleeps.append,
                env={},
            )
            self.assertEqual(res_min["checked"], 1)
            self.assertEqual(sleeps, [])

    def test_cli_exits_zero_when_unconfigured_and_prints_clean_json(self) -> None:
        self._add_shop("未設定通知店")
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        clean_env = {
            "DB_PATH": str(self.db_path),
            "PATROL_LIMIT": "5",
            "PATROL_DELAY_SECONDS": "0",
        }

        with (
            patch.dict(os.environ, clean_env, clear=True),
            patch.object(patrol_runner, "load_dotenv", MagicMock()),
            patch.object(
                patrol_runner,
                "check_tabelog_status",
                return_value=TabelogStatusResult(status="closed", badge_text="閉店"),
            ),
            patch.object(patrol_runner, "fetch_tabelog_coordinates", return_value=None),
            patch.object(patrol_runner.urllib_request, "urlopen") as mock_open,
            redirect_stdout(stdout_buf),
            redirect_stderr(stderr_buf),
        ):
            rc = patrol_runner.main(["--json"])

        self.assertEqual(rc, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        mock_open.assert_not_called()
        parsed = json.loads(stdout_buf.getvalue())
        self.assertEqual(parsed["checked"], 1)
        self.assertEqual(len(parsed["newly_flagged"]), 1)
        self.assertFalse(parsed["notified"])
        self.assertIsNone(parsed["notify_error"])

    def test_systemd_patrol_service_and_timer_units(self) -> None:
        service_path = ROOT / "deploy" / "systemd" / "discord-tabelog-patrol.service"
        timer_path = ROOT / "deploy" / "systemd" / "discord-tabelog-patrol.timer"
        self.assertTrue(service_path.is_file(), "patrol systemd service must exist")
        self.assertTrue(timer_path.is_file(), "patrol systemd timer must exist")

        service = configparser.ConfigParser()
        service.optionxform = str
        service.read_string(service_path.read_text(encoding="utf-8"))
        self.assertEqual(service.get("Service", "Type"), "oneshot")
        self.assertEqual(service.get("Service", "User"), "discordbot")
        self.assertEqual(service.get("Service", "Group"), "discordbot")
        self.assertEqual(service.get("Service", "WorkingDirectory"), "/opt/discord-tabelog-bot")
        self.assertEqual(service.get("Service", "EnvironmentFile"), "/opt/discord-tabelog-bot/.env")
        self.assertEqual(
            service.get("Service", "ExecStart"),
            "/opt/discord-tabelog-bot/.venv/bin/python /opt/discord-tabelog-bot/patrol_runner.py",
        )

        timer = configparser.ConfigParser()
        timer.optionxform = str
        timer.read_string(timer_path.read_text(encoding="utf-8"))
        self.assertEqual(timer.get("Timer", "OnCalendar"), "Wed,Sun *-*-* 05:15:00 Asia/Tokyo")
        self.assertEqual(timer.get("Timer", "Persistent"), "true")
        self.assertEqual(timer.get("Timer", "RandomizedDelaySec"), "15m")
        self.assertEqual(timer.get("Timer", "Unit"), "discord-tabelog-patrol.service")
        self.assertEqual(timer.get("Install", "WantedBy"), "timers.target")


if __name__ == "__main__":
    unittest.main()
