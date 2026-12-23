import unittest
import scene_migration
from unittest.mock import AsyncMock, patch

from routes import chatroom as chatroom_routes


class ChatroomVoiceConnorModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_reply_uses_saved_aion_model_over_stale_payload(self):
        reply = AsyncMock()
        with (
            patch.object(chatroom_routes, "_load_room_and_messages", new=AsyncMock(
                return_value=({"id": "room-1", "type": "group"}, []),
            )),
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, "group"))),
            patch.object(chatroom_routes, "load_chatroom_config", return_value={
                "aion_model": "group-model",
            }),
            patch.object(chatroom_routes, "_reply_aion", new=reply),
            patch.object(chatroom_routes.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_routes.reply_once(
                "room-1",
                chatroom_routes.ReplyOnceTrigger(speaker="aion", model="private-model"),
            )
            async for _chunk in response.body_iterator:
                pass

        reply.assert_awaited_once()
        self.assertEqual(reply.await_args.args[4], "group-model")

    async def _capture_voice_route_model(self, room_type: str) -> str:
        captured = []
        body = chatroom_routes.MsgSend(
            content="语音转写",
            voice_attachments=[{
                "type": "voice",
                "url": "/uploads/voice.webm",
                "duration": 2.0,
                "transcript": "语音转写",
            }],
        )

        async def fake_save_msg(*args, **kwargs):
            return {"id": "user-voice", "duplicate": False}

        async def fake_load_room_and_messages(*args, **kwargs):
            return (
                {
                    "id": "room-voice",
                    "type": room_type,
                    "context_minutes": 30,
                },
                [{
                    "id": "user-voice",
                    "sender": "user",
                    "content": "语音转写",
                    "attachments": body.voice_attachments,
                }],
            )

        async def fake_private_reply(*args, connor_model_key, **kwargs):
            captured.append(connor_model_key)

        async def fake_group_replies(
            room_id,
            room,
            msgs,
            model_key,
            connor_model_key,
            queue,
            context_limit,
            **kwargs,
        ):
            captured.append(connor_model_key)

        with (
            patch.object(chatroom_routes, "_save_msg", new=fake_save_msg),
            patch.object(
                chatroom_routes,
                "_load_room_and_messages",
                new=fake_load_room_and_messages,
            ),
            # 成员表与房型一致：单聊房的单聊对象由成员表决定（B6），不再按房型推导。
            patch.object(chatroom_routes, "_room_roster", new=AsyncMock(side_effect=lambda room_id, *_a, **_k: scene_migration.default_roster(room_id, room_type))),
            patch.object(
                chatroom_routes,
                "record_chatroom_active",
                new=AsyncMock(),
            ),
            patch.object(
                chatroom_routes,
                "load_chatroom_config",
                return_value={
                    "connor_model": "Codex-Sol",
                    "reply_order": "random",
                },
            ),
            patch.object(
                chatroom_routes,
                "_generate_connor_reply",
                new=fake_private_reply,
            ),
            patch.object(
                chatroom_routes,
                "_generate_group_replies",
                new=fake_group_replies,
            ),
            patch.object(chatroom_routes.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_routes.send_message("room-voice", body)
            async for _chunk in response.body_iterator:
                pass

        self.assertEqual(captured, ["Codex-Sol"])
        return captured[0]

    async def test_group_voice_uses_configured_connor_model_when_payload_omits_it(self):
        await self._capture_voice_route_model("group")

    async def test_private_voice_uses_configured_connor_model_when_payload_omits_it(self):
        await self._capture_voice_route_model("connor_1v1")

    def test_removed_legacy_codex_alias_falls_back_to_configured_model(self):
        with (
            patch.object(
                chatroom_routes,
                "MODELS",
                {"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}},
            ),
            patch.object(
                chatroom_routes,
                "load_chatroom_config",
                return_value={"connor_model": "Codex-Sol"},
            ),
        ):
            resolved = chatroom_routes._resolve_connor_model("Codex")

        self.assertEqual(resolved, "Codex-Sol")

    def test_removed_legacy_codex_config_falls_back_to_available_cli_model(self):
        with (
            patch.object(
                chatroom_routes,
                "MODELS",
                {"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}},
            ),
            patch.object(
                chatroom_routes,
                "load_chatroom_config",
                return_value={"connor_model": "Codex"},
            ),
        ):
            resolved = chatroom_routes._resolve_connor_model(None)

        self.assertEqual(resolved, "Codex-Sol")

    async def test_patch_room_settings_keeps_models_isolated_per_room(self):
        import database

        await database.init_db()
        base_cfg = {"aion_model": "Global-A", "connor_model": "Global-C", "reply_order": "random"}
        saved_cfg = {}

        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("room-a", "Room A", "group", "", "", 1.0, 1.0),
            )
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("room-b", "Room B", "connor_1v1", "", "", 1.0, 1.0),
            )
            await db.commit()

        def fake_load():
            return dict(saved_cfg or base_cfg)

        def fake_save(cfg):
            saved_cfg.clear()
            saved_cfg.update(cfg)

        with (
            patch.object(chatroom_routes, "load_chatroom_config", side_effect=fake_load),
            patch.object(chatroom_routes, "save_chatroom_config", side_effect=fake_save),
        ):
            await chatroom_routes.patch_room_settings(
                "room-a",
                chatroom_routes.ChatroomSettingsUpdate(aion_model="Model-A1", connor_model="Model-C1"),
            )
            await chatroom_routes.patch_room_settings(
                "room-b",
                chatroom_routes.ChatroomSettingsUpdate(aion_model="Model-A2", connor_model="Model-C2"),
            )
            settings_a = await chatroom_routes.get_room_settings("room-a")
            settings_b = await chatroom_routes.get_room_settings("room-b")

        self.assertEqual(settings_a["room"]["aion_model"], "Model-A1")
        self.assertEqual(settings_a["room"]["connor_model"], "Model-C1")
        # 房间覆盖记在成员上：原主槽不在 Lumi 单聊房里，旧客户端带来的成对字段不再落库，读回全局默认。
        self.assertEqual(settings_b["room"]["aion_model"], "Global-A")
        self.assertEqual(settings_b["room"]["connor_model"], "Model-C2")
        self.assertEqual(saved_cfg["aion_model"], "Global-A")
        self.assertEqual(saved_cfg["connor_model"], "Global-C")
        self.assertEqual(
            chatroom_routes._resolve_connor_model("Model-C2", room=settings_a["room"]),
            "Model-C1",
        )
        self.assertEqual(
            chatroom_routes._resolve_connor_model("Model-C1", room=settings_b["room"]),
            "Model-C2",
        )


if __name__ == "__main__":
    unittest.main()
