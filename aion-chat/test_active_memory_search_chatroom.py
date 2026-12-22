import json
import os
import sys
import tempfile
import unittest
import database
import scene_migration
from unittest.mock import AsyncMock, patch

import aiosqlite

sys.path.insert(0, os.path.dirname(__file__))

from routes import chatroom


class ChatroomActiveMemorySearchTest(unittest.TestCase):
    def test_tool_only_reply_is_detected_only_when_enabled(self):
        with patch.object(chatroom, "is_capability_enabled", return_value=True):
            requests = chatroom._chatroom_memory_search_requests(
                "[MEMORY_SEARCH:过敏药|latest]"
            )
        self.assertEqual("过敏药", requests[0].query)

        with patch.object(chatroom, "is_capability_enabled", return_value=False):
            self.assertEqual(
                [],
                chatroom._chatroom_memory_search_requests("[MEMORY_SEARCH:过敏药|latest]"),
            )

    def test_natural_preface_and_full_width_command_are_accepted(self):
        with patch.object(chatroom, "is_capability_enabled", return_value=True):
            requests = chatroom._chatroom_memory_search_requests(
                "我去旧账本里找找。【MEMORY_SEARCH：辣椒炒肉|latest】"
            )
        self.assertEqual(["辣椒炒肉"], [item.query for item in requests])

    def test_actor_binding_cannot_be_selected_by_model(self):
        self.assertEqual("aion", chatroom._memory_actor_for_speaker("aion"))
        self.assertEqual("connor", chatroom._memory_actor_for_speaker("connor"))
        with self.assertRaises(chatroom.residents.IdentityError):
            chatroom._memory_actor_for_speaker("unexpected")

    def test_status_uses_configured_speaker_name(self):
        with patch.object(chatroom, "_name_for_identity", return_value="星野"):
            self.assertEqual("星野正在翻找记忆……", chatroom._chatroom_memory_status_text("aion"))

    def test_completed_status_uses_configured_speaker_name(self):
        with patch.object(chatroom, "_name_for_identity", return_value="星野"):
            self.assertEqual("星野翻找了记忆", chatroom._chatroom_memory_completed_text("aion"))


class ChatroomActiveMemoryCommandTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_response_creates_status_and_followup_payload_only(self):
        queue = __import__("asyncio").Queue()
        save_status = AsyncMock(return_value={"id": "system-memory-search"})
        with (
            patch.object(chatroom, "is_capability_enabled", return_value=True),
            patch.object(chatroom, "_get_room_type", AsyncMock(return_value="group")),
            patch.object(chatroom, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom, "_chatroom_sys_msg", save_status),
            patch.object(chatroom, "_name_for_identity", return_value="星野"),
        ):
            clean, triggered = await chatroom._process_chatroom_commands(
                "[MEMORY_SEARCH:开斯婷|latest]",
                "room-1",
                "connor",
                "unsaved-tool-reply",
                queue,
                user_text="上一次吃药是什么时候？",
            )
        self.assertEqual("", clean)
        self.assertEqual("开斯婷", triggered["memory_search"]["requests"][0].query)
        self.assertEqual("上一次吃药是什么时候？", triggered["memory_search"]["original_question"])
        self.assertEqual("system-memory-search", triggered["memory_search"]["system_msg_id"])
        save_status.assert_awaited_once_with(
            "room-1", "星野正在翻找记忆……", queue, after_msg_id=None
        )

    async def test_natural_preface_is_returned_for_normal_message_persistence(self):
        queue = __import__("asyncio").Queue()
        save_status = AsyncMock(return_value={"id": "system-memory-search"})
        with (
            patch.object(chatroom, "is_capability_enabled", return_value=True),
            patch.object(chatroom, "_get_room_type", AsyncMock(return_value="group")),
            patch.object(chatroom, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom, "_chatroom_sys_msg", save_status),
            patch.object(chatroom, "_name_for_identity", return_value="星野"),
        ):
            clean, triggered = await chatroom._process_chatroom_commands(
                "等我去翻翻。【MEMORY_SEARCH：辣椒炒肉|latest】",
                "room-1", "aion", "preface-message", queue,
                user_text="上一次是什么时候？",
            )
        self.assertEqual("等我去翻翻。", clean)
        self.assertIn("memory_search", triggered)

    async def test_search_status_stays_after_preface_when_saved_before_it(self):
        queue = __import__("asyncio").Queue()
        broadcast = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "chatroom-order.db")
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL, attachments TEXT)"
                )
                await db.execute("CREATE TABLE chatroom_rooms (id TEXT, type TEXT)")
                await db.execute("INSERT INTO chatroom_rooms VALUES ('room-1','group')")
                await db.commit()
                # 与启动时相同：旧结构聊天室先迁移到成员表，再按成员判定读写；补读事件表随启动建好。
                await scene_migration.migrate(db)
                await database.ensure_sync_events(db)
                await db.commit()

            with (
                patch.object(chatroom, "get_db", side_effect=lambda: aiosqlite.connect(db_path)),
                patch.object(chatroom, "broadcast_synced", broadcast),
                patch.object(chatroom, "is_capability_enabled", return_value=True),
                patch.object(chatroom, "_name_for_identity", return_value="星野"),
            ):
                clean, triggered = await chatroom._process_chatroom_commands(
                    "等我去翻翻。【MEMORY_SEARCH：辣椒炒肉|latest】",
                    "room-1", "aion", "preface-message", queue,
                    user_text="上一次是什么时候？",
                )
                await chatroom._complete_chatroom_memory_search_status(
                    "room-1", triggered["memory_search"]["system_msg_id"], "aion"
                )

            self.assertEqual("等我去翻翻。", clean)
            order = {"type": "system_notice_order", "after_msg_id": "preface-message"}
            queued = await queue.get()
            self.assertIn(order, queued["message"]["attachments"])
            for event in broadcast.await_args_list:
                self.assertIn(order, event.args[1]["data"]["attachments"])
            async with aiosqlite.connect(db_path) as db:
                row = await (await db.execute(
                    "SELECT content, attachments FROM chatroom_messages"
                )).fetchone()
            self.assertEqual("星野翻找了记忆", row[0])
            self.assertIn(order, json.loads(row[1]))

    async def test_followup_dispatch_does_not_depend_on_preface_text(self):
        scheduled = []

        def capture(coro):
            scheduled.append(coro)
            coro.close()

        payload = {
            "memory_search": {
                "requests": [], "original_question": "什么时候？",
            }
        }
        with patch.object(chatroom.asyncio, "create_task", side_effect=capture):
            chatroom._fire_chatroom_followups(
                payload, "room-1", "aion", "model-1", "preface-message"
            )
        self.assertEqual(1, len(scheduled))

    async def test_completion_rewrites_existing_status_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "chatroom-status.db")
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL, attachments TEXT)"
                )
                await db.execute(
                    "INSERT INTO chatroom_messages VALUES (?,?,?,?,?,?)",
                    ("status-1", "room-1", "system", "星野正在翻找记忆……", 1.0, "[]"),
                )
                # 改写状态与补读事件同一事务登记：补读事件表随启动建好。
                await database.ensure_sync_events(db)
                await db.commit()

            broadcast = AsyncMock()
            with (
                patch.object(chatroom, "get_db", side_effect=lambda: aiosqlite.connect(db_path)),
                patch.object(chatroom, "broadcast_synced", broadcast),
                patch.object(chatroom, "_name_for_identity", return_value="星野"),
            ):
                await chatroom._complete_chatroom_memory_search_status(
                    "room-1", "status-1", "aion"
                )

            async with aiosqlite.connect(db_path) as db:
                row = await (await db.execute(
                    "SELECT content FROM chatroom_messages WHERE id='status-1'"
                )).fetchone()
            self.assertEqual("星野翻找了记忆", row[0])
            self.assertEqual("chatroom_msg_updated", broadcast.await_args.args[1]["type"])


class ChatroomFollowupAndAiChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_chatroom_followup_messages_places_rules_before_state_and_data(self):
        from context_blocks import (
            CTX_ABILITY,
            CTX_MEMORY,
            CTX_RULES,
            CTX_RUNTIME,
            ContextSegment,
            INSTRUCTION_KINDS,
            STATE_KINDS,
            context_message,
        )

        msgs = [
            {"id": "u-1", "sender": "user", "content": "帮我查一下那件事", "created_at": 1.0, "attachments": "[]"},
            {"id": "a-1", "sender": "aion", "content": "我去翻翻。", "created_at": 2.0, "attachments": "[]"},
        ]

        async def fake_segments(*_args, **_kwargs):
            return [
                ContextSegment(CTX_ABILITY, "能力块"),
                ContextSegment(CTX_RUNTIME, "状态块"),
                ContextSegment(CTX_MEMORY, "资料块"),
            ]

        def fake_intimacy(history, *_args, **_kwargs):
            history.append(context_message(CTX_RULES, "亲密卡片说明"))

        with (
            patch.object(
                chatroom,
                "_load_room_and_messages",
                new=AsyncMock(return_value=({"id": "room-1", "type": "group", "context_minutes": 30}, msgs)),
            ),
            patch.object(chatroom, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom, "get_chatroom_names", return_value=("小F", "Aion", "Connor")),
            patch.object(chatroom, "build_context_segments", side_effect=fake_segments),
            patch.object(chatroom, "append_now_playing_state", new=AsyncMock()),
            patch.object(chatroom, "append_intimacy_prompt", side_effect=fake_intimacy),
        ):
            built = await chatroom._build_chatroom_followup_messages(
                "room-1",
                "aion",
                "model-1",
                {},
                "[记忆检索结果]\n已检索到内容，请继续回答。",
            )

        kinds = [m.get("_ctx") for m in built]
        last_instr = max(i for i, k in enumerate(kinds) if k in INSTRUCTION_KINDS)
        first_state = next(i for i, k in enumerate(kinds) if k in STATE_KINDS)
        self.assertLess(last_instr, first_state)
        self.assertTrue(any(m.get("_ctx") == CTX_RULES and "群聊" in m.get("content", "") for m in built))
        self.assertTrue(any(m.get("_ctx") == CTX_RULES and m.get("content") == "亲密卡片说明" for m in built))
        timeline_msgs = [m for m in built if "_timeline_sender" in m]
        self.assertEqual(["user", "aion"], [m["_timeline_sender"] for m in timeline_msgs])
        self.assertIn("记忆检索结果", built[-1]["content"])

    async def test_trigger_ai_chat_reuses_digest_across_rounds_unless_new_user_message(self):
        async def _drain(resp):
            async for _ in resp.body_iterator:
                pass

        # 场景 1：连续两轮互聊期间无新用户消息，digest 沿用到第二轮（不清空为 None）
        msgs_no_new_user = [
            {"id": "u-1", "sender": "user", "content": "你们接着聊", "created_at": 1.0},
        ]
        seen_digests_1 = []
        digest_obj = {"topic": "tea", "keywords": ["tea"]}

        async def fake_aion_1(room_id, msgs, *args, **kwargs):
            seen_digests_1.append(("aion", kwargs.get("digest_result")))
            msgs_no_new_user.append({"id": f"a-{len(seen_digests_1)}", "sender": "aion", "content": "hi", "created_at": 2.0})
            return kwargs.get("digest_result") or digest_obj

        async def fake_connor_1(room_id, msgs, *args, **kwargs):
            seen_digests_1.append(("connor", kwargs.get("digest_result")))
            msgs_no_new_user.append({"id": f"c-{len(seen_digests_1)}", "sender": "connor", "content": "hi", "created_at": 3.0})
            return kwargs.get("digest_result") or digest_obj

        with (
            patch.object(chatroom, "_load_room_and_messages", new=AsyncMock(side_effect=lambda *_a, **_k: ({"id": "room-1", "type": "group", "context_minutes": 30}, list(msgs_no_new_user)))),
            patch.object(chatroom, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom, "load_chatroom_config", return_value={"reply_order": "aion"}),
            patch.object(chatroom, "_reply_aion", side_effect=fake_aion_1),
            patch.object(chatroom, "_reply_connor", side_effect=fake_connor_1),
            patch.object(chatroom, "_resolve_connor_model", return_value="Codex-Sol"),
        ):
            resp1 = await chatroom.trigger_ai_chat("room-1", chatroom.AiChatTrigger(rounds=2, model="gpt", connor_model="Codex-Sol"))
            await _drain(resp1)

        self.assertEqual(4, len(seen_digests_1))
        self.assertIsNone(seen_digests_1[0][1])
        self.assertEqual(digest_obj, seen_digests_1[1][1])
        self.assertEqual(digest_obj, seen_digests_1[2][1])
        self.assertEqual(digest_obj, seen_digests_1[3][1])

        # 场景 2：第二轮前插入新用户消息，digest 失效重置为 None
        msgs_with_new_user = [
            {"id": "u-1", "sender": "user", "content": "第一轮", "created_at": 1.0},
        ]
        seen_digests_2 = []

        async def fake_aion_2(room_id, msgs, *args, **kwargs):
            seen_digests_2.append(("aion", kwargs.get("digest_result")))
            return kwargs.get("digest_result") or {"round": len(seen_digests_2)}

        async def fake_connor_2(room_id, msgs, *args, **kwargs):
            seen_digests_2.append(("connor", kwargs.get("digest_result")))
            if len(seen_digests_2) == 2:
                msgs_with_new_user.append({"id": "u-2", "sender": "user", "content": "中途插话", "created_at": 5.0})
            return kwargs.get("digest_result") or {"round": len(seen_digests_2)}

        with (
            patch.object(chatroom, "_load_room_and_messages", new=AsyncMock(side_effect=lambda *_a, **_k: ({"id": "room-1", "type": "group", "context_minutes": 30}, list(msgs_with_new_user)))),
            patch.object(chatroom, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom, "load_chatroom_config", return_value={"reply_order": "aion"}),
            patch.object(chatroom, "_reply_aion", side_effect=fake_aion_2),
            patch.object(chatroom, "_reply_connor", side_effect=fake_connor_2),
            patch.object(chatroom, "_resolve_connor_model", return_value="Codex-Sol"),
        ):
            resp2 = await chatroom.trigger_ai_chat("room-1", chatroom.AiChatTrigger(rounds=2, model="gpt", connor_model="Codex-Sol"))
            await _drain(resp2)

        self.assertEqual(4, len(seen_digests_2))
        self.assertIsNone(seen_digests_2[0][1])
        self.assertEqual({"round": 1}, seen_digests_2[1][1])
        self.assertIsNone(seen_digests_2[2][1])
        self.assertEqual({"round": 3}, seen_digests_2[3][1])


if __name__ == "__main__":
    unittest.main()
