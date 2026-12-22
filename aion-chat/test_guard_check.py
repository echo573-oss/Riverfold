"""scripts/guard-check.py 单元测试（全部在临时目录内构造样本，不触碰真实 data/）。"""
from __future__ import annotations

import hashlib
import importlib.util
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "guard-check.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("_aionshome_guard_check_test", GUARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # 先注册到 sys.modules，避免 Python 3.11 @dataclass 解析字符串标注时找不到模块
    import sys
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class GuardCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.guard = _load_guard()

    def _write(self, root: Path, rel: str, content: str) -> Path:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_forbidden_paths(self) -> None:
        violations = self.guard.check_forbidden_paths([
            "aion-chat/data/chat.db",
            ".codex-attachments/demo.png",
            "aion-chat/_ondemand_tts_backup/voice.py",
            "_scan_tmp.py",
            ".env",
            "certs/server.key",
            # 允许路径
            "aion-chat/data/intimacy_play_pool.json",
            "aion-chat/data/uploads/.gitkeep",
            "aion-chat/.env.example",
            "scripts/ok.py",
        ])
        bad_paths = [v.path for v in violations]
        self.assertEqual(
            bad_paths,
            [
                "aion-chat/data/chat.db",
                ".codex-attachments/demo.png",
                "aion-chat/_ondemand_tts_backup/voice.py",
                "_scan_tmp.py",
                ".env",
                "certs/server.key",
            ],
        )

    def test_ctx_transcript_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                "aion-chat/bad_chat.py",
                'msg = context_message(CTX_TRANSCRIPT, "历史")\n',
            )
            self._write(
                root,
                "aion-chat/bad_dict.py",
                'msg = {"role": "user", "_ctx": CTX_TRANSCRIPT, "_timeline_sender": "user"}\n',
            )
            self._write(
                root,
                "aion-chat/context_builder.py",
                'note = context_message(CTX_TRANSCRIPT, "读法说明")\n',
            )
            self._write(
                root,
                "aion-chat/ok_reader.py",
                'if context_kind(m) == CTX_TRANSCRIPT:\n    pass\n',
            )
            self._write(
                root,
                "aion-chat/test_sample.py",
                'm = context_message(CTX_TRANSCRIPT, "测试允许")\n',
            )
            targets = [
                "aion-chat/bad_chat.py",
                "aion-chat/bad_dict.py",
                "aion-chat/context_builder.py",
                "aion-chat/ok_reader.py",
                "aion-chat/test_sample.py",
            ]
            violations = self.guard.check_ctx_transcript(root, targets)
            bad_paths = {v.path for v in violations}
            self.assertEqual(bad_paths, {"aion-chat/bad_chat.py", "aion-chat/bad_dict.py"})

    def test_resident_boundary_debt_is_not_a_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, path = Path(tmp), "aion-chat/example.py"
            check = self.guard.check_resident_boundaries
            self._write(root, path, """
def legacy(actor):
    return 'aion' if actor else 'connor'
""")
            old, = check(root, [path])
            self._write(root, path, """
def legacy(actor):
    return 'connor' if actor else 'aion'
def bad(actor):
    if actor == 'future':
        return ['aion','connor']
    a = 'SELECT * FROM chatroom_memories WHERE id=?'
    b = 'UPDATE messages SET content=?'
    mark_covered(db, 'second', ids)
    mark_covered(db, 'second', ids)
""")
            issues = check(root, [path])
            self.assertEqual({v.message for v in issues}, {
                "identity_default", "identity_branch", "member_list", "memory_sql",
                "private_write", "coverage_owner",
            })
            self.assertEqual(len({v.fingerprint for v in issues}), 7)
            self.assertNotIn(old.fingerprint, {v.fingerprint for v in issues})
            self._write(root, path, "scenes.require_member(kind, actor)\nawait insert_private_message(db, data)")
            self.assertEqual(check(root, [path]), [])

    def test_room_writes_require_a_preceding_room_check_in_the_same_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, path = Path(tmp), "aion-chat/example.py"
            self._write(root, path, """
async def ok():
    await scenes.check_room(db, room_id, actor)
    await db.execute("INSERT INTO chatroom_messages VALUES (?)")
async def late():
    await db.execute("INSERT OR IGNORE INTO chatroom_messages VALUES (?)")
    await scenes.check_room(db, room_id, actor)
async def other():
    async def nested():
        await scenes.check_room(db, room_id, actor)
    await db.execute("REPLACE INTO chatroom_messages VALUES (?)")
async def life():
    await scenes.require_life_room(db, room_id, "system")
    await db.execute("INSERT INTO chatroom_messages VALUES (?)")
""")
            hits = self.guard.check_resident_boundaries(root, [path])
            self.assertEqual([(v.message, v.line) for v in hits], [("room_write", 6), ("room_write", 11)])

    def test_frozen_room_slot_columns_are_only_touched_by_the_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = '''
a = "SELECT aion_model, connor_model FROM chatroom_rooms WHERE id=?"
b = "UPDATE chatroom_rooms SET connor_persona=? WHERE id=?"
c = "CREATE TABLE chatroom_rooms (id TEXT, aion_persona TEXT DEFAULT '')"
d = "SELECT model FROM chatroom_members WHERE room_id=?"
e = cfg.get("connor_model")
'''
            for rel in ("aion-chat/example.py", "aion-chat/scene_migration.py"):
                self._write(root, rel, source)
            hits = self.guard.check_resident_boundaries(root, ["aion-chat/example.py", "aion-chat/scene_migration.py"])
            self.assertEqual([(v.path, v.message, v.line) for v in hits],
                             [("aion-chat/example.py", "room_slot_sql", 2), ("aion-chat/example.py", "room_slot_sql", 3)])

    def test_private_broadcast_requires_transaction_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "aion-chat/routes/cards.py"
            self._write(root, rel, """
async def edit(scope, db, data):
    kind = "msg_updated" if scope == "private" else "chatroom_msg_updated"
    await manager.broadcast({"type": kind, "data": data})
    await manager.broadcast({"type": "msg_deleted", "data": data})
    await manager.broadcast({"type": "chatroom_msg_updated", "data": data})
    event = await update_private_message(db, "m", content="ok")
    await manager.broadcast(event)
""")
            hits = self.guard.check_private_broadcast(root, [rel])
            self.assertEqual([hit.line for hit in hits], [4, 5])

    def test_room_broadcast_requires_transaction_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "aion-chat/routes/room_cards.py"
            self._write(root, rel, """
async def edit(db, data, seq):
    await manager.broadcast({"type": "chatroom_msg_updated", "data": data})
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": data})
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": data}, seq)
    await manager.broadcast({"type": "chatroom_msg_created", "data": data, "sync_seq": None})
    await broadcast_after_commit(manager, {"type": "chatroom_msg_created", "data": data})
    event = await update_room_message(db, data, content="ok")
    await manager.broadcast(event)
""")
            hits = self.guard.check_room_broadcast(root, [rel])
            self.assertEqual([(hit.rule, hit.line) for hit in hits], [("room_broadcast", 3), ("room_broadcast", 4)])
            self.assertTrue(all(hit.fingerprint is None for hit in hits))

    def test_room_store_calls_need_the_same_preceding_room_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, path, store = Path(tmp), "aion-chat/example.py", "aion-chat/room_messages.py"
            self._write(root, path, """
async def ok(db, message):
    await scenes.check_room(db, message["room_id"], "system")
    return await insert_room_message(db, message)
async def bad(db, message):
    return await insert_room_message(db, message)
""")
            # 存储边界只管写入与登记，核对由调用方做：它自己的 SQL 不算未核对的房间写入。
            self._write(root, store, 'async def insert_room_message(db, m):\n'
                                     '    await db.execute("INSERT INTO chatroom_messages VALUES (?)")\n')
            hits = self.guard.check_resident_boundaries(root, [path, store])
            self.assertEqual([(v.path, v.message, v.line) for v in hits], [(path, "room_write", 6)])

    def test_bare_sqlite_db_path_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "aion-chat/legacy.py", f"conn = {'sqlite3'}.connect(DB_PATH)\n")
            self._write(root, "aion-chat/new_bad.py", f"db = {'sqlite3'}.connect(config.DB_PATH, timeout=5)\n")
            self._write(
                root,
                "aion-chat/allowed.py",
                f"ro = {'sqlite3'}.connect(Path(DB_PATH).as_uri() + '?mode=ro', uri=True)\n"
                f"ok = {'sqlite3'}.connect(LOG_DB_PATH)  # guard: allow-bare-sqlite\n",
            )
            targets = ["aion-chat/legacy.py", "aion-chat/new_bad.py", "aion-chat/allowed.py"]

            # 首次无基线：legacy 与 new_bad 均报错
            v_no_base, debt0 = self.guard.run_checks(root, targets, all_mode=False, baseline_path=None)
            self.assertEqual(debt0, 0)
            self.assertEqual([v.path for v in v_no_base], ["aion-chat/legacy.py", "aion-chat/new_bad.py"])

            # 把 legacy 写入基线：只拦截 new_bad
            baseline_file = root / "scripts" / "guard-baseline.json"
            legacy_fp = v_no_base[0].fingerprint
            self.guard.save_baseline(baseline_file, [legacy_fp])
            v_with_base, debt1 = self.guard.run_checks(
                root, targets, all_mode=False, baseline_path=baseline_file
            )
            self.assertEqual(debt1, 1)
            self.assertEqual([v.path for v in v_with_base], ["aion-chat/new_bad.py"])

    def test_system_logs_slice_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(
                root,
                "aion-chat/static/chat.js",
                "// ── 系统日志 ──\nfunction addSystemLog(){}\n// ── 星标消息 ──\n",
            )
            self._write(
                root,
                "aion-chat/static/chatroom.js",
                "async function fetchChatroomModels(){}\nfunction crHandleDebug(data){}\n",  # 顺序倒置
            )
            violations = self.guard.check_system_logs_markers(
                root, ["aion-chat/static/chat.js", "aion-chat/static/chatroom.js"]
            )
            self.assertEqual([v.path for v in violations], ["aion-chat/static/chatroom.js"])

    def test_private_info_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_openai_key = "sk-" + ("A1b2C3d4E5" * 3)
            self._write(
                root,
                "aion-chat/bad_cfg.py",
                f'PEER = "100.88.12.34"\nKEY = "{fake_openai_key}"\nPATH = r"D:\\obvault\\DiaryInbox"\n',
            )
            self._write(
                root,
                "aion-chat/ok_cfg.py",
                'DOC_IP = "100.64.0.1"\nCIDR = "100.64.0.0/10"\nEX = r"C:\\Users\\<user>\\AppData"\n',
            )
            self._write(
                root,
                "aion-chat/life_diary.py",
                'DEFAULT = r"D:\\obvault\\DiaryInbox"\n',
            )
            self._write(
                root,
                "aion-chat/test_private.py",
                'TEST_IP = "100.88.12.34"\n',
            )
            violations = self.guard.check_private_info(
                root,
                [
                    "aion-chat/bad_cfg.py",
                    "aion-chat/ok_cfg.py",
                    "aion-chat/life_diary.py",
                    "aion-chat/test_private.py",
                ],
            )
            self.assertEqual(len(violations), 3)
            self.assertTrue(all(v.path == "aion-chat/bad_cfg.py" for v in violations))
            # 确保生成的基线指纹不泄露明文密钥或 IP
            for v in violations:
                self.assertNotIn("100.88.12.34", v.fingerprint or "")
                self.assertNotIn(fake_openai_key, v.fingerprint or "")

    def test_static_version_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js_bytes = b"console.log('demo');\n"
            digest = hashlib.sha256(js_bytes).hexdigest()[:6]
            today = time.strftime("%Y%m%d")

            js_path = root / "aion-chat" / "static" / "demo.js"
            js_path.parent.mkdir(parents=True, exist_ok=True)
            js_path.write_bytes(js_bytes)

            # 1. ?v= 过期 + 引用不存在资源
            self._write(
                root,
                "aion-chat/static/demo.html",
                '<script src="/static/demo.js?v=20200101-000000"></script>\n'
                '<script src="/static/missing.js?v=1"></script>\n',
            )
            stale_vs = self.guard.check_static_versions(
                root, ["aion-chat/static/demo.js", "aion-chat/static/demo.html"], all_mode=False
            )
            self.assertEqual(len(stale_vs), 2)

            # 2. 更新为正确 ?v= 并移除失效引用后通过
            self._write(
                root,
                "aion-chat/static/demo.html",
                f'<script src="/static/demo.js?v={today}-{digest}"></script>\n',
            )
            ok_vs = self.guard.check_static_versions(
                root, ["aion-chat/static/demo.js", "aion-chat/static/demo.html"], all_mode=False
            )
            self.assertEqual(ok_vs, [])

    def test_forbidden_paths_case_insensitive_and_extra_secrets(self) -> None:
        violations = self.guard.check_forbidden_paths([
            "Aion-Chat/Data/chat.db",
            "aion-chat/.ENV",
            "AION-CHAT/_ondemand_tts_backup/voice.py",
            "certs/SERVER.KEY",
        ])
        self.assertEqual(len(violations), 4)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_proj = "sk-proj-" + ("a1B2c3D4" * 3)
            fake_gh = "github_pat_" + ("Z9y8X7w6" * 4)
            fake_ghp = "ghp_" + ("A1b2C3d4E5" * 3)
            fake_aws = "AKIA" + "1234567890ABCDEF"
            # 分段拼接避免触发仓库自身扫描
            fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----"
            self._write(
                root,
                "aion-chat/leak_extra.py",
                f'A="{fake_proj}"\nB="{fake_gh}"\nB2="{fake_ghp}"\nC="{fake_aws}"\nD="{fake_pem}"\n',
            )
            hits = self.guard.check_private_info(root, ["aion-chat/leak_extra.py"])
            self.assertEqual(len(hits), 5)

    def test_read_text_decodes_utf16_and_checks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_key = "sk-" + ("A1b2C3d4E5" * 3)
            target = root / "aion-chat" / "u16.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f'KEY = "{fake_key}"\n'.encode("utf-16"))
            hits = self.guard.check_private_info(root, ["aion-chat/u16.py"])
            self.assertEqual(len(hits), 1)

    def test_git_failure_and_corrupt_baseline_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_baseline = root / "baseline.json"
            bad_baseline.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.guard.load_baseline(bad_baseline)
            # 在非 Git 目录跑 --staged 必须返回非零，绝不能静默输出 0 处问题通过
            rc = self.guard.main(["--repo-root", str(root), "--staged"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
