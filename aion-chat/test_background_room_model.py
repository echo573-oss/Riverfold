import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import autonomy
import chatroom
import config
import database
import resident_scenes as scenes
import residents
import schedule


class BackgroundRoomModelResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "chat.db"
        stack = self.enterContext(ExitStack())
        for owner in (config, database):
            stack.enter_context(patch.object(owner, "DB_PATH", db_path))
        self.assertNotEqual(config.DATA_DIR.resolve(), config.LIVE_DATA_DIR.resolve())
        await database.init_db()
        now = time.time()
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations(id,title,model,created_at,updated_at) "
                "VALUES('conv-private','私聊','Private-Model',?,?)",
                (now, now),
            )
            # 模拟历史冻结列仍是旧模型，成员表已通过房间设置切换为新模型
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,aion_model,connor_model,created_at,updated_at) "
                "VALUES('room-switched','测试群聊','group','Codex-5.6-Sol','Old-Connor',?,?)",
                (now, now),
            )
            await scenes.set_override(db, "room-switched", residents.PRIMARY, model="Codex-6.3-Astra")
            await scenes.set_override(db, "room-switched", residents.COMPANION, model="Vertex · 4 Argon")
            # 房间成员未单独设置模型覆盖（空串），应回退全局配置
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,aion_model,connor_model,created_at,updated_at) "
                "VALUES('room-default','默认群','group','','',?,?)",
                (now - 10, now - 10),
            )
            # 已离场成员的模型不应再被读取
            await db.execute(
                "INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) "
                "VALUES('room-left','离场测试群','group',?,?)",
                (now - 20, now - 20),
            )
            await db.execute(
                "UPDATE chatroom_members SET left_seq=5, model='Stale-Left-Model' "
                "WHERE room_id='room-left' AND member_id='aion'"
            )
            await scenes.set_override(db, "room-left", residents.COMPANION, model="Room-Connor")
            await db.commit()

    async def test_resolve_room_member_model_reads_active_stint_only(self):
        self.assertEqual(
            await chatroom.resolve_room_member_model("room-switched", residents.PRIMARY),
            "Codex-6.3-Astra",
        )
        self.assertEqual(
            await chatroom.resolve_room_member_model("room-switched", residents.COMPANION),
            "Vertex · 4 Argon",
        )
        self.assertEqual(
            await chatroom.resolve_room_member_model("room-default", residents.PRIMARY),
            "",
        )
        self.assertEqual(
            await chatroom.resolve_room_member_model("room-left", residents.PRIMARY),
            "",
        )
        self.assertEqual(
            await chatroom.resolve_room_member_model("room-missing", residents.PRIMARY),
            "",
        )

    async def test_autonomy_aion_model_prefers_active_room_member_over_stale_global_config(self):
        stale_cfg = {"aion_model": "Codex-5.6-Sol", "connor_model": "Global-Connor"}
        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(autonomy.manager, "get_aion_last_active", return_value="chatroom:room-switched"):
            self.assertEqual(await autonomy._aion_model(), "Codex-6.3-Astra")
            with patch.dict(
                config.MODELS,
                {**config.MODELS, "Codex-6.3-Astra": {"provider": "codex_cli"}},
                clear=False,
            ):
                self.assertEqual(await autonomy.resolve_actor_model(residents.PRIMARY), "Codex-6.3-Astra")

        # 房间未设置覆盖时回退全局 aion_model
        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(autonomy.manager, "get_aion_last_active", return_value="chatroom:room-default"):
            self.assertEqual(await autonomy._aion_model(), "Codex-5.6-Sol")

        # 私聊活跃时继续使用私聊最新对话模型，不读聊天室配置
        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(autonomy.manager, "get_aion_last_active", return_value="private"):
            self.assertEqual(await autonomy._aion_model(), "Private-Model")

        # 显式传入 room_id 时直接按该房成员覆盖解析
        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(autonomy.manager, "get_aion_last_active", return_value="private"):
            self.assertEqual(await autonomy._aion_model("room-switched"), "Codex-6.3-Astra")

    async def test_autonomy_connor_model_prefers_active_room_member_over_global_config(self):
        global_cfg = {"aion_model": "Codex-5.6-Sol", "connor_model": "Global-Connor"}
        with patch.object(chatroom, "load_chatroom_config", return_value=global_cfg), \
             patch.object(autonomy.manager, "get_connor_last_active", return_value="room-switched"):
            self.assertEqual(await autonomy._active_connor_model(), "Vertex · 4 Argon")

        with patch.object(chatroom, "load_chatroom_config", return_value=global_cfg), \
             patch.object(autonomy.manager, "get_connor_last_active", return_value="room-default"):
            self.assertEqual(await autonomy._active_connor_model(), "Global-Connor")

        with patch.object(chatroom, "load_chatroom_config", return_value=global_cfg), \
             patch.object(autonomy.manager, "get_connor_last_active", return_value="room-default"):
            self.assertEqual(await autonomy._active_connor_model("room-switched"), "Vertex · 4 Argon")

    async def test_autonomy_call_actor_passes_room_member_model(self):
        stale_cfg = {"aion_model": "Codex-5.6-Sol", "connor_model": "Global-Connor"}
        captured = {}

        async def fake_stream_ai(messages, model_key, meta=None, **_kwargs):
            captured["aion"] = model_key
            yield "ok"

        async def fake_stream_connor(messages, model_key=None, meta=None):
            captured["connor"] = model_key
            yield "ok"

        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(autonomy.manager, "get_aion_last_active", return_value="chatroom:room-switched"), \
             patch.object(autonomy.manager, "get_connor_last_active", return_value="room-switched"), \
             patch.object(autonomy, "stream_ai", side_effect=fake_stream_ai), \
             patch("routes.chatroom._stream_connor_model", side_effect=fake_stream_connor):
            self.assertEqual(await autonomy._call_actor(residents.PRIMARY, []), "ok")
            self.assertEqual(await autonomy._call_actor(residents.COMPANION, []), "ok")
        self.assertEqual(captured["aion"], "Codex-6.3-Astra")
        self.assertEqual(captured["connor"], "Vertex · 4 Argon")

    async def test_schedule_alarm_uses_room_member_model_over_stale_global_config(self):
        from types import SimpleNamespace
        import context_builder

        stale_cfg = {"aion_model": "Codex-5.6-Sol", "connor_model": "Global-Connor"}
        used_models = []
        debug_models = []

        async def fake_stream_ai(messages, model_key, meta=None, **_kwargs):
            used_models.append(("aion", model_key))
            yield "闹铃提醒"

        async def fake_stream_connor(messages, model_key=None, meta=None):
            used_models.append(("connor", model_key))
            yield "伴侣闹铃提醒"

        mgr = schedule.ScheduleManager()
        item_aion = {"id": "sch_a", "content": "喝水", "trigger_at": "2026-12-29 23:00", "origin": "aion", "type": "alarm"}
        item_connor = {"id": "sch_c", "content": "休息", "trigger_at": "2026-12-29 23:00", "origin": "connor", "type": "alarm"}

        async def fake_consume(stream_factory, *, model_key, **_kwargs):
            debug_models.append(model_key)
            async for _ in stream_factory():
                pass
            return SimpleNamespace(manual_retry_required=True)

        with patch.object(chatroom, "load_chatroom_config", return_value=stale_cfg), \
             patch.object(schedule, "finish_schedule", AsyncMock(return_value=True)), \
             patch.object(schedule.manager, "broadcast", AsyncMock()), \
             patch.object(mgr, "_checked_target", AsyncMock(side_effect=[
                 ({"type": "chatroom", "room_id": "room-switched"}, "aion"),
                 ({"type": "chatroom", "room_id": "room-switched"}, "connor"),
             ])), \
             patch.object(schedule, "recall_memories", AsyncMock(return_value=([], {}))), \
             patch.object(schedule, "get_active_schedules", AsyncMock(return_value=[])), \
             patch.object(schedule, "autonomy_prompt_text", AsyncMock(return_value="")), \
             patch.object(context_builder, "fetch_merged_timeline", AsyncMock(return_value=[])), \
             patch.object(schedule, "_tts_voice_for_target", return_value=""), \
             patch.object(schedule, "stream_ai", side_effect=fake_stream_ai), \
             patch.object(schedule, "_load_connor_stream_runtime", return_value=(lambda k: k, fake_stream_connor, lambda: stale_cfg)), \
             patch.object(schedule, "_consume_background_realtime_stream", side_effect=fake_consume), \
             patch.object(chatroom, "build_connor_group_context", AsyncMock(return_value=([], {}))):
            await mgr._fire_alarm(item_aion)
            await mgr._fire_alarm(item_connor)

        self.assertEqual(used_models, [("aion", "Codex-6.3-Astra"), ("connor", "Vertex · 4 Argon")])
        self.assertEqual(debug_models, ["Codex-6.3-Astra", "Vertex · 4 Argon"])


if __name__ == "__main__":
    unittest.main()
