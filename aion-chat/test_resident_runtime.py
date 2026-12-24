"""第二批 2B：居民登记文件、线路解析、点名与轮换的纯逻辑。

合成数据；登记文件只写在临时目录，不读真实配置。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chatroom
import group_turns
import resident_runtime
import resident_scenes as scenes
import residents as r

GUEST = "5b0f4f3e-9d5c-4c4e-8f43-6f4f1c1b2a77"
TWIN = "5b7e2c1a-0f3d-4b8e-9a6c-2d4e6f8a0b1c"
ROUTES = {
    "api-red": {"provider": "deepseek", "model": "r"},
    "api-old": {"provider": "deepseek", "model": "o"},
    "cli-x": {"provider": "codex_cli", "model": "c"},
    "agy-acp": {"provider": "antigravity_acp", "model": "a"},
    "acp-x": {"provider": "kiro_acp", "model": "k"},
    "agy-hidden": {"provider": "antigravity_cli", "model": "h"},
    "coding-x": {"provider": "coding_agent", "model": "dev"},
}


def write(root: Path, payload) -> Path:
    path = root / r.DIRECTORY_FILE
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
                    encoding="utf-8")
    return path


class DirectoryFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_missing_file_keeps_only_the_original_two(self):
        directory = r.load_directory(self.root / r.DIRECTORY_FILE)
        self.assertEqual(set(directory._records), set(r.LEGACY_IDS))

    def test_entries_describe_data_and_deactivation_keeps_history(self):
        path = write(self.root, {"residents": [
            {"id": GUEST, "name": "小满", "persona": "爱折纸", "route": "api-red"},
            {"id": TWIN, "name": "小满", "active": False}]})
        directory = r.load_directory(path)
        self.assertEqual(directory.history(GUEST).persona, "爱折纸")
        self.assertEqual(directory.history(GUEST).route, "api-red")
        self.assertEqual(directory.require(GUEST), GUEST)
        # 同名允许：名字只用于显示；停用后仍能按原名认出历史署名，但不能再发言。
        self.assertEqual(directory.history(TWIN).name, "小满")
        with self.assertRaises(r.IdentityError):
            directory.require(TWIN)

    def test_any_invalid_entry_rejects_the_whole_file(self):
        bad = [
            "{不是 JSON",
            {"residents": {"id": GUEST}},
            {"residents": [{"id": "aion", "name": "冒名"}]},
            {"residents": [{"id": "user", "name": "保留字"}]},
            {"residents": [{"id": GUEST.upper(), "name": "非规范"}]},
            {"residents": [{"id": GUEST, "name": "  "}]},
            {"residents": [{"id": GUEST, "name": "甲"}, {"id": GUEST, "name": "乙"}]},
            {"residents": [{"id": GUEST, "name": "甲", "members": ["g"]}]},
            {"residents": [{"id": GUEST, "name": "甲", "active": "yes"}]},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                with self.assertRaises((r.IdentityError, ValueError)):
                    r.load_directory(write(self.root, payload))

    def test_broken_file_only_disables_new_residents(self):
        import config
        write(self.root, "{坏了")
        with patch.object(config, "DATA_DIR", self.root), patch.object(r, "DIRECTORY", r.DIRECTORY):
            with self.assertLogs("residents", "ERROR"):
                directory = r.reload_directory()
            self.assertEqual(set(directory._records), set(r.LEGACY_IDS))
            write(self.root, {"residents": [{"id": GUEST, "name": "小满"}]})
            self.assertEqual(r.reload_directory().require(GUEST), GUEST)

    def test_persona_sources_stay_named_for_the_original_two(self):
        directory = r.Directory([*(r.DIRECTORY.history(k) for k in r.LEGACY_IDS),
                                 r.Resident("小满", GUEST, persona="爱折纸")])
        with patch.object(r, "DIRECTORY", directory):
            self.assertEqual(r.persona_source(r.PRIMARY), r.WORLDBOOK_PERSONA)
            self.assertEqual(r.persona_source(r.COMPANION), r.CHATROOM_PERSONA)
            self.assertEqual(r.persona_source(GUEST), r.DIRECTORY_PERSONA)
            self.assertEqual(r.persona_text(GUEST), "爱折纸")
            with self.assertRaises(r.IdentityError):
                r.persona_text(r.PRIMARY)


def roster(*members, overrides=None):
    stints = [scenes.Stint("user", 0, 0)]
    for position, member in enumerate(members, 1):
        stints.append(scenes.Stint(member, position, 0, model=(overrides or {}).get(member, "")))
    return scenes.Roster("g", scenes.GROUP, 1, tuple(stints))


class RouteTests(unittest.TestCase):
    def setUp(self):
        import config
        self.enterContext(patch.dict(config.MODELS, ROUTES))
        self.enterContext(patch.object(config, "DEPRECATED_MODEL_KEYS", {"api-old"}))
        self.enterContext(patch.object(r, "DIRECTORY", r.Directory([
            *(r.DIRECTORY.history(k) for k in r.LEGACY_IDS),
            r.Resident("小满", GUEST, route="api-red"), r.Resident("小麦", TWIN, route="agy-hidden")])))

    def test_scene_override_wins_over_the_resident_binding(self):
        self.assertEqual(resident_runtime.resident_route(roster(GUEST), GUEST), "api-red")
        self.assertEqual(resident_runtime.resident_route(roster(GUEST, overrides={GUEST: "api-red"}), GUEST), "api-red")
        for key in ("cli-x", "agy-acp", "acp-x"):
            with self.subTest(key=key):
                self.assertEqual(resident_runtime.resident_route(roster(GUEST, overrides={GUEST: key}), GUEST), key)

    def test_invalid_routes_fail_explicitly_instead_of_falling_back(self):
        cases = [
            (roster(GUEST, overrides={GUEST: "不存在"}), GUEST),      # 无效覆盖不等于缺省
            (roster(GUEST, overrides={GUEST: "api-old"}), GUEST),     # 已停用线路
            (roster(GUEST, overrides={GUEST: "agy-hidden"}), GUEST),  # 已隐藏旧 CLI 线路不放行
            (roster(GUEST, overrides={GUEST: "coding-x"}), GUEST),    # 未审计编码代理线路默认拒绝
            (roster(TWIN), TWIN),                                     # 绑定本身未通过隔离核验
        ]
        for current, actor in cases:
            with self.subTest(actor=actor, stints=current.stints):
                with self.assertRaises(resident_runtime.RouteError):
                    resident_runtime.resident_route(current, actor)
        with patch.object(r, "DIRECTORY", r.Directory([*(r.DIRECTORY.history(k) for k in r.LEGACY_IDS),
                                                       r.Resident("小满", GUEST)])):
            with self.assertRaises(resident_runtime.RouteError):
                resident_runtime.resident_route(roster(GUEST), GUEST)

    def test_original_two_keep_their_named_bindings(self):
        for actor in r.LEGACY_IDS:
            with self.assertRaises(r.IdentityError):
                resident_runtime.resident_route(roster(*r.LEGACY_IDS), actor)

    def test_scene_access(self):
        legacy = roster(*r.LEGACY_IDS)
        expanded = roster(*r.LEGACY_IDS, GUEST)
        reduced = roster(r.PRIMARY)
        self.assertTrue(resident_runtime.full_access(legacy, r.PRIMARY))
        self.assertTrue(resident_runtime.full_access(reduced, r.PRIMARY))
        self.assertFalse(resident_runtime.full_access(expanded, r.PRIMARY))
        self.assertFalse(resident_runtime.full_access(expanded, GUEST))


class MentionAndTurnTests(unittest.TestCase):
    def setUp(self):
        group_turns.reset()
        self.addCleanup(group_turns.reset)

    def test_mentions_follow_text_order_and_ignore_absent_members(self):
        labels = {"user": "读者", "aion": "甲", "connor": "乙", GUEST: "小满", TWIN: "小麦"}
        speakers = ("aion", GUEST, TWIN)
        cases = [
            ("@小满 你说", [GUEST]),
            ("@小麦 @甲 你们先后来", [TWIN, "aion"]),
            ("@乙 不在房里", []),
            ("@读者 是我自己", []),
            ("邮箱 a@小满.com", []),
            ("普通聊天", []),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(chatroom.resolve_mentions(text, labels, speakers), expected)

    def test_shared_names_mention_every_holder_in_room_order(self):
        labels = {"user": "读者", "aion": "小满", GUEST: "小满", TWIN: "小满星"}
        self.assertEqual(chatroom.resolve_mentions("@小满 你们好", labels, ("aion", GUEST, TWIN)), ["aion", GUEST])
        self.assertEqual(chatroom.resolve_mentions("@小满星 你好", labels, ("aion", GUEST, TWIN)), [TWIN])

    def test_unmentioned_turns_take_two_and_rotate_by_room_order(self):
        speakers = ("aion", "connor", GUEST, TWIN)
        turns = [group_turns.unmentioned("g", speakers) for _ in range(5)]
        self.assertEqual(turns, [("aion", "connor"), ("connor", GUEST), (GUEST, TWIN), (TWIN, "aion"),
                                 ("aion", "connor")])
        self.assertEqual(group_turns.unmentioned("other", (GUEST,)), (GUEST,))
        self.assertEqual(group_turns.unmentioned("empty", ()), ())

    def test_ai_chat_is_bounded_and_everyone_speaks_once_per_round(self):
        self.assertEqual(group_turns.ai_chat_rounds(99), group_turns.AI_CHAT_MAX_ROUNDS)
        self.assertEqual(group_turns.ai_chat_rounds(None), 1)
        self.assertEqual(group_turns.ai_chat_rounds("x"), 1)
        self.assertEqual(group_turns.ai_chat_order("g", ("aion", GUEST, TWIN)), ("aion", GUEST, TWIN))
        self.assertEqual(group_turns.ai_chat_order("g", ("aion", GUEST, TWIN)), (GUEST, TWIN, "aion"))


if __name__ == "__main__":
    unittest.main()
