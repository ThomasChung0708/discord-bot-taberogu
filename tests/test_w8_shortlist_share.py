"""Wave 8-3 tests: shortlist selection, ?ids= sharing, bilingual & paper-notebook CSS/HTML contracts."""

from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent

EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "]"
)


class Wave8ShortlistShareTests(unittest.TestCase):
    def test_w8_shortlist_js_contract_suite(self):
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node runtime is required for frontend contract tests")
        result = subprocess.run(
            [node_bin, str(ROOT / "tests/test_w8_shortlist_share.js")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("PASS w8 shortlist & ?ids= share:", result.stdout)

    def test_public_and_map_html_shortlist_bilingual_contracts(self):
        public_html = (ROOT / "templates/public.html").read_text(encoding="utf-8")
        for expected in (
            'id="shortlistBar"',
            'id="shortlistCount"',
            'id="shortlistOnly"',
            'data-zh="只看候選"',
            'data-ja="候補のみ"',
            'id="copyShortlistLink"',
            'data-zh="複製候選連結"',
            'data-ja="候補リンクをコピー"',
            'id="openShortlistMap"',
            'data-zh="候選地圖"',
            'data-ja="候補を地図で見る"',
            'id="clearShortlist"',
            'data-zh="清除候選"',
            'data-ja="選択を解除"',
            'id="shortlistShareStatus"',
        ):
            self.assertIn(expected, public_html)
        self.assertLess(public_html.index('id="shortlistBar"'), public_html.index('id="listState"'))

        map_html = (ROOT / "templates/map.html").read_text(encoding="utf-8")
        for expected in (
            'id="mapShortlistBar"',
            'id="mapShortlistCount"',
            'id="copyMapShortlistLink"',
            'data-zh="複製候選地圖連結"',
            'data-ja="候補地図リンクをコピー"',
            'id="backToShortlistList"',
            'data-zh="回清單檢視"',
            'data-ja="一覧で見る"',
            'id="clearMapShortlist"',
            'data-zh="顯示全部店家"',
            'data-ja="すべてのお店を表示"',
            'id="mapShortlistShareStatus"',
        ):
            self.assertIn(expected, map_html)

    def test_shortlist_css_touch_targets_and_notebook_design(self):
        public_css = (ROOT / "static/css/public.css").read_text(encoding="utf-8")
        self.assertRegex(
            public_css,
            r"\.shortlist-control,\.shortlist-toggle\{[^}]*min-height:\s*44px",
        )
        self.assertNotIn("backdrop-filter", public_css)
        self.assertNotIn("box-shadow", public_css)

        map_css = (ROOT / "static/css/map.css").read_text(encoding="utf-8")
        self.assertRegex(
            map_css,
            r"\.shortlist-toggle\{[^}]*min-height:\s*44px",
        )
        self.assertRegex(
            map_css,
            r"\.share-button\{[^}]*min-height:\s*44px",
        )
        self.assertNotIn("backdrop-filter", map_css)
        self.assertNotIn("box-shadow", map_css)

    def test_zero_decorative_emojis_and_no_unsafe_html_sinks(self):
        asset_paths = [
            "templates/public.html",
            "templates/map.html",
            "static/css/public.css",
            "static/css/map.css",
            "static/js/public.js",
            "static/js/map.js",
        ]
        for rel_path in asset_paths:
            text = (ROOT / rel_path).read_text(encoding="utf-8")
            with self.subTest(path=rel_path):
                self.assertIsNone(
                    EMOJI_PATTERN.search(text),
                    f"Decorative emoji found in {rel_path}",
                )
                self.assertNotRegex(text, r"\.innerHTML\s*[+]?=")
                self.assertNotIn("insertAdjacentHTML", text)


if __name__ == "__main__":
    unittest.main()
