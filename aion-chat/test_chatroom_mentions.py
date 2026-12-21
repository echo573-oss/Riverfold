import time
import unittest
import scene_migration
from unittest.mock import AsyncMock, patch

import chatroom
import database
from routes import chatroom as chatroom_routes


async def _drain_sse(response) -> None:
    async for _chunk in response.body_iterator:
        pass


class GroupMentionParserTests(unittest.TestCase):
    def test_single_and_ordered_mentions_with_boundaries(self):
        names = ("用户", "Aion", "Connor")
        cases = [
            ("@Aion 你怎么看", ["aion"]),
            ("＠connor 帮我看看", ["connor"]),
            ("请问@Aion和@Connor怎么选", ["aion", "connor"]),
            ("@Connor@Aion 你们谁先来", ["connor", "aion"]),
            ("@Aion 你先看，一会儿再问@Aion", ["aion"]),
            ("不是，@Aion 我是问你", ["aion"]),
            ("不用了，@Connor 你来回答", ["connor"]),
            ("普通聊天不点名", []),
            ("邮箱 test@aion.com 和 https://youtube.com/@aion", []),
            ("后缀账号 @aion_bot 和 @aion-chat 和 @aion2", []),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    chatroom.resolve_group_mentioned_speakers(text, names=names),
                    expected,
                )

    def test_longest_prefix_and_user_name_isolation(self):
        names = ("小星AI", "小星", "小星Pro")
        self.assertEqual(
            chatroom.resolve_group_mentioned_speakers("@小星Pro 你看下", names=names),
            ["connor"],
        )
        self.assertEqual(
            chatroom.resolve_group_mentioned_speakers("@小星AI 自己记录", names=names),
            [],
        )
        self.assertEqual(
            chatroom.resolve_group_mentioned_speakers("@小星AI@小星 你看下", names=names),
            ["aion"],
        )

    def test_identical_ai_names_fall_back_to_default_dispatch(self):
        self.assertEqual(
            chatroom.resolve_group_mentioned_speakers(
                "@同名 你来回答",
                names=("用户", "同名", "同名"),
            ),
            [],
        )


class GroupMentionRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def _send_group(
        self,
        content: str,
        *,
        room_type: str = "group",
        reply_order: str = "random",
        names: tuple[str, str, str] = ("用户", "Aion", "Connor"),
        rps_actor: str | None = None,
    ):
        aion_mock = AsyncMock()
        connor_mock = AsyncMock()
        connor_1v1_mock = AsyncMock()
        group_mock = AsyncMock()
        user_msg = {"id": "u-1", "sender": "user", "content": content, "duplicate": False}
        attach_return = (user_msg, rps_actor)

        with (
            patch.object(chatroom_routes, "validate_send", new=AsyncMock()),
            patch.object(chatroom_routes, "_save_msg", new=AsyncMock(return_value=user_msg)),
            patch.object(chatroom_routes, "attach_to_message", new=AsyncMock(return_value=attach_return)),
            patch.object(
                chatroom_routes,
                "_load_room_and_messages",
                new=AsyncMock(return_value=({"id": "room-1", "type": room_type, "context_minutes": 30}, [user_msg])),
            ),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, room_type))),
            patch.object(chatroom_routes, "record_chatroom_active", new=AsyncMock()),
            patch.object(chatroom_routes, "load_chatroom_config", return_value={"reply_order": reply_order, "connor_model": "Codex-Sol"}),
            patch.object(chatroom_routes, "get_chatroom_names", return_value=names),
            patch.object(chatroom_routes, "_reply_aion", new=aion_mock),
            patch.object(chatroom_routes, "_reply_connor", new=connor_mock),
            patch.object(chatroom_routes, "_generate_connor_reply", new=connor_1v1_mock),
            patch.object(chatroom_routes, "_generate_group_replies", new=group_mock),
            patch.object(chatroom_routes.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_routes.send_message("room-1", chatroom_routes.MsgSend(content=content))
            await _drain_sse(response)

        return aion_mock, connor_mock, connor_1v1_mock, group_mock

    async def test_single_mention_triggers_only_mentioned_ai(self):
        aion_mock, connor_mock, _, group_mock = await self._send_group("@Aion 帮我看看")
        aion_mock.assert_awaited_once()
        self.assertEqual(aion_mock.await_args.args[3], "@Aion 帮我看看")
        connor_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

    async def test_single_mention_overrides_manual_mode(self):
        aion_mock, connor_mock, _, group_mock = await self._send_group(
            "＠阿夜 你来答",
            reply_order="manual",
            names=("小月", "阿昼", "阿夜"),
        )
        connor_mock.assert_awaited_once()
        self.assertEqual(connor_mock.await_args.args[3], "＠阿夜 你来答")
        aion_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

    async def test_manual_mode_without_mention_still_skips_auto_reply(self):
        aion_mock, connor_mock, _, group_mock = await self._send_group(
            "今天吃什么好",
            reply_order="manual",
        )
        aion_mock.assert_not_awaited()
        connor_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

    async def test_dual_mention_preserves_order_even_in_manual_mode(self):
        aion_mock, connor_mock, _, group_mock = await self._send_group(
            "@Connor @Aion 你们先后说说",
            reply_order="manual",
        )
        aion_mock.assert_not_awaited()
        connor_mock.assert_not_awaited()
        group_mock.assert_awaited_once()
        self.assertEqual(group_mock.await_args.kwargs.get("first_responder"), "connor")

    async def test_1v1_room_and_rps_precedence_are_preserved(self):
        aion_mock, connor_mock, connor_1v1_mock, group_mock = await self._send_group(
            "@Aion 你在吗",
            room_type="connor_1v1",
        )
        connor_1v1_mock.assert_awaited_once()
        aion_mock.assert_not_awaited()
        connor_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

        aion_mock, connor_mock, _, group_mock = await self._send_group(
            "@Aion 一起猜拳",
            rps_actor="connor",
        )
        connor_mock.assert_awaited_once()
        aion_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

    async def test_edit_resend_also_respects_group_mentions(self):
        await database.init_db()
        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                "INSERT OR REPLACE INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("room-edit", "测试群", "group", now, now),
            )
            await db.execute(
                "INSERT OR REPLACE INTO chatroom_messages (id, room_id, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                ("msg-edit", "room-edit", "user", "原本不点名", now),
            )
            await db.commit()

        aion_mock = AsyncMock()
        connor_mock = AsyncMock()
        group_mock = AsyncMock()
        with (
            patch.object(chatroom_routes, "broadcast_synced", new=AsyncMock()),
            patch.object(chatroom_routes, "record_chatroom_active", new=AsyncMock()),
            patch.object(chatroom_routes, "load_chatroom_config", return_value={"reply_order": "random", "connor_model": "Codex-Sol"}),
            patch.object(chatroom_routes, "get_chatroom_names", return_value=("用户", "Aion", "Connor")),
            patch.object(chatroom_routes, "_reply_aion", new=aion_mock),
            patch.object(chatroom_routes, "_reply_connor", new=connor_mock),
            patch.object(chatroom_routes, "_generate_group_replies", new=group_mock),
            patch.object(chatroom_routes.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_routes.edit_resend_chatroom_message(
                "msg-edit",
                chatroom_routes.MsgEditResend(content="@Connor 重问你一次"),
            )
            await _drain_sse(response)

        connor_mock.assert_awaited_once()
        self.assertEqual(connor_mock.await_args.args[3], "@Connor 重问你一次")
        aion_mock.assert_not_awaited()
        group_mock.assert_not_awaited()

    async def test_generate_group_replies_honors_explicit_first_responder(self):
        order = []

        async def fake_aion(*args, **kwargs):
            order.append("aion")
            return {}

        async def fake_connor(*args, **kwargs):
            order.append("connor")
            return {}

        with (
            patch.object(chatroom_routes, "load_chatroom_config", return_value={"reply_order": "aion"}),
            patch.object(chatroom_routes, "get_chatroom_names", return_value=("用户", "Aion", "Connor")),
            patch.object(chatroom_routes, "instant_digest", new=AsyncMock(return_value={"first_responder": "aion"})),
            patch.object(chatroom_routes, "_load_room_and_messages", new=AsyncMock(return_value=({"id": "room-1", "type": "group"}, []))),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom_routes, "_reply_aion", new=fake_aion),
            patch.object(chatroom_routes, "_reply_connor", new=fake_connor),
        ):
            await chatroom_routes._generate_group_replies(
                "room-1",
                {"id": "room-1", "type": "group"},
                [{"sender": "user", "content": "@Connor @Aion 顺序测试"}],
                "model-a",
                "model-c",
                chatroom_routes.GenerationQueue(),
                30,
                first_responder="connor",
            )

        self.assertEqual(order, ["connor", "aion"])


if __name__ == "__main__":
    unittest.main()
