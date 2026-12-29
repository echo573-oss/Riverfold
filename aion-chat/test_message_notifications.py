import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class MessageNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_returns_only_latest_incoming_cursor_from_each_existing_scope(self):
        if __name__ != "__main__":
            result = subprocess.run([sys.executable, __file__], capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return
        with tempfile.TemporaryDirectory() as isolated:
            previous = os.environ.get("AIONSHOME_DATA_DIR")
            os.environ["AIONSHOME_DATA_DIR"] = isolated
            try:
                import config
                import database
                from fastapi import FastAPI
                from fastapi.testclient import TestClient
                from routes.message_notifications import router

                root = Path(isolated).resolve()
                for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
                    self.assertTrue(Path(path).resolve().is_relative_to(root), path)
                await database.init_db()
                async with database.get_db() as db:
                    await db.executemany(
                        "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, 1, 1)",
                        [("direct", "直接聊天"), ("user-only", "无收到消息")],
                    )
                    await db.executemany(
                        "INSERT INTO messages (id, conv_id, role, created_at, content) VALUES (?, ?, ?, ?, '私密正文')",
                        [("older", "direct", "assistant", 10), ("a", "direct", "assistant", 11),
                         ("b", "direct", "assistant", 11), ("own", "direct", "user", 12),
                         ("notice", "direct", "system", 13), ("own2", "user-only", "user", 14)],
                    )
                    await db.executemany(
                        "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?, ?, ?, 1, 1)",
                        [("group", "群聊", "group"), ("other", "Lumi私聊", "connor_1v1")],
                    )
                    # 空署名是旧库可能残留的非法行；库内成员断言现在会拒绝写入，这里绕过断言构造它。
                    await db.execute("DROP TRIGGER IF EXISTS trg_chatroom_messages_revoked")
                    await db.executemany(
                        "INSERT INTO chatroom_messages (id, room_id, sender, created_at, content) VALUES (?, ?, ?, ?, '私密正文')",
                        [("aion", "group", "aion", 20), ("connor", "group", "connor", 21),
                         ("user", "group", "user", 22), ("system", "group", "system", 23),
                         ("blank", "group", "", 24), ("independent", "other", "connor", 25)],
                    )
                    await db.commit()
                app = FastAPI()
                app.include_router(router)
                with TestClient(app) as client:
                    response = client.get("/api/message-notifications/latest")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertNotIn("私密正文", response.text)
                    snapshot = response.json()
                    self.assertGreater(snapshot["as_of"], 25)
                    self.assertCountEqual(snapshot["latest"], [
                        dict(kind="chat", scope_id="direct", id="b", created_at=11),
                        dict(kind="chatroom", scope_id="group", id="connor", created_at=21),
                        dict(kind="lumi", scope_id="other", id="independent", created_at=25),
                    ])
                    self.assertEqual(snapshot["read_state"], {"baseline": None, "read": {}})

                    # 非法参数被拒绝
                    bad = client.post("/api/message-notifications/read", json={"kind": "chat", "scope_id": ""})
                    self.assertEqual(bad.status_code, 400)

                    # 单会话游标持久化且单调前进不倒退
                    r1 = client.post(
                        "/api/message-notifications/read",
                        json={"kind": "chat", "scope_id": "direct", "cursor": [11, "b"], "baseline": 10},
                    )
                    self.assertEqual(r1.status_code, 200)
                    self.assertEqual(r1.json()["read_state"]["baseline"], 10.0)
                    self.assertEqual(r1.json()["read_state"]["read"]["chat:direct"], [11.0, "b"])

                    r_old = client.post(
                        "/api/message-notifications/read",
                        json={"kind": "chat", "scope_id": "direct", "cursor": [10, "older"]},
                    )
                    self.assertEqual(r_old.status_code, 200)
                    self.assertEqual(r_old.json()["read_state"]["read"]["chat:direct"], [11.0, "b"])

                    # 按分类一键全部已读：只清 lumi，不误清 chatroom
                    r_all = client.post(
                        "/api/message-notifications/read",
                        json={"mark_all_kind": "lumi"},
                    )
                    self.assertEqual(r_all.status_code, 200)
                    read_map = r_all.json()["read_state"]["read"]
                    self.assertEqual(read_map["chatroom:other"], [25.0, "independent"])
                    self.assertNotIn("chatroom:group", read_map)

                    # 再次拉取 latest 能看到跨端已读状态
                    after = client.get("/api/message-notifications/latest").json()
                    self.assertEqual(after["read_state"]["read"]["chat:direct"], [11.0, "b"])
                    self.assertEqual(after["read_state"]["read"]["chatroom:other"], [25.0, "independent"])
            finally:
                if previous is not None:
                    os.environ["AIONSHOME_DATA_DIR"] = previous
                else:
                    os.environ.pop("AIONSHOME_DATA_DIR", None)


if __name__ == "__main__":
    unittest.main()
