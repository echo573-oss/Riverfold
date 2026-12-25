"""私聊与聊天室共用样式的约束：共享层先于页面样式加载（系统日志样式保持原有的页面之后位置）；
共享组件不再在两份页面样式里各抄一遍。"""
import re
import unittest
from pathlib import Path


STATIC = Path(__file__).resolve().parent / "static"
SHARED = ("chat-shared.css", "chat-song.css")
# 系统日志样式本来就是两页共用的文件，排在页面样式之后（保持原有顺序）；本轮把日志详情卡片也收进了这里。
AFTER_PAGE = ("syslog-archive.css",)
GUARDED = SHARED + AFTER_PAGE
PAGES = (("chat.html", "chat.css"), ("chatroom.html", "chatroom.css"))


def _norm(text):
    return re.sub(r"\s+", " ", text).strip()


def _norm_body(body):
    decls = []
    for raw in body.split(";"):
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        decls.append(f"{_norm(key).lower()}:{_norm(value)}")
    return ";".join(decls)


def _rules(css):
    """返回 [(外层 @media/@supports, 选择器, 归一化声明)]；@keyframes 等整体跳过。"""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules, ctx, i, n = [], [], 0, len(css)
    while i < n:
        j = i
        while j < n and css[j] not in "{};":
            j += 1
        if j >= n:
            break
        prelude = _norm(css[i:j])
        if css[j] == "}":
            if ctx:
                ctx.pop()
            i = j + 1
            continue
        if css[j] == ";":
            i = j + 1
            continue
        if re.match(r"@(media|supports)\b", prelude):
            ctx.append(prelude)
            i = j + 1
            continue
        depth, k = 1, j + 1
        while k < n and depth:
            depth += {"{": 1, "}": -1}.get(css[k], 0)
            k += 1
        if not prelude.startswith("@"):
            selector = ", ".join(_norm(s) for s in prelude.split(","))
            rules.append((tuple(ctx), selector, _norm_body(css[j + 1:k - 1])))
        i = k
    return rules


def _read(name):
    return (STATIC / name).read_text(encoding="utf-8")


def _owned_classes():
    owned = set()
    for name in GUARDED:
        for _, selector, _ in _rules(_read(name)):
            owned.update(c for c in re.findall(r"\.([\w-]+)", selector) if "-" in c)
    return owned


class ChatSharedStylesTests(unittest.TestCase):
    def test_pages_load_shared_layers_before_page_styles(self):
        for html_name, page_css in PAGES:
            with self.subTest(page=html_name):
                html = _read(html_name)
                positions = []
                for css in (*SHARED, page_css):
                    match = re.search(rf'href="/static/{re.escape(css)}\?v=\d{{8}}-[0-9a-f]{{6}}"', html)
                    self.assertIsNotNone(match, f"{html_name} 需要带版本号引用 {css}")
                    positions.append(match.start())
                self.assertEqual(positions, sorted(positions), "共享样式必须排在页面样式之前，页面才能继续覆盖")

    def test_pages_keep_syslog_archive_after_page_styles(self):
        for html_name, page_css in PAGES:
            with self.subTest(page=html_name):
                html = _read(html_name)
                page = re.search(rf'href="/static/{re.escape(page_css)}\?v=\d{{8}}-[0-9a-f]{{6}}"', html)
                self.assertIsNotNone(page)
                for css in AFTER_PAGE:
                    match = re.search(rf'href="/static/{re.escape(css)}\?v=\d{{8}}-[0-9a-f]{{6}}"', html)
                    self.assertIsNotNone(match, f"{html_name} 需要带版本号引用 {css}")
                    self.assertGreater(match.start(), page.start(), f"{css} 一直排在页面样式之后，别改动它的位置")
        self.assertIn(".syslog-tool-card {", _read("syslog-archive.css"))

    def test_shared_rules_are_not_copied_back_into_page_styles(self):
        shared = {rule for name in GUARDED for rule in _rules(_read(name))}
        for _, page_css in PAGES:
            with self.subTest(page=page_css):
                copied = sorted(rule[1] for rule in _rules(_read(page_css)) if rule in shared)
                self.assertEqual(copied, [], "这些规则已在共享样式里，页面样式不要再抄一份")

    def test_shared_components_are_not_duplicated_between_pages(self):
        owned = _owned_classes()
        self.assertIn("song-player-sheet", owned)
        self.assertIn("link-preview-card", owned)
        self.assertIn("syslog-tool-card", owned)
        chat_rules = set(_rules(_read("chat.css")))
        both = [rule for rule in _rules(_read("chatroom.css")) if rule in chat_rules]
        duplicated = sorted(rule[1] for rule in both if owned & set(re.findall(r"\.([\w-]+)", rule[1])))
        self.assertEqual(duplicated, [], "两页一模一样的共享组件样式请写进 chat-shared.css / chat-song.css / syslog-archive.css")

    def test_intimacy_preview_stays_after_page_modal_rules(self):
        # 亲密玩法预览嵌在页面 .modal 里：宽度、标题外边距、禁用按钮都靠排在 .modal 规则之后覆盖，
        # 抽进先加载的共享层会被 .modal / .modal h3 / .modal .btn-row button 反压，所以留在页面样式。
        for _, page_css in PAGES:
            with self.subTest(page=page_css):
                css = _read(page_css)
                modal = re.search(r"(?m)^\.modal\s*\{", css)
                self.assertIsNotNone(modal)
                for pattern in (r"^\.intimacy-preview-modal\s*\{[^}]*max-width:\s*460px",
                                r"^\.intimacy-preview-header h3\s*\{[^}]*margin:\s*0",
                                r"^\.intimacy-preview-modal button:disabled\s*\{"):
                    found = re.search("(?m)" + pattern, css)
                    self.assertIsNotNone(found, pattern)
                    self.assertGreater(found.start(), modal.start(), pattern)
        for name in SHARED:
            self.assertNotIn("intimacy-preview", _read(name))

    def test_link_preview_keeps_page_specific_width(self):
        expected = {"chat.css": "min(280px, 100%)", "chatroom.css": "min(270px, 100%)"}
        for page_css, width in expected.items():
            with self.subTest(page=page_css):
                rules = [r for r in _rules(_read(page_css)) if r[0] == () and r[1] == ".link-preview-card"]
                self.assertEqual(len(rules), 1)
                self.assertIn(f"width:{width}", rules[0][2])


if __name__ == "__main__":
    unittest.main()
