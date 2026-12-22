"""版本号生成脚本的核心行为。

重点是「内容一变，版本号必须变」——只带日期的话，同一天改两次文件，
第二次改动不会让浏览器重新拉取，正是「改了没生效」的另一种形态。
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "bump-static-versions.py"


def load_script():
    spec = importlib.util.spec_from_file_location("bump_static_versions", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = load_script()


class ApplyVersionTests(unittest.TestCase):
    def test_adds_version_when_missing(self):
        self.assertEqual(
            script.apply_version("/static/a.js", "20260101-abcdef"),
            "/static/a.js?v=20260101-abcdef",
        )

    def test_replaces_existing_version(self):
        self.assertEqual(
            script.apply_version("/static/a.js?v=old", "20260101-abcdef"),
            "/static/a.js?v=20260101-abcdef",
        )

    def test_keeps_other_query_params(self):
        self.assertEqual(
            script.apply_version("/static/a.js?foo=1&v=old&bar=2", "20260101-abcdef"),
            "/static/a.js?foo=1&v=20260101-abcdef&bar=2",
        )

    def test_drops_duplicate_version_params(self):
        self.assertEqual(
            script.apply_version("/static/a.js?v=one&v=two", "20260101-abcdef"),
            "/static/a.js?v=20260101-abcdef",
        )


class AssetVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target = self.root / "asset.js"
        self.addCleanup(self.tmp.cleanup)

    def _version(self, dates=None, dirty=None):
        return script.asset_version(
            str(self.target),
            dates or {},
            dirty or set(),
        )

    def test_version_format_is_date_and_hash(self):
        self.target.write_text("console.log(1);", encoding="utf-8")
        version = self._version()
        self.assertRegex(version, r"^\d{8}-[0-9a-f]{6}$")

    def test_version_changes_when_content_changes(self):
        self.target.write_text("console.log(1);", encoding="utf-8")
        first = self._version()
        self.target.write_text("console.log(2);", encoding="utf-8")
        second = self._version()
        self.assertNotEqual(first, second)

    def test_version_is_stable_for_same_content(self):
        self.target.write_text("console.log(1);", encoding="utf-8")
        self.assertEqual(self._version(), self._version())

    def test_dirty_file_uses_today(self):
        import time

        self.target.write_text("x", encoding="utf-8")
        version = self._version(dirty={str(self.target)})
        self.assertTrue(version.startswith(time.strftime("%Y%m%d")))

    def test_version_matches_across_lf_and_crlf(self):
        lf_file = self.root / "lf.js"
        crlf_file = self.root / "crlf.js"
        lf_file.write_bytes(b"const a = 1;\nconst b = 2;\n")
        crlf_file.write_bytes(b"const a = 1;\r\nconst b = 2;\r\n")
        self.assertEqual(
            script.asset_version(str(lf_file), {str(lf_file): "20261201"}, set()),
            script.asset_version(str(crlf_file), {str(crlf_file): "20261201"}, set()),
        )

    def test_rewrite_preserves_original_line_endings(self):
        static_dir = self.root / "static"
        static_dir.mkdir()
        lf_html = static_dir / "lf.html"
        crlf_html = static_dir / "crlf.html"
        lf_html.write_bytes(b'<script src="/static/a.js"></script>\n')
        crlf_html.write_bytes(b'<script src="/static/a.js"></script>\r\n')
        orig_static = script.STATIC_DIR
        try:
            script.STATIC_DIR = static_dir
            changed = script.rewrite({"aion-chat/static/a.js": "20261201-abcdef"})
        finally:
            script.STATIC_DIR = orig_static
        self.assertEqual(changed, 2)
        self.assertEqual(lf_html.read_bytes(), b'<script src="/static/a.js?v=20261201-abcdef"></script>\n')
        self.assertEqual(crlf_html.read_bytes(), b'<script src="/static/a.js?v=20261201-abcdef"></script>\r\n')


class UrlPatternTests(unittest.TestCase):
    def test_matches_js_and_css(self):
        for url in ("/static/a.js", "/static/b.css", "/static/vendor/c-1.0.min.js"):
            self.assertTrue(script.URL_RE.search(url), url)

    def test_does_not_match_other_extensions(self):
        # .json 里的 ".js" 不能被当成 js 后缀，否则引用会被改坏
        for url in ("/static/samples.json", "/static/logo.png", "/static/a.woff"):
            self.assertIsNone(script.URL_RE.search(url), url)

    def test_json_suffix_is_not_truncated(self):
        match = script.URL_RE.search("/static/vendor/strudel-1.3.0/samples.json")
        self.assertIsNone(match)


if __name__ == "__main__":
    unittest.main()
