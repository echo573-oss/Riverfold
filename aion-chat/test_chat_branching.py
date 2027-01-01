"""通用历史聊天分支核心与统一 HTTP API 增量单测（覆盖岚与 Lumi 私聊分支到测试窗口）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# 在导入业务模块前确保数据目录隔离（兼容 run-tests.ps1 已注入的 AIONSHOME_DATA_DIR）
_REAL_DATA_DIR = (Path(__file__).resolve().parent / "data").resolve()
if not os.environ.get("AIONSHOME_DATA_DIR"):
    os.environ["AIONSHOME_DATA_DIR"] = tempfile.mkdtemp(prefix="aionshome_chat_branch_test_")

_AION_CHAT_DIR = str(Path(__file__).resolve().parent)
if _AION_CHAT_DIR not in sys.path:
    sys.path.insert(0, _AION_CHAT_DIR)

import config
import database
import chat_branching
import persona_lab_adapters  # noqa: F401
import persona_lab_core
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routes import chat_branch as chat_branch_routes
from routes import persona_lab as persona_lab_routes

_EXPECTED_DATA_ROOT = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
assert Path(config.DATA_DIR).resolve() != _REAL_DATA_DIR, f"DATA_DIR 命中真实目录: {config.DATA_DIR}"
assert str(Path(config.DATA_DIR).resolve()).startswith(str(_EXPECTED_DATA_ROOT)), f"DATA_DIR 未隔离: {config.DATA_DIR}"
assert str(Path(config.DB_PATH).resolve()).startswith(str(_EXPECTED_DATA_ROOT)), f"DB_PATH 未隔离: {config.DB_PATH}"
assert str(Path(database.DB_PATH).resolve()).startswith(str(_EXPECTED_DATA_ROOT)), f"database.DB_PATH 未隔离: {database.DB_PATH}"


async def _seed_formal_chats():
    await database.init_db()
    async with database.get_db() as db:
        for table in (
            "persona_lab_logs",
            "persona_lab_messages",
            "persona_lab_windows",
            "messages",
            "conversations",
            "chatroom_messages",
            "chatroom_rooms",
        ):
            await db.execute(f"DELETE FROM {table}")

        # 岚正式私聊窗口
        await db.execute(
            "INSERT INTO conversations(id, title, model, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            ("conv-aion-1", "周末听歌闲聊", "gemini-3-flash", 1000.0, 1060.0),
        )
        aion_msgs = [
            ("am-1", "conv-aion-1", "user", "今天想听点安静的歌", 1001.0),
            ("am-2", "conv-aion-1", "assistant", "好呀，雨声配钢琴怎么样<meta>internal</meta>", 1002.0),
            ("am-sys", "conv-aion-1", "system", "系统提示不应进入快照", 1002.5),
            ("am-3", "conv-aion-1", "user", "换个更温暖一点的", 1003.0),
            ("am-4", "conv-aion-1", "assistant", "那就听原声吉他吧", 1004.0),
            ("am-5", "conv-aion-1", "user", "分支之后才聊的新话题", 1005.0),
            ("am-6", "conv-aion-1", "assistant", "分支之后的回复", 1006.0),
        ]
        for row in aion_msgs:
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, created_at) VALUES(?, ?, ?, ?, ?)",
                row,
            )

        # Lumi 正式私聊窗口（connor_1v1）与群聊房间（group）
        await db.execute(
            "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            ("room-lumi-1", "Lumi 深夜散步", "connor_1v1", 2000.0, 2060.0),
        )
        await db.execute(
            "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            ("room-group-1", "三人客厅", "group", 2000.0, 2060.0),
        )
        lumi_msgs = [
            ("lm-1", "room-lumi-1", "user", "今晚风挺大的", 2001.0),
            ("lm-2", "room-lumi-1", "connor", "外套拉链拉好，别着凉", 2002.0),
            ("lm-3", "room-lumi-1", "user", "买杯热可可吧", 2003.0),
            ("lm-4", "room-lumi-1", "connor", "走，前面街角那家还开着", 2004.0),
        ]
        for row in lumi_msgs:
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES(?, ?, ?, ?, ?)",
                row,
            )
        await db.execute(
            "INSERT INTO chatroom_messages(id, room_id, sender, content, created_at) VALUES(?, ?, ?, ?, ?)",
            ("gm-1", "room-group-1", "user", "群聊消息", 2010.0),
        )
        await db.commit()


class ChatBranchingCoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await _seed_formal_chats()

    async def test_aion_branch_from_user_message_truncates_and_replies_without_duplicating(self):
        allowed_models = [m["model_key"] for m in persona_lab_core.list_lab_models() if m.get("allowed_in_lab")]
        self.assertTrue(allowed_models, "至少应有一个可用于测试窗口的候选模型")
        chosen_model = allowed_models[0]

        result = await chat_branching.create_chat_branch(
            "aion",
            "conv-aion-1",
            "am-3",
            target_type="persona_lab",
            history_limit=4,
            config_overrides={"model_key": chosen_model},
            trigger_reply=False,
        )
        self.assertEqual(result["target_type"], "persona_lab")
        self.assertTrue(result["needs_initial_reply"])
        self.assertFalse(result["reply_started"])

        win = result["window"]
        bm = win["branch_meta"]
        self.assertEqual(bm["source_window_id"], "conv-aion-1")
        self.assertEqual(bm["source_window_title"], "周末听歌闲聊")
        self.assertEqual(bm["source_message_id"], "am-3")
        self.assertEqual(bm["source_message_role"], "user")
        self.assertEqual(bm["source_message_created_at"], 1003.0)
        self.assertEqual(bm["snapshot_count"], 3)
        self.assertFalse(win["config_snapshot"]["include_cross_messages"])
        self.assertTrue(win["config_snapshot"]["include_memory_recall"])
        self.assertEqual(win["config_snapshot"]["memory_recall_mode"], "branch_cutoff")
        self.assertEqual(win["config_snapshot"]["memory_cutoff_ts"], 1003.0)
        self.assertEqual(win["config_snapshot"]["scene_time_mode"], "branch_anchor")
        self.assertFalse(win["config_snapshot"]["include_live_context"])
        self.assertFalse(win["config_snapshot"]["include_system_capabilities"])
        self.assertEqual(win["config_snapshot"]["context_limit"], 4)

        msgs = await persona_lab_core.list_lab_messages(win["id"])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual([m["source"] for m in msgs], ["branch_snapshot"] * 3)
        # 不包含系统消息、不包含原 AI 回复 am-4、不包含分支后的 am-5/am-6，且清理了 <meta>
        self.assertEqual(msgs[1]["content"], "好呀，雨声配钢琴怎么样")
        self.assertEqual(msgs[2]["content"], "换个更温暖一点的")

        # 正式窗口后续新增消息不影响已冻结的分支快照
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, created_at) VALUES(?, ?, ?, ?, ?)",
                ("am-7", "conv-aion-1", "user", "后续正式新消息", 1099.0),
            )
            await db.commit()
        msgs_after_formal = await persona_lab_core.list_lab_messages(win["id"])
        self.assertEqual(len(msgs_after_formal), 3)

        # 用选定模型回答末尾待回复用户消息（不重复写入用户消息）
        async def _fake_stream_ai(messages, model_key, **kwargs):
            yield "那换成暖一点的民谣吉他吧。"

        with patch.object(persona_lab_core, "stream_ai", _fake_stream_ai):
            events = [ev async for ev in persona_lab_core.reply_pending_lab_turn_stream(win["id"])]

        done_events = [ev for ev in events if ev.get("type") == "done"]
        self.assertEqual(len(done_events), 1)
        self.assertEqual(done_events[0]["status"], "ok")

        msgs_after_reply = await persona_lab_core.list_lab_messages(win["id"])
        self.assertEqual(len(msgs_after_reply), 4)
        self.assertEqual(msgs_after_reply[-1]["role"], "assistant")
        self.assertEqual(msgs_after_reply[-1]["source"], "candidate_model")
        self.assertEqual(msgs_after_reply[-1]["content"], "那换成暖一点的民谣吉他吧。")

        # 正式消息表未被测试窗口回复污染
        async with database.get_db() as db:
            cur = await db.execute("SELECT COUNT(*) FROM messages WHERE content LIKE '%民谣吉他%'")
            self.assertEqual((await cur.fetchone())[0], 0)

    async def test_aion_branch_from_ai_reply_and_snapshot_protected_from_regenerate(self):
        result = await chat_branching.create_chat_branch(
            "aion",
            "conv-aion-1",
            "am-4",
            target_type="persona_lab",
            history_limit=10,
        )
        self.assertFalse(result["needs_initial_reply"])
        win = result["window"]
        msgs = await persona_lab_core.list_lab_messages(win["id"])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user", "assistant"])
        self.assertEqual(msgs[-1]["content"], "那就听原声吉他吧")

        # 确认 regenerate 不会删除冻结的 branch_snapshot 回复
        async def _fake_stream_ai(messages, model_key, **kwargs):
            yield "新生成回复"

        with patch.object(persona_lab_core, "stream_ai", _fake_stream_ai):
            _ = [ev async for ev in persona_lab_core.regenerate_lab_last_turn_stream(win["id"])]

        msgs_after = await persona_lab_core.list_lab_messages(win["id"])
        snapshot_contents = [m["content"] for m in msgs_after if m["source"] == "branch_snapshot"]
        self.assertEqual(len(snapshot_contents), 4)
        self.assertIn("那就听原声吉他吧", snapshot_contents)

    async def test_lumi_private_branch_and_reject_group_room(self):
        result = await chat_branching.create_chat_branch(
            "connor",
            "room-lumi-1",
            "lm-3",
            target_type="persona_lab",
            history_limit=4,
        )
        self.assertTrue(result["needs_initial_reply"])
        win = result["window"]
        self.assertEqual(win["persona_id"], "connor")
        self.assertEqual(win["branch_meta"]["source_window_id"], "room-lumi-1")
        self.assertEqual(win["branch_meta"]["source_message_id"], "lm-3")

        msgs = await persona_lab_core.list_lab_messages(win["id"])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[-1]["content"], "买杯热可可吧")

        with self.assertRaises(ValueError):
            await chat_branching.create_chat_branch(
                "connor",
                "room-group-1",
                "gm-1",
                target_type="persona_lab",
            )


class ChatBranchHttpApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await _seed_formal_chats()
        self.app = FastAPI()
        self.app.include_router(chat_branch_routes.router)
        self.app.include_router(persona_lab_routes.router)
        self.client = TestClient(self.app)

    def test_unified_http_api_sources_messages_and_branch_create(self):
        targets_resp = self.client.get("/api/chat-branch/targets")
        self.assertEqual(targets_resp.status_code, 200)
        self.assertIn("persona_lab", targets_resp.json()["targets"])

        sources_resp = self.client.get("/api/chat-branch/sources?persona_id=connor")
        self.assertEqual(sources_resp.status_code, 200)
        sources = sources_resp.json()["sources"]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["window_id"], "room-lumi-1")

        msgs_resp = self.client.get("/api/chat-branch/sources/room-lumi-1/messages?persona_id=connor&query=热可可")
        self.assertEqual(msgs_resp.status_code, 200)
        matched = msgs_resp.json()["messages"]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["id"], "lm-3")

        create_resp = self.client.post(
            "/api/chat-branch",
            json={
                "persona_id": "connor",
                "source_window_id": "room-lumi-1",
                "source_message_id": "lm-3",
                "target_type": "persona_lab",
                "history_limit": 6,
                "trigger_reply": False,
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        body = create_resp.json()
        self.assertTrue(body["needs_initial_reply"])
        self.assertEqual(body["branch_meta"]["source_message_id"], "lm-3")

        # 群聊房间应返回 400
        bad_resp = self.client.post(
            "/api/chat-branch",
            json={
                "persona_id": "connor",
                "source_window_id": "room-group-1",
                "source_message_id": "gm-1",
            },
        )
        self.assertEqual(bad_resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
