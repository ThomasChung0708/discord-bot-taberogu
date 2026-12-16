"""Documentation parity and security checks across Waves 2 through 5."""

from pathlib import Path
import re
import unittest

try:
    from tests.test_round4_docs import deployment_issues
except ImportError:
    from test_round4_docs import deployment_issues


ROOT = Path(__file__).resolve().parents[1]
ALL_DOCS = (
    "README.md",
    "README.ja.md",
    "deploy/README_GCP_VM.md",
    ".env.example",
)


def _h2_headings(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.startswith("## ")]


class Wave5DocsSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = {name: (ROOT / name).read_text(encoding="utf-8") for name in ALL_DOCS}

    def test_all_synced_docs_pass_deployment_security_guard(self):
        for name, content in self.docs.items():
            with self.subTest(document=name):
                self.assertEqual(deployment_issues(content), [])

    def test_env_example_has_wave3_and_wave5_keys_with_safe_defaults(self):
        env_text = self.docs[".env.example"]
        required_lines = (
            r"^OPENAI_MODEL=gpt-6-luna$",
            r"^OPENAI_REASONING_EFFORT=low$",
            r"^GOOGLE_MAPS_API_KEY=$",
            r"^GOOGLE_MAPS_SERVER_API_KEY=$",
            r"^BACKUP_OFFSITE_DIR=$",
            r"^PATROL_LIMIT=8$",
            r"^PATROL_DELAY_SECONDS=1\.5$",
            r"^PATROL_NOTIFY_CHANNEL_ID=$",
            r"^PATROL_DISCORD_WEBHOOK_URL=$",
        )
        for pattern in required_lines:
            with self.subTest(pattern=pattern):
                self.assertRegex(env_text, rf"(?m){pattern}")

    def test_readme_zh_and_ja_have_aligned_structure_and_wave2_to_5_coverage(self):
        zh = self.docs["README.md"]
        ja = self.docs["README.ja.md"]

        self.assertEqual(len(_h2_headings(zh)), len(_h2_headings(ja)))
        self.assertIn("README.ja.md", zh)
        self.assertIn("README.md", ja)

        shared_tokens = (
            # Wave 2: visit status, patrol, Asia/Tokyo structured hours
            "/mark_visited",
            "/patrol_tabelog",
            "wishlist",
            "visited",
            "Asia/Tokyo",
            # Wave 3: Google Maps JS API + server coordinate backfill
            "GOOGLE_MAPS_API_KEY",
            "GOOGLE_MAPS_SERVER_API_KEY",
            "places.location",
            "Geocoding",
            # Wave 4: Q&A, recommendation, fast-path, action buttons, deep links
            "/recommend",
            "/reset",
            "/map?shop=ID",
            "Intent Fast-Path",
            # Wave 5: share link params & scheduled patrol timer
            "/?shop=ID",
            "`q`",
            "`area`",
            "`category`",
            "`visit`",
            "`open_now=1`",
            "`open_sunday=1`",
            "patrol_runner.py",
            "discord-tabelog-patrol.service",
            "discord-tabelog-patrol.timer",
            "PATROL_LIMIT",
            "PATROL_DELAY_SECONDS",
            "PATROL_NOTIFY_CHANNEL_ID",
            "PATROL_DISCORD_WEBHOOK_URL",
            # Existing deployment invariants
            "deploy/README_GCP_VM.md",
            "127.0.0.1:8000",
        )
        for doc_name, text in (("README.md", zh), ("README.ja.md", ja)):
            for token in shared_tokens:
                with self.subTest(document=doc_name, token=token):
                    self.assertIn(token, text)

        for zh_token in ("現在營業中", "週日有開", "換一批", "幫我抽一間", "就吃這間"):
            with self.subTest(document="README.md", token=zh_token):
                self.assertIn(zh_token, zh)

        for ja_token in ("現在営業中", "日曜営業", "次の候補", "おまかせ1軒", "訪問済みにする"):
            with self.subTest(document="README.ja.md", token=ja_token):
                self.assertIn(ja_token, ja)

    def test_gcp_playbook_documents_patrol_timer_and_optional_env_vars(self):
        playbook = self.docs["deploy/README_GCP_VM.md"]
        required = (
            "GOOGLE_MAPS_API_KEY",
            "GOOGLE_MAPS_SERVER_API_KEY",
            "PATROL_LIMIT",
            "PATROL_DELAY_SECONDS",
            "PATROL_NOTIFY_CHANNEL_ID",
            "PATROL_DISCORD_WEBHOOK_URL",
            "patrol_runner.py",
            "discord-tabelog-patrol.service",
            "discord-tabelog-patrol.timer",
            "discord-tabelog-bot.service",
            "discord-tabelog-admin.service",
            "discord-tabelog-backup.timer",
            "systemctl enable --now discord-tabelog-patrol.timer",
            "systemctl list-timers --all discord-tabelog-patrol.timer",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, playbook)

        # Ensure no secret webhook URLs or API keys are hardcoded.
        self.assertNotRegex(playbook, r"https://discord(?:app)?\.com/api/webhooks/\d+/")
        self.assertNotRegex(playbook, r"AIza[0-9A-Za-z_-]{20,}")


if __name__ == "__main__":
    unittest.main()
